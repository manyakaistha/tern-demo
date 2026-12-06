"""``ClaudeExtractor``: Claude Sonnet 5.5 structured output over block-IDed text (live path; INCONCLUSIVE without a key).

The model returns unit ids + verbatim quotes only. Python then (1) re-locates every quote at its unit, (2) parses
every amount / lead time / parameter value out of the cited text, (3) drops anything unverifiable. Output is
re-validated with Pydantic and ``validate_boundary`` by ``extract_quote`` / ``register_tool``.
"""
from __future__ import annotations

from typing import Any

from amber_specialist_common.claude_prompts import CITED, UNIT_RULES, I, S, array_of, obj
from amber_specialist_common.llm import StructuredLLM
from amber_specialist_common.sources import SourceSet, norm_ws, render_units
from amber_specialist_common.tech import BLANKET, LABELS, TechHit, interpret

from mcp_bid_leveler.amounts import to_whole_usd
from mcp_bid_leveler.drafts import ExtractionDraft, ExtractRequest, LeadDraft, LineDraft, Ref, ScopeDraft
from mcp_bid_leveler.lead_time import parse_lead_time

STATUSES = ["INCLUDED_PRICED", "INCLUDED_ZERO", "EXCLUDED", "MISSING"]
SYSTEM = (
    "You extract a vendor's construction-equipment quotation into structured fields for a bid-leveling system. "
    + UNIT_RULES
    + " Scope status per requested scope item: INCLUDED_PRICED = its own priced line item; INCLUDED_ZERO = stated as "
      "included or $0; EXCLUDED = excluded, by others, not included, FOB-factory style carve-outs or available only at "
      "additional cost (read footnotes and clarifications); MISSING = no evidence. Technical parameters: return the "
      "parameter name from the allowed list, the value as written in the quote (value_text) and the unit/cell it is in. "
      "A blanket statement such as 'fully per plans and specs' goes in blanket_claims, never in tech. "
      "Report every distinct value you see for a parameter (do not pick one)."
)


def schema(scope_items: list[str]) -> dict[str, Any]:
    return obj({
        "package_alias": array_of(CITED),
        "line_items": array_of(obj({"line": I, "unit_id": S, "desc_quote": S, "amount_quote": S})),
        "printed_total": array_of(obj({"unit_id": S, "amount_quote": S})),
        "scope": array_of(obj({"item": {"type": "string", "enum": scope_items or [""]}, "status": {"type": "string", "enum": STATUSES},
                               "evidence": array_of(CITED)})),
        "lead_time": array_of(CITED),
        "tech": array_of(obj({"param": {"type": "string", "enum": sorted(LABELS)}, "value_text": S, "unit_id": S, "quote": S})),
        "blanket_claims": array_of(CITED),
        "rev": array_of(obj({"letter": S, "unit_id": S, "quote": S})),
    })


class ClaudeExtractor:
    name = "claude"
    deterministic = False

    def __init__(self, llm: StructuredLLM) -> None:
        self.llm = llm

    async def extract(self, src: SourceSet, req: ExtractRequest) -> ExtractionDraft:
        user = (f"Vendor {req.vendor_id}; RFQ package {req.package_id}. Requested scope items: {', '.join(req.scope_items)}.\n\n"
                f"DOCUMENTS\n{render_units(src)}")
        res = await self.llm.complete(system=SYSTEM, messages=[{"role": "user", "content": user}], schema=schema(req.scope_items))
        return parse_response(res.data, src, req, res.usage)


def _unit_ok(src: SourceSet, uid: str, quote: str, col: str | None = None) -> Ref | None:
    return Ref(uid, quote.strip(), col) if src.cite(uid, quote.strip(), col) else None


def parse_response(data: dict[str, Any], src: SourceSet, req: ExtractRequest, usage) -> ExtractionDraft:  # noqa: ANN001
    d = ExtractionDraft(name="claude", usage=usage)

    def parse_money(text: object) -> int | None:
        """Signed, cents-exact parse (credits stay negative; cents/credits recorded as AmountNote, never silent)."""
        r = to_whole_usd(text)
        if r is None:
            return None
        if r[1] is not None and r[1] not in d.amounts:
            d.amounts.append(r[1])
        return r[0]

    for it in data.get("line_items", []):
        amt = parse_money(it["amount_quote"])
        ref = _unit_ok(src, it["unit_id"], it["amount_quote"])
        u = src.by_uid.get(it["unit_id"])
        if amt is None or ref is None or u is None or norm_ws(it["desc_quote"]).lower() not in norm_ws(u.text).lower():
            d.notes.append(f"line item dropped: {it}")
            continue
        d.lines.append(LineDraft(int(it["line"]), it["desc_quote"].strip(), amt, ref))
    for it in data.get("printed_total", [])[:1]:
        amt, ref = parse_money(it["amount_quote"]), _unit_ok(src, it["unit_id"], it["amount_quote"])
        if amt is not None and ref is not None:
            d.printed_total = (amt, ref)
    for it in data.get("package_alias", [])[:1]:
        ref = _unit_ok(src, it["unit_id"], it["quote"])
        if ref:
            d.package_alias = (it["quote"].strip(), ref)
    for it in data.get("scope", []):
        refs = [r for e in it["evidence"] if (r := _unit_ok(src, e["unit_id"], e["quote"]))]
        if it["status"] == "MISSING" or not refs:
            d.scope[it["item"]] = ScopeDraft("MISSING", [])
            continue
        amount = None
        if it["status"] == "INCLUDED_PRICED":
            amount = next((a for e in it["evidence"] if (a := parse_money(e["quote"])) is not None), None)
        d.scope[it["item"]] = ScopeDraft(it["status"], refs, amount)
    for it in data.get("lead_time", [])[:1]:
        p = parse_lead_time(it["quote"])
        ref = _unit_ok(src, it["unit_id"], p["raw"]) if p else None
        if p and ref:
            d.lead_time = LeadDraft(p["raw"], p["basis"], ref, p.get("lo_weeks"), p.get("hi_weeks"), p.get("ship_date"),
                                    p.get("approval_deadline"))
    for it in data.get("tech", []):
        got = interpret(it["param"], it["value_text"])
        if got and src.cite(it["unit_id"], it["quote"]):
            d.tech.append(TechHit(it["param"], got[0], it["unit_id"], it["quote"].strip()))
    for it in data.get("blanket_claims", []):
        if src.cite(it["unit_id"], it["quote"]):
            d.tech.append(TechHit(BLANKET, it["quote"].strip(), it["unit_id"], it["quote"].strip()))
    d.rev = (data.get("rev") or [{}])[0].get("letter") or None
    for item in req.scope_items:
        d.scope.setdefault(item, ScopeDraft("MISSING", []))
    return d
