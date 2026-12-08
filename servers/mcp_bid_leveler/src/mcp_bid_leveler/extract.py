"""``extract_quote``: union of an injectable ``Extractor`` with the deterministic baseline (TableExtractor + sweep).

Every claim is anchored (``Ref`` -> verified citation, else dropped); amounts are parsed in Python from cited text;
disagreement between the two sources is never resolved silently: scope becomes ``AMBIGUOUS``, a differing tech value
becomes ``conflict=true`` and a differing money/lead-time field raises a blocking LOW_CONFIDENCE ticket.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome
from amber_schemas.models import tools as T
from amber_specialist_common import confidence as conf
from amber_specialist_common.blobio import get_json, load_parsed_document
from amber_specialist_common.guard import corpus_of, unseen_entities
from amber_specialist_common.llm import LlmUsage, Pricing, attach_usage_warning, usage_warning
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import merge_hits
from pydantic import ValidationError

from mcp_bid_leveler.amounts import AmountNote
from mcp_bid_leveler.drafts import ExtractionDraft, ExtractRequest, Extractor, LeadDraft, Ref, ScopeDraft
from mcp_bid_leveler.revisions import reconcile_revisions
from mcp_bid_leveler.table_extractor import TableExtractor
from mcp_bid_leveler.validity import parse_validity, quote_date_of, valid_until


def _fail_with_usage(code: str, message: str, usage: LlmUsage | None) -> ToolFailure:
    exc = ToolFailure(code, message)
    if usage is not None and (usage.calls or usage.replay):
        exc.usage = usage  # type: ignore[attr-defined]
    return exc


def validity_warning(src: SourceSet, qd: date | None = None) -> dict[str, str] | None:
    """R-67: the quote's validity statement, parsed in Python. ``extract_quote`` does not know the award date, so it exposes
    ``valid_until`` (when computable: absolute date, or quote email date + N days) for the harness to compare with it.
    Message is ``key=value; ...`` (``valid_until`` is ``unknown`` when the quote date is not available)."""
    for u in src.units:
        for t in (list(u.cells.values()) if u.kind == "row" else [u.text]):
            v = parse_validity(t)
            if v is None:
                continue
            vu = valid_until(v, qd)
            return {"code": "QUOTE_VALIDITY", "message": (
                f"valid_until={vu.isoformat() if vu else 'unknown'}; quote_date={qd.isoformat() if qd else 'unknown'}; "
                f"validity_days={v.days if v.days is not None else 'n/a'}; text={v.raw!r}")[:900]}
    return None


def _amount_warnings(notes: list[AmountNote]) -> list[dict[str, str]]:
    out = []
    for n in notes:
        if n.kind == "CENTS":
            out.append({"code": "AMOUNT_CENTS_ROUNDED", "message": (
                f"{n.text!r} is exactly {n.exact}; the contract carries whole USD, so {n.whole_usd:,} is used "
                "(rounded half away from zero)")[:900]})
        else:
            out.append({"code": "AMOUNT_CREDIT", "message": f"{n.text!r} is a credit; carried as {n.whole_usd:,} (negative)"[:900]})
    return out


def _combine_scope(det: ScopeDraft, other: ScopeDraft | None) -> tuple[ScopeDraft, bool]:
    """-> (combined, disagreed)."""
    if other is None or other.status == det.status:
        refs = det.refs + [r for r in (other.refs if other else []) if r not in det.refs]
        return ScopeDraft(det.status, refs, det.amount if det.amount is not None else (other.amount if other else None),
                          det.note), False
    if det.status == "MISSING":
        return other, False
    if other.status == "MISSING":
        return det, False
    refs = det.refs + [r for r in other.refs if r not in det.refs]
    return ScopeDraft("AMBIGUOUS", refs, note=f"extractors disagree: sweep={det.status} {other.status}"), True


def _lead_key(ld: LeadDraft | None) -> tuple[Any, ...] | None:
    return None if ld is None else (ld.basis, ld.lo_weeks, ld.hi_weeks, ld.ship_date, ld.approval_deadline)


async def build_quote(src: SourceSet, req: ExtractRequest, extractor: Extractor) -> tuple[dict[str, Any], dict[str, Any]]:
    """-> (QuoteExtraction dict, meta). ``meta`` = usage, disagreements, warnings, confidence inputs."""
    det = await TableExtractor().extract(src, req)
    primary: ExtractionDraft = det if extractor.name == "table" else await extractor.extract(src, req)
    if primary is not det:
        det, primary = reconcile_revisions([det, primary], src, req.rev)
    disagreements: list[str] = []
    warnings: list[dict[str, str]] = []
    compared = 0
    dropped = 0
    used: set[str] = set()

    def cid(ref: Ref | None) -> str | None:
        nonlocal dropped
        if ref is None:
            return None
        c = src.cite(ref.uid, ref.quote, ref.col)
        if c is None:
            dropped += 1
        else:
            used.add(c)
        return c

    # ---- line items
    lines, source = det.lines, "sweep/table"
    if primary is not det:
        if det.lines and primary.lines:
            compared += 1
            if sorted(x.amount for x in det.lines) != sorted(x.amount for x in primary.lines):
                disagreements.append("line_items")
        elif not det.lines:
            lines, source = primary.lines, primary.name
    li = []
    for ln in sorted(lines, key=lambda x: x.line):
        c = cid(ln.ref)
        if c is not None:
            li.append({"line": ln.line, "desc": ln.desc, "amount": ln.amount, "citation_id": c})
    if not li:
        raise _fail_with_usage("NOT_FOUND", "no cited line items found in the parsed documents (MISSING_DATA)",
                               primary.usage if primary is not det else None)

    # ---- printed total
    tot = det.printed_total
    if primary is not det:
        if tot and primary.printed_total:
            compared += 1
            if tot[0] != primary.printed_total[0]:
                disagreements.append("printed_total")
        elif not tot:
            tot = primary.printed_total
    if tot is None:
        raise _fail_with_usage("NOT_FOUND", "printed total not found in the parsed documents (MISSING_DATA)",
                               primary.usage if primary is not det else None)
    tc = cid(tot[1])
    if tc is None:
        raise _fail_with_usage("NOT_FOUND", "printed total could not be verified at its anchor (MISSING_DATA)",
                               primary.usage if primary is not det else None)

    # ---- alias
    alias = det.package_alias or primary.package_alias
    ac = cid(alias[1]) if alias else None
    if ac is None:
        ac = src.doc_anchor_cite()
        alias = (req.package_id, Ref("", ""))
        warnings.append({"code": "ALIAS_NOT_FOUND", "message": "no vendor package alias in the documents; used the RFQ package id"})
        if ac:
            used.add(ac)

    # ---- lead time
    ld = det.lead_time
    if primary is not det:
        if ld and primary.lead_time:
            compared += 1
            if _lead_key(ld) != _lead_key(primary.lead_time):
                disagreements.append("lead_time")
        elif not ld:
            ld = primary.lead_time
    lt: dict[str, Any]
    lc = cid(ld.ref) if ld else None
    if ld is None or lc is None:
        lc = src.doc_anchor_cite()
        if lc:
            used.add(lc)
        lt = {"raw": "", "basis": "UNSTATED", "citation_id": lc}
        warnings.append({"code": "LEAD_TIME_UNSTATED", "message": "no lead-time statement found"})
    else:
        lt = {"raw": ld.raw, "basis": ld.basis, "citation_id": lc}
        for k in ("lo_weeks", "hi_weeks", "ship_date", "approval_deadline"):
            if getattr(ld, k) is not None:
                lt[k] = getattr(ld, k)

    # ---- tech (all cited values kept; distinct values => conflict)
    hits = list(det.tech) + ([h for h in primary.tech if h not in det.tech] if primary is not det else [])
    if primary is not det:
        for p in {h.param for h in det.tech} & {h.param for h in primary.tech}:
            compared += 1
    tech = merge_hits(hits, src)
    for p, t in tech.items():
        used.update(t["citation_ids"])
        if t.get("conflict"):
            warnings.append({"code": "TECH_CONFLICT", "message": f"{p}: distinct cited values {t['value']}"})

    # ---- scope
    scope: dict[str, Any] = {}
    for item in req.scope_items:
        compared += 1
        other = primary.scope.get(item) if primary is not det else None
        if other is not None and other.status != "MISSING":
            other = ScopeDraft(other.status, [r for r in other.refs if src.cite(r.uid, r.quote, r.col)], other.amount, other.note)
            if not other.refs:                       # an unanchored claim is no claim: it cannot even create a disagreement
                dropped += 1
                other = None
        sd, dis = _combine_scope(det.scope[item], other)
        cids = []
        for r in sd.refs:
            c = cid(r)
            if c and c not in cids:
                cids.append(c)
        if sd.status not in ("MISSING",) and not cids:
            sd = ScopeDraft("MISSING", [], note="claimed status had no verifiable citation")
        if dis:
            disagreements.append(f"scope:{item}")
        entry: dict[str, Any] = {"status": sd.status, "citation_ids": cids}
        if sd.status == "INCLUDED_PRICED" and sd.amount is not None:
            entry["amount"] = sd.amount
        if sd.note:
            entry["note"] = sd.note
        scope[item] = entry

    result: dict[str, Any] = {
        "vendor_id": req.vendor_id, "rev": req.rev or det.rev or primary.rev or "A",
        "package_alias": {"text": alias[0], "citation_id": ac},
        "line_items": li, "printed_total": {"amount": tot[0], "citation_id": tc}, "scope": scope,
        "lead_time": lt, "tech": tech}
    invented = unseen_entities({"alias": alias[0], "lines": [x["desc"] for x in li], "tech": {k: v["value"] for k, v in tech.items()},
                                "lead": lt["raw"]}, corpus_of(src.docs), allow=[req.package_id, req.vendor_id])
    if invented:
        raise _fail_with_usage("UPSTREAM_ERROR", f"output guard: entities not present in any input document: {invented}",
                               primary.usage if primary is not det else None)
    try:
        T.QuoteExtraction.model_validate(result)  # Pydantic re-validation of whatever the extractor produced
    except ValidationError as e:
        raise _fail_with_usage("SCHEMA_VALIDATION_FAILED", f"extracted quote failed validation: {e.errors()[0]}",
                               primary.usage if primary is not det else None) from e
    amount_notes = list(det.amounts) + ([n for n in primary.amounts if n not in det.amounts] if primary is not det else [])
    warnings += _amount_warnings(amount_notes)
    if (vw := validity_warning(src, req.quote_date)) is not None:
        warnings.append(vw)
    meta = {"amount_notes": amount_notes, "usage": primary.usage, "disagreements": disagreements, "warnings": warnings, "compared": compared,
            "dropped": dropped, "used": used, "line_sum": sum(x["amount"] for x in li), "source": source,
            "deterministic": primary.name == "table" or getattr(extractor, "deterministic", False)}
    return result, meta


async def extract_quote_impl(args: dict[str, Any], store: BlobStore, extractor: Extractor, pricing: Pricing | None) -> ToolOutcome:
    refs = args["parsed_doc_refs"]
    docs = [load_parsed_document(store, r) for r in refs]
    src = SourceSet(docs, refs)
    # ``load_parsed_document`` flattens a ParsedEmail into a document and drops its ``date``; the quote date (R-67) is the
    # email's own Date header, so read it from the raw blobs.
    req = ExtractRequest(vendor_id=args["vendor_id"], package_id=args["package_id"], scope_items=list(args["scope_items"]),
                         rev=args.get("rev"), quote_date=quote_date_of([get_json(store, r) for r in refs]))
    try:
        result, meta = await build_quote(src, req, extractor)
    except ToolFailure as exc:
        attach_usage_warning(exc, None, pricing)
        raise
    dis = meta["disagreements"]
    money_dis = [d for d in dis if not d.startswith("scope:")]
    claims = max(1, len(meta["used"]) + meta["dropped"])
    agreement = 1.0 - min(1.0, len(dis) / max(1, meta["compared"]))
    arith = 1.0 if meta["line_sum"] == result["printed_total"]["amount"] else conf.ARITHMETIC_VENDOR_MISMATCH
    confidence = conf.composite(
        extraction=conf.extraction_quality(docs), citation_coverage=len(meta["used"]) / claims, arithmetic=arith,
        cross_source_agreement=agreement, method="deterministic" if meta["deterministic"] else "rule_composite",
        rationale=f"extractor={extractor.name}; disagreements={dis or 'none'}; dropped_unverifiable={meta['dropped']}")
    warnings = list(meta["warnings"])
    for d in dis:
        warnings.append({"code": "EXTRACTOR_DISAGREEMENT", "message": d})
    warnings += usage_warning(meta["usage"], pricing)
    hitl = None
    status = "OK"
    if money_dis:
        status = "NEEDS_HUMAN"
        hitl = {"required": True, "blocking": True, "reasons": [{
            "trigger_type": "LOW_CONFIDENCE", "severity": "HIGH",
            "message": f"extractor and deterministic baseline disagree on {', '.join(money_dis)}; deterministic value used"[:400],
            "citation_ids": sorted(meta["used"])[:20]}]}
    elif any(v["status"] == "AMBIGUOUS" for v in result["scope"].values()) or any(
            t.get("conflict") for t in result["tech"].values()):
        status = "PARTIAL"
    cents = [n for n in meta["amount_notes"] if n.kind == "CENTS"]
    if cents:   # non-blocking: the whole-USD contract cannot carry cents, so surface the exact figures for review
        reason = {"trigger_type": "LOW_CONFIDENCE", "severity": "MEDIUM",
                  "message": ("quote figures with cents were rounded to whole USD: "
                              + ", ".join(f"{n.text} -> {n.whole_usd:,}" for n in cents))[:400],
                  "citation_ids": sorted(meta["used"])[:20]}
        hitl = {"required": True, "blocking": bool(hitl and hitl["blocking"]),
                "reasons": ((hitl or {}).get("reasons") or []) + [reason]}
    return ToolOutcome(result=result, status=status, hitl=hitl, citations=src.citation_objects(meta["used"]),
                       warnings=warnings or None, confidence=confidence)
