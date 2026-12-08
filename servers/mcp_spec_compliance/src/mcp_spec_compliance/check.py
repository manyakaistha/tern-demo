"""``check_compliance``: typed comparison in Python. The LLM (or regexes) only MAP vendor free text onto parameters.

Rules (blueprint 5.2, E-28, E-29):
* every cited value per parameter is collected (quote tech + submittal documents); more than one distinct value, or a
  blanket "per plans and specs" claim contradicting a failing concrete value, is an EVIDENCE_CONFLICT;
* the STRICTER reading decides eligibility (any failing reading fails the requirement, the strictest value is reported);
* CRITICAL_NON_COMPLIANCE carries a dual citation: the spec clause AND the vendor evidence;
* no vendor evidence for a requirement is UNVERIFIABLE (MISSING_DATA), never a pass.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome
from amber_specialist_common import confidence as conf
from amber_specialist_common.blobio import get_json, load_parsed_document
from amber_specialist_common.llm import LlmUsage, Pricing, attach_usage_warning, usage_warning
from amber_specialist_common.records import load_quote_record
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import BLANKET, TechHit, norm_value, tech_hits

from mcp_spec_compliance.requirements import (
    JUDGEMENT_PARAMS, RequirementsCache, RequirementsExtractor, build_requirements, zero_requirements_message)


@dataclass
class MapResult:
    hits: list[TechHit]
    usage: LlmUsage = field(default_factory=LlmUsage)


class ParamMapper(Protocol):
    """Maps vendor free text onto typed parameters with citations (the ONLY job the LLM has here)."""

    name: str
    deterministic: bool

    async def map(self, src: SourceSet, params: list[str]) -> MapResult: ...


class RegexParamMapper:
    name = "regex"
    deterministic = True

    async def map(self, src: SourceSet, params: list[str]) -> MapResult:
        return MapResult(tech_hits(src))


@dataclass
class Reading:
    value: Any
    cids: list[str]


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def satisfies(op: str, required: Any, offered: Any) -> bool | None:
    """True / False, or None when the offered value cannot be compared (-> UNVERIFIABLE)."""
    if op in (">=", "<="):
        o, r = _num(offered), _num(required)
        if o is None or r is None:
            return None
        return o >= r if op == ">=" else o <= r
    if op == "==":
        o, r = _num(offered), _num(required)
        if o is not None and r is not None:
            return o == r
        return norm_value(offered) == norm_value(required)
    if op == "in":
        return norm_value(offered) in {norm_value(x) for x in (required if isinstance(required, list) else [required])}
    if op == "present":
        return bool(str(offered).strip())
    return None


def _strictest(op: str, vals: list[Reading]) -> Reading:
    if op in (">=", "<="):
        nums = [(r, _num(r.value)) for r in vals if _num(r.value) is not None]
        if nums:
            return (min if op == ">=" else max)(nums, key=lambda t: t[1])[0]
    return vals[0]


def _merge(readings: list[Reading]) -> list[Reading]:
    out: dict[str, Reading] = {}
    for r in readings:
        k = norm_value(r.value)
        if k in out:
            out[k].cids += [c for c in r.cids if c not in out[k].cids]
        else:
            out[k] = Reading(r.value, list(r.cids))
    return list(out.values())


async def load_requirements(store: BlobStore, ref: str, ex: RequirementsExtractor) -> tuple[dict[str, Any], dict[str, dict[str, Any]], LlmUsage, list[str]]:
    """spec_ref is a spec ParsedDocument (requirements extracted + cached per revision) or an extract_requirements envelope."""
    obj = get_json(store, ref, "spec")
    if isinstance(obj, dict) and "requirements" in obj.get("result", obj) and "blocks" not in obj:
        res = obj.get("result", obj)
        unc = [w["message"] for w in obj.get("warnings") or [] if w.get("code") == "UNNUMBERED_REQUIREMENT_TEXT"]
        return res, {c["citation_id"]: c for c in obj.get("citations", [])}, LlmUsage(), unc
    doc = load_parsed_document(store, ref)
    cache = RequirementsCache(store)
    hit = cache.get(doc["artifact_id"], ex.cache_id)
    if hit:
        return hit["result"], {c["citation_id"]: c for c in hit["citations"]}, LlmUsage(), (hit.get("meta") or {}).get("uncovered", [])
    src = SourceSet([doc], [ref])
    result, meta, draft = await build_requirements(src, ex)
    cits = src.citation_objects({r["citation_id"] for r in result["requirements"]})
    cache.put(doc["artifact_id"], ex.cache_id, {"result": result, "citations": cits, "meta": meta})
    return result, {c["citation_id"]: c for c in cits}, draft.usage, meta.get("uncovered", [])


async def check_compliance_impl(args: dict[str, Any], store: BlobStore, req_ex: RequirementsExtractor,
                                mapper: ParamMapper, pricing: Pricing | None) -> ToolOutcome:
    try:
        spec, pool, usage, uncovered = await load_requirements(store, args["spec_ref"], req_ex)
    except ToolFailure as exc:
        attach_usage_warning(exc, None, pricing)
        raise
    reqs = spec["requirements"]
    try:
        rec = load_quote_record(store, args["quote_ref"])
        if rec.quote is None:
            raise ToolFailure("INVALID_INPUT", f"quote {args['quote_ref']} is a {rec.disposition} record, nothing to check")
    except ToolFailure as exc:
        attach_usage_warning(exc, usage, pricing)
        raise
    q = rec.quote
    if not reqs:
        # R-14a: with 0 requirements the loop below would yield verdict COMPLIANT (vacuous truth). Never.
        msg = zero_requirements_message()
        return ToolOutcome(
            result={"vendor_id": q["vendor_id"], "findings": [], "verdict": "INCOMPLETE"}, status="NEEDS_HUMAN",
            hitl={"required": True, "blocking": True, "reasons": [{"trigger_type": "MISSING_DATA", "severity": "HIGH", "message": msg}]},
            warnings=[{"code": "NO_REQUIREMENTS_EXTRACTED", "message": msg}, *usage_warning(usage, pricing)],
            confidence=conf.composite(extraction=conf.NATIVE_TEXT_QUALITY, citation_coverage=1.0, arithmetic=1.0,
                                      cross_source_agreement=1.0, method="deterministic",
                                      rationale="0 requirements extracted from the spec; compliance cannot be established"))
    for c in rec.citations:
        pool.setdefault(c["citation_id"], c)

    # vendor readings per parameter: the cited quote tech + free text of submittal documents mapped to parameters
    readings: dict[str, list[Reading]] = {}
    blanket: list[Reading] = []
    for p, t in q["tech"].items():
        vals = t["value"] if t.get("conflict") and isinstance(t["value"], list) else [t["value"]]
        target = blanket if p == BLANKET else readings.setdefault(p, [])
        target.extend(Reading(v, list(t["citation_ids"])) for v in vals)
    sub_docs, sub_refs = [], args.get("submittal_refs") or []
    for r in sub_refs:
        sub_docs.append(load_parsed_document(store, r))
    if sub_docs:
        ssrc = SourceSet(sub_docs, sub_refs)
        try:
            mapped = await mapper.map(ssrc, [r["param"] for r in reqs])
        except ToolFailure as exc:
            combined = LlmUsage()
            combined.add(usage)
            if isinstance(getattr(exc, "usage", None), LlmUsage):
                combined.add(exc.usage)
            attach_usage_warning(exc, combined, pricing)
            raise
        usage.add(mapped.usage)
        for h in mapped.hits:
            cid = ssrc.cite(h.uid, h.quote, h.col)
            if cid is None:
                continue                      # an unverifiable mapping is dropped, never trusted
            (blanket if h.param == BLANKET else readings.setdefault(h.param, [])).append(Reading(h.value, [cid]))
        for c in ssrc.citation_objects():
            pool.setdefault(c["citation_id"], c)

    findings: list[dict[str, Any]] = []
    reasons: list[dict[str, Any]] = []
    referenced: set[str] = set()
    conflicts = 0
    blocking = False
    blanket_cids = [c for b in blanket for c in b.cids]
    for r in reqs:
        conc = _merge(readings.get(r["param"], []))
        note = None
        cids: list[str]
        if not conc:
            verdict, offered, cids = "UNVERIFIABLE", "no vendor evidence", list(blanket_cids)
            note = "no cited vendor value for this parameter" + ("; only a blanket compliance claim" if blanket else "")
            conflict = False
        else:
            res = [(x, satisfies(r["op"], r["value"], x.value)) for x in conc]
            failing = [x for x, ok in res if ok is False]
            unver = [x for x, ok in res if ok is None]
            conflict = len(conc) > 1
            if failing:
                s = _strictest(r["op"], failing)
                offered, cids = s.value, list(s.cids)
                verdict = "CRITICAL_NON_COMPLIANCE" if r["critical"] else "MINOR_CLARIFICATION"
                if blanket:
                    conflict = True
                    cids += [c for c in blanket_cids if c not in cids]
            elif unver:
                verdict, offered, cids = "UNVERIFIABLE", unver[0].value, list(unver[0].cids)
                note = "vendor value is not comparable to the requirement"
            else:
                verdict, offered, cids = "COMPLIANT", conc[0].value, [c for x in conc for c in x.cids]
            if conflict:
                conflicts += 1
                vals = [x.value for x in conc]
                note = (f"EVIDENCE_CONFLICT: distinct cited values {vals}" + (
                    f" and a blanket claim ({blanket[0].value!r}) contradicting the data" if blanket and failing else "")
                    + "; stricter reading governs eligibility; never averaged")[:1000]
        if r["param"] in JUDGEMENT_PARAMS and verdict in ("MINOR_CLARIFICATION", "CRITICAL_NON_COMPLIANCE"):
            verdict = "MINOR_CLARIFICATION"
            note = ((note + "; ") if note else "") + "judgement item: routed to the EOR"
        f = {"req_id": r["req_id"], "clause": r["clause"], "param": r["param"], "required": r["value"], "offered": offered,
             "verdict": verdict, "spec_citation_id": r["citation_id"], "vendor_citation_ids": list(dict.fromkeys(cids))}
        if note:
            f["note"] = note
        findings.append(f)
        referenced.update([r["citation_id"], *f["vendor_citation_ids"]])
        allc = [r["citation_id"], *f["vendor_citation_ids"]]
        if verdict == "CRITICAL_NON_COMPLIANCE":
            blocking = True
            reasons.append({"trigger_type": "CRITICAL_NON_COMPLIANCE", "severity": "CRITICAL", "citation_ids": allc,
                            "message": f"{r['req_id']} {r['clause']} {r['param']}: offered {offered} vs required {r['op']} {r['value']}"[:400]})
        if verdict == "UNVERIFIABLE" and r["critical"]:
            blocking = True
            reasons.append({"trigger_type": "MISSING_DATA", "severity": "HIGH", "citation_ids": allc,
                            "message": f"{r['req_id']} {r['param']}: critical requirement cannot be verified from the vendor documents"[:400]})
        if conflict and (verdict == "CRITICAL_NON_COMPLIANCE" or len(conc) > 1):
            changes = verdict == "CRITICAL_NON_COMPLIANCE"
            blocking = blocking or changes
            reasons.append({"trigger_type": "EVIDENCE_CONFLICT", "severity": "HIGH", "citation_ids": allc,
                            "message": f"{r['req_id']} {r['param']}: conflicting cited evidence ({note or ''})"[:400]})

    kinds = {f["verdict"] for f in findings}
    verdict = ("NON_COMPLIANT" if "CRITICAL_NON_COMPLIANCE" in kinds else "INCOMPLETE" if "UNVERIFIABLE" in kinds else
               "COMPLIANT_WITH_CLARIFICATIONS" if "MINOR_CLARIFICATION" in kinds else "COMPLIANT")
    result = {"vendor_id": q["vendor_id"], "findings": findings, "verdict": verdict}
    unresolved = sorted(c for c in referenced if c not in pool)
    warnings: list[dict[str, str]] = []
    if unresolved:
        warnings.append({"code": "UNRESOLVED_CITATIONS", "message": f"{len(unresolved)} citation ids have no object in the inputs"})
    warnings += usage_warning(usage, pricing)
    confidence = conf.composite(
        extraction=conf.extraction_quality(sub_docs) if sub_docs else conf.NATIVE_TEXT_QUALITY,
        citation_coverage=1.0 if not referenced else (len(referenced) - len(unresolved)) / len(referenced), arithmetic=1.0,
        cross_source_agreement=1.0 - conflicts / max(1, len(reqs)),
        method="deterministic" if mapper.deterministic and req_ex.deterministic else "rule_composite",
        rationale=f"{len(reqs)} requirements compared in Python; {conflicts} with conflicting evidence")
    if uncovered:
        # extraction flagged requirement-like text outside numbered clauses: never a clean verdict on a partial requirement set
        blocking = True
        if result["verdict"] in ("COMPLIANT", "COMPLIANT_WITH_CLARIFICATIONS"):
            result["verdict"] = "INCOMPLETE"
        reasons.append({"trigger_type": "MISSING_DATA", "severity": "HIGH", "message": (
            f"{len(uncovered)} requirement-like spec line(s) outside numbered clauses were not extracted "
            f"(e.g. {uncovered[0]!r}); a human must confirm they impose no further requirements")[:400]})
        warnings.extend({"code": "UNNUMBERED_REQUIREMENT_TEXT", "message": m} for m in uncovered)
    hitl = {"required": True, "blocking": blocking, "reasons": reasons} if reasons else None
    return ToolOutcome(result=result, status="NEEDS_HUMAN" if blocking else "OK", hitl=hitl,
                       citations=[pool[c] for c in sorted(referenced) if c in pool], warnings=warnings or None,
                       confidence=confidence)
