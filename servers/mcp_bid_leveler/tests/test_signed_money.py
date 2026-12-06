"""R1 #31 S1: the LLM-extraction path parses money signed and cents-exact (same AmountNotes as the table extractor)."""
from __future__ import annotations

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import LlmResult, LlmUsage
from amber_specialist_common.sources import SourceSet
from mcp_bid_leveler.allowances import load_allowances
from mcp_bid_leveler.claude_extractor import ClaudeExtractor
from mcp_bid_leveler.drafts import ExtractRequest

pytestmark = pytest.mark.anyio

CREDIT_PAREN, CREDIT_MINUS, CENTS = "($12,000)", "-$12,000", "$4,500.25"


class FakeLLM:
    """Replay-style StructuredLLM: returns a canned structured response; never calls a model."""

    def __init__(self, data):
        self.data = data

    async def complete(self, *, system, messages, schema):
        return LlmResult(self.data, LlmUsage(calls=0))


def _doc():
    d = T.Doc("quote_pdf")
    for t in (f"Line 1 Switchgear lineup {CENTS}", f"Line 2 Early-pay credit {CREDIT_PAREN}",
              f"Line 3 Freight credit {CREDIT_MINUS}", f"Quote total {CREDIT_MINUS}"):
        d.block(1, t)
    return d.build()


async def test_llm_extraction_keeps_credit_sign_and_cents_and_emits_notes():
    src = SourceSet([_doc()])

    def li(n, uid, desc, amt):
        return {"line": n, "unit_id": uid, "desc_quote": desc, "amount_quote": amt}

    data = {"package_alias": [], "lead_time": [], "scope": [], "tech": [], "blanket_claims": [], "rev": [],
            "line_items": [li(1, "d0/b0", "Switchgear lineup", CENTS), li(2, "d0/b1", "Early-pay credit", CREDIT_PAREN),
                           li(3, "d0/b2", "Freight credit", CREDIT_MINUS)],
            "printed_total": [{"unit_id": "d0/b3", "amount_quote": CREDIT_MINUS}]}
    d = await ClaudeExtractor(FakeLLM(data)).extract(src, ExtractRequest("V", "P", []))
    assert [(x.line, x.amount) for x in d.lines] == [(1, 4500), (2, -12000), (3, -12000)]   # cents rounded + reported, credits negative
    assert d.printed_total[0] == -12000
    kinds = {(n.kind, n.text, n.exact) for n in d.amounts}
    assert kinds == {("CENTS", CENTS, "4500.25"), ("CREDIT", CREDIT_MINUS, "-12000"), ("CREDIT", CREDIT_PAREN, "-12000")}


def _allowances(store, amount_text):
    d = T.Doc("allow_xlsx", method="xlsx")
    d.sheet("Leveling Allowances", {"A1": "Scope item", "B1": "Allowance", "A2": "freight", "B2": amount_text})
    return load_allowances(store, put_json(store, d.build()), ["freight"])


@pytest.mark.parametrize("text,expected", [("$4,500", 4500), ("4500.00", 4500), (CREDIT_PAREN, None), (CREDIT_MINUS, None), (CENTS, None)])
def test_allowance_is_whole_nonnegative_dollars_never_sign_flipped(store, text, expected):
    out, _, bad = _allowances(store, text)
    if expected is None:
        assert out == {} and bad == ["freight"]      # ambiguous -> reported, not +12000 / not guessed
    else:
        assert out["freight"].amount == expected and bad == []
