"""Live Claude Sonnet 5.5 implementations (INCONCLUSIVE without a key): requirements extraction and the
vendor-text -> parameter mapper. The model returns unit ids + verbatim quotes; Python parses values and verifies."""
from __future__ import annotations

import re
from typing import Any

from amber_specialist_common.claude_prompts import UNIT_RULES, S, array_of, obj
from amber_specialist_common.llm import StructuredLLM
from amber_specialist_common.sources import SourceSet, render_units
from amber_specialist_common.tech import BLANKET, LABELS, NUMERIC, TechHit, interpret

from mcp_spec_compliance.check import MapResult
from mcp_spec_compliance.requirements import CRITICAL_PARAMS, UNITS, ReqDraft, RequirementsDraft, detect_section_revision

REQ_SYSTEM = ("You read a construction specification section and list its technical requirements. " + UNIT_RULES +
              " For each requirement give the clause number as printed, the parameter name from the allowed list, the "
              "requirement text for the value (value_text), the comparison (>= for 'minimum', <= for 'maximum', else ==), "
              "and whether the spec treats it as critical.")
MAP_SYSTEM = ("You map a vendor's free-text statements onto typed parameters. " + UNIT_RULES +
              " Return every distinct value you see per parameter (do not choose). A blanket statement such as 'fully per "
              "plans and specs' goes in blanket_claims.")


def req_schema() -> dict[str, Any]:
    return obj({"requirements": array_of(obj({
        "clause": S, "req_id": S, "param": {"type": "string", "enum": sorted(LABELS)}, "value_text": S,
        "op": {"type": "string", "enum": [">=", "<=", "=="]}, "critical": {"type": "boolean"}, "unit_id": S, "quote": S}))})


def map_schema() -> dict[str, Any]:
    return obj({"tech": array_of(obj({"param": {"type": "string", "enum": sorted(LABELS)}, "value_text": S, "unit_id": S, "quote": S})),
                "blanket_claims": array_of(obj({"unit_id": S, "quote": S}))})


class ClaudeRequirementsExtractor:
    name = "claude"
    deterministic = False
    cache_id = "claude-sonnet-5-5-v1"

    def __init__(self, llm: StructuredLLM) -> None:
        self.llm = llm

    async def extract(self, src: SourceSet) -> RequirementsDraft:
        res = await self.llm.complete(system=REQ_SYSTEM, schema=req_schema(),
                                      messages=[{"role": "user", "content": f"SPEC\n{render_units(src)}"}])
        section, revision = detect_section_revision(src)
        reqs: list[ReqDraft] = []
        for i, it in enumerate(res.data.get("requirements", []), start=1):
            got = interpret(it["param"], it["value_text"])
            if not got or not src.cite(it["unit_id"], it["quote"]):
                continue
            critical = it["param"] in CRITICAL_PARAMS or (it["param"] not in UNITS and bool(it["critical"]))
            op = it["op"] if it["param"] in NUMERIC else "=="
            reqs.append(ReqDraft(it["req_id"] or f"R-{i:02d}", it["clause"], it["param"], op, got[0], critical,
                                 it["unit_id"], it["quote"].strip(), UNITS.get(it["param"])))
        return RequirementsDraft(section, revision, reqs, usage=res.usage)


class ClaudeParamMapper:
    name = "claude"
    deterministic = False

    def __init__(self, llm: StructuredLLM) -> None:
        self.llm = llm

    async def map(self, src: SourceSet, params: list[str]) -> MapResult:
        res = await self.llm.complete(system=MAP_SYSTEM, schema=map_schema(), messages=[{
            "role": "user", "content": f"Parameters of interest: {', '.join(params)}\n\nDOCUMENTS\n{render_units(src)}"}])
        hits: list[TechHit] = []
        for it in res.data.get("tech", []):
            got = interpret(it["param"], it["value_text"])
            if got and src.cite(it["unit_id"], it["quote"]):
                hits.append(TechHit(it["param"], got[0], it["unit_id"], it["quote"].strip()))
        for it in res.data.get("blanket_claims", []):
            if src.cite(it["unit_id"], it["quote"]):
                hits.append(TechHit(BLANKET, re.sub(r"\s+", " ", it["quote"]).strip(), it["unit_id"], it["quote"].strip()))
        return MapResult(hits, res.usage)
