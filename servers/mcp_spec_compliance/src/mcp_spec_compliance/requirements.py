"""``extract_requirements``: spec ParsedDocument -> typed ``spec_requirements`` (param, op, value, critical, clause cite).

Implementations of ``RequirementsExtractor``:
* ``ClauseRequirementsExtractor`` (deterministic, no LLM): ``<clause> <Label>: <value> [R-nn]`` clause lines;
* ``ClaudeRequirementsExtractor`` (live, ``claude_impl.py``).
Results are cached per spec revision (artifact sha256 + extractor id) under ``$AMBER_BLOB_DIR/_cache/requirements``.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome
from amber_specialist_common import confidence as conf
from amber_specialist_common.blobio import get_json, load_parsed_document
from amber_specialist_common.llm import LlmUsage, Pricing, attach_usage_warning, usage_warning
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import NUMERIC, interpret, norm_value, param_for_label

# severity rules, blueprint 5.2 (research/02 section 3.4, [Inferred, engineering judgment])
CRITICAL_PARAMS = {"standard", "interrupting_rating_kA_480V", "main_bus_ampacity_A", "bus_material", "breaker_type",
                   "arc_flash_mitigation", "seismic_certification", "enclosure_type", "approved_manufacturer"}
JUDGEMENT_PARAMS = {"warranty_months", "bus_plating"}      # MINOR plus a note routed to the EOR
UNITS = {"interrupting_rating_kA_480V": "kA", "main_bus_ampacity_A": "A", "warranty_months": "months"}

CLAUSE = re.compile(r"^\s*(?P<clause>\d+(?:\.\d+)+(?:\.[A-Z])?)\s+(?P<body>\S.*?)\s*$")
TAG = re.compile(r"\[(R-\d+)\]")
SEV = re.compile(r"\[(CRITICAL|MINOR)\]", re.I)
LABELED = re.compile(r"^(?P<label>[A-Za-z][A-Za-z /&@’'-]{2,40}?)\s*:\s*(?P<value>\S.*)$")
SECTION = re.compile(r"\b(\d{2}\s\d{2}\s\d{2})\b")
# requirement-like prose (not a numbered clause): used only to detect spec text the clause parser would silently skip
REQ_LIKE = re.compile(r"\b(?:shall|must|required|minimum|maximum|not\s+less\s+than|at\s+least)\b|\[R-\d+\]", re.I)
REVISION = re.compile(r"\b(?:Revision|Rev\.?|Addendum)\s+([A-Za-z0-9]+)\b")


@dataclass
class ReqDraft:
    req_id: str
    clause: str
    param: str
    op: str
    value: Any
    critical: bool
    uid: str
    quote: str
    unit: str | None = None


@dataclass
class RequirementsDraft:
    spec_section: str
    revision: str
    requirements: list[ReqDraft]
    usage: LlmUsage = field(default_factory=LlmUsage)
    unmapped: list[str] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)     # requirement-like lines outside any numbered clause


class RequirementsExtractor(Protocol):
    name: str
    deterministic: bool
    cache_id: str

    async def extract(self, src: SourceSet) -> RequirementsDraft: ...


def detect_section_revision(src: SourceSet) -> tuple[str, str]:
    section = revision = None
    for u in src.units:
        if u.kind != "block":
            continue
        section = section or (SECTION.search(u.text).group(1) if SECTION.search(u.text) else None)
        revision = revision or (REVISION.search(u.text).group(1) if REVISION.search(u.text) else None)
    return section or "unknown", revision or "sha:" + src.docs[0]["artifact_id"].split(":", 1)[1][:12]


class ClauseRequirementsExtractor:
    name = "clause"
    deterministic = True
    cache_id = "clause-v3"

    async def extract(self, src: SourceSet) -> RequirementsDraft:
        section, revision = detect_section_revision(src)
        reqs: list[ReqDraft] = []
        unmapped: list[str] = []
        uncovered: list[str] = []
        for u in src.units:
            if u.kind != "block":
                continue
            for line in u.text.splitlines() or [u.text]:
                m = CLAUSE.match(line)
                if not m:
                    if REQ_LIKE.search(line) and not SECTION.search(line):
                        uncovered.append(line.strip()[:120])
                    continue
                body = m["body"]
                tag = TAG.search(body)
                sev = SEV.search(body)
                body = SEV.sub("", TAG.sub("", body)).strip()
                lm = LABELED.match(body)
                param = param_for_label(lm["label"]) if lm else None
                value_text = lm["value"] if lm else body
                if not lm and re.search(r"\bshall comply with\s+UL\b", body, re.I):
                    param = "standard"
                got = interpret(param, value_text) if param else None
                if not (param and got):
                    unmapped.append(line.strip()[:120])
                    continue
                value, _ = got
                low = value_text.lower()
                op = "=="
                if param in NUMERIC:
                    op = "<=" if re.search(r"\bmaximum\b|not\s+(?:more|greater)\s+than|\bat\s+most\b", low) else ">="
                critical = (sev.group(1).upper() == "CRITICAL") if sev else param in CRITICAL_PARAMS
                reqs.append(ReqDraft(tag.group(1) if tag else f"R-{len(reqs) + 1:02d}", m["clause"], param, op, value,
                                     critical, u.uid, line.strip(), UNITS.get(param)))
        # With no numbered clause at all the zero-requirements path already escalates; this is the mixed case.
        return RequirementsDraft(section, revision, reqs, unmapped=unmapped, uncovered=uncovered if reqs or unmapped else [])


# ------------------------------------------------------------------------------------------------ cache
class RequirementsCache:
    def __init__(self, store: BlobStore) -> None:
        self.dir = Path(store.root) / "_cache" / "requirements"

    def path(self, artifact_id: str, extractor_id: str) -> Path:
        return self.dir / f"{artifact_id.split(':', 1)[1]}.{extractor_id}.json"

    def get(self, artifact_id: str, extractor_id: str) -> dict[str, Any] | None:
        p = self.path(artifact_id, extractor_id)
        return json.loads(p.read_text()) if p.is_file() else None

    def put(self, artifact_id: str, extractor_id: str, value: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.path(artifact_id, extractor_id)
        tmp = p.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(value, sort_keys=True))
        os.replace(tmp, p)


def requirement_dict(r: ReqDraft, cid: str) -> dict[str, Any]:
    d = {"req_id": r.req_id, "clause": r.clause, "param": r.param, "op": r.op, "value": r.value, "critical": r.critical,
         "citation_id": cid}
    if r.unit:
        d["unit"] = r.unit
    return d


def changed_ids(prev: list[dict[str, Any]], cur: list[dict[str, Any]]) -> list[str]:
    key = lambda r: (r["param"], r["op"], norm_value(r["value"]), r["critical"])  # noqa: E731
    a, b = {r["req_id"]: key(r) for r in prev}, {r["req_id"]: key(r) for r in cur}
    return sorted(i for i in set(a) | set(b) if a.get(i) != b.get(i))


async def build_requirements(src: SourceSet, ex: RequirementsExtractor) -> tuple[dict[str, Any], dict[str, Any], RequirementsDraft]:
    draft = await ex.extract(src)
    reqs, dropped = [], 0
    for r in draft.requirements:
        cid = src.cite(r.uid, r.quote)
        if cid is None:
            dropped += 1
            continue
        reqs.append(requirement_dict(r, cid))
    result = {"spec_section": draft.spec_section, "revision": draft.revision, "requirements": reqs,
              "changed_since_previous": []}
    return result, {"dropped": dropped, "unmapped": draft.unmapped, "uncovered": draft.uncovered}, draft


async def extract_requirements_impl(args: dict[str, Any], store: BlobStore, ex: RequirementsExtractor,
                                    pricing: Pricing | None) -> ToolOutcome:
    ref = args["spec_ref"]
    doc = load_parsed_document(store, ref)
    cache = RequirementsCache(store)
    hit = cache.get(doc["artifact_id"], ex.cache_id)
    warnings: list[dict[str, str]] = []
    if hit is not None:
        result, citations, usage = hit["result"], hit["citations"], LlmUsage()
        meta = {"dropped": 0, "unmapped": [], "uncovered": (hit.get("meta") or {}).get("uncovered", [])}
        cached = True
    else:
        src = SourceSet([doc], [ref])
        try:
            result, meta, draft = await build_requirements(src, ex)
        except ToolFailure as exc:
            attach_usage_warning(exc, None, pricing)
            raise
        citations, usage, cached = src.citation_objects({r["citation_id"] for r in result["requirements"]}), draft.usage, False
        cache.put(doc["artifact_id"], ex.cache_id, {"result": result, "citations": citations, "meta": meta})
    result = json.loads(json.dumps(result))
    if args.get("previous_requirements_ref"):
        prev = get_json(store, args["previous_requirements_ref"], "previous requirements")
        prev = prev.get("result", prev)
        result["changed_since_previous"] = changed_ids(prev["requirements"], result["requirements"])
    if cached:
        warnings.append({"code": "CACHE_HIT", "message": f"requirements cached for spec revision {result['revision']}"})
    for u in meta["unmapped"]:
        warnings.append({"code": "CLAUSE_NOT_MAPPED", "message": u})
    for u in meta["uncovered"]:
        warnings.append({"code": "UNNUMBERED_REQUIREMENT_TEXT", "message": u})
    if meta["dropped"]:
        warnings.append({"code": "UNVERIFIED_REQUIREMENT_DROPPED", "message": f"{meta['dropped']} requirement(s) had no verifiable clause citation"})
    warnings += usage_warning(usage, pricing)
    n = len(result["requirements"])
    confidence = conf.composite(
        extraction=conf.extraction_quality([doc]), citation_coverage=n / max(1, n + meta["dropped"]), arithmetic=1.0,
        cross_source_agreement=1.0, method="deterministic" if ex.deterministic else "rule_composite",
        rationale=f"extractor={ex.name}; {n} requirements, {len(meta['unmapped'])} clause lines unmapped")
    if n == 0:
        # R-14a: a spec with 0 extractable requirements must never read as "nothing to violate".
        warnings.append({"code": "NO_REQUIREMENTS_EXTRACTED", "message": zero_requirements_message(meta)})
        return ToolOutcome(result=result, citations=citations, status="NEEDS_HUMAN", warnings=warnings, confidence=confidence,
                           hitl={"required": True, "blocking": True, "reasons": [{
                               "trigger_type": "MISSING_DATA", "severity": "HIGH", "message": zero_requirements_message(meta)}]})
    if meta["uncovered"]:
        # Numbered clauses exist but requirement-like text sits outside them: it was NOT extracted, so a human must confirm.
        msg = (f"{len(meta['uncovered'])} requirement-like line(s) are not in a numbered clause and were not extracted "
               f"(e.g. {meta['uncovered'][0]!r}); a human must confirm they impose no further requirements")[:400]
        return ToolOutcome(result=result, citations=citations, status="NEEDS_HUMAN", warnings=warnings, confidence=confidence,
                           hitl={"required": True, "blocking": True, "reasons": [{
                               "trigger_type": "MISSING_DATA", "severity": "HIGH", "message": msg}]})
    return ToolOutcome(result=result, citations=citations, warnings=warnings or None, confidence=confidence)


def zero_requirements_message(meta: dict[str, Any] | None = None) -> str:
    unmapped = len((meta or {}).get("unmapped") or [])
    return ("0 requirements could be extracted from the spec (clauses must be numbered like '2.1.A Label: value'); "
            + (f"{unmapped} clause line(s) were not mapped; " if unmapped else "")
            + "a spec with no requirements is never treated as compliant, a human must supply or confirm the requirements")[:400]
