"""R1-M2 extractor guards (R-14b, R-67): cents, both credit forms, "N weeks" lead times, quote validity.

Real documents through the real ``extract_quote`` tool (and ``level_bids``), contract-checked by ``call_checked``."""
from __future__ import annotations

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.sources import SourceSet
from mcp_bid_leveler.amounts import parse_amount, to_whole_usd
from mcp_bid_leveler.drafts import ExtractRequest
from mcp_bid_leveler.lead_time import parse_lead_time
from mcp_bid_leveler.server import SERVER
from mcp_bid_leveler.table_extractor import TableExtractor
from mcp_bid_leveler.validity import parse_validity, valid_until, quote_date_of

pytestmark = pytest.mark.anyio
SC = T.scenario()


def text_quote(lines: list[str], total: str, *extra: str, name: str = "quote_guard") -> dict:
    d = T.Doc(name, pages=2)
    d.block(1, "Guard Test Co - Quotation Rev A", "heading")
    d.block(1, "Equipment: 480V Main Dist Swgr MSG-2")
    for i, (desc, amt) in enumerate((x.rsplit("|", 1) for x in lines), start=1):
        d.block(1, f"{i} {desc} {amt}")
    d.block(1, f"Total {total}")
    for e in extra:
        d.block(2, e)
    return d.build()


def table_quote(rows: list[tuple[str, str]], total: str) -> dict:
    d = T.Doc("quote_guard_table", pages=1)
    d.block(1, "Guard Test Co - Quotation Rev A", "heading")
    d.block(1, "Equipment: 480V Main Dist Swgr MSG-2")
    d.table("t1", ["Line", "Description", "Amount"],
            [(1, {"Line": str(i), "Description": desc, "Amount": amt}) for i, (desc, amt) in enumerate(rows, start=1)]
            + [(1, {"Line": "", "Description": "Total", "Amount": total})])
    return d.build()


# ------------------------------------------------------------------------------------------------ unit: the grammar
def test_parse_amount_keeps_cents_and_both_credit_forms():
    assert str(parse_amount("$1,294,350.50")) == "1294350.50"
    assert parse_amount("($12,000)") == -12000 and parse_amount("-$12,000") == -12000 and parse_amount("$-12,000") == -12000
    assert parse_amount("($4,500.25)") == parse_amount("-4,500.25") and str(parse_amount("($4,500.25)")) == "-4500.25"
    assert parse_amount("$0 - included") == 0 and parse_amount("1,128,400") == 1128400 and parse_amount("Amount") is None


def test_to_whole_usd_reports_cents_and_credits_never_rounds_silently():
    assert to_whole_usd("$1,128,400") == (1128400, None)                      # Alpha figures are untouched
    v, note = to_whole_usd("$1,294,350.50")
    assert v == 1294351 and note.kind == "CENTS" and note.exact == "1294350.50"
    v, note = to_whole_usd("($12,000)")
    assert v == -12000 and note.kind == "CREDIT"
    assert to_whole_usd("-$4,500.25")[0] == -4500 and to_whole_usd("-$4,500.50")[0] == -4501   # away from zero


@pytest.mark.parametrize("raw", ["Lead time: 40 weeks", "Delivery: 40 weeks", "Lead time: 40 wks"])
def test_n_weeks_lead_time_parses_to_numeric_weeks(raw):
    p = parse_lead_time(raw)
    assert p is not None and (p["lo_weeks"], p["hi_weeks"]) == (40, 40) and p["basis"] == "UNSTATED"


def test_validity_grammar_and_expiry_date():
    from datetime import date
    assert parse_validity("This quotation is valid for 30 days from its date.").days == 30
    assert parse_validity("Quote valid 60 days.").days == 60 and parse_validity("Validity: 60 days.").days == 60
    assert parse_validity("Pricing valid until 2027-01-05").until == date(2027, 1, 5)
    assert parse_validity("valid through January 5, 2027").until == date(2027, 1, 5)
    assert parse_validity("Lead time: 34 weeks") is None
    qd = quote_date_of([{"date": "2026-12-07T09:00:00Z"}])
    assert valid_until(parse_validity("valid for 30 days"), qd) == date(2027, 1, 6)
    assert valid_until(parse_validity("valid for 30 days"), None) is None


# ------------------------------------------------------------------------------------------------ the extractor
async def test_text_lines_keep_cents_and_both_credit_forms_with_a_discrepancy_free_total():
    doc = text_quote(["Switchgear lineup|$1,306,350.50", "Volume discount|($12,000)", "Prompt-pay credit|-$3,000"], "$1,291,350.50")
    d = await TableExtractor().extract(SourceSet([doc]), ExtractRequest("V-G", "P", []))
    assert [x.amount for x in d.lines] == [1306351, -12000, -3000]
    assert d.printed_total[0] == 1291351 == sum(x.amount for x in d.lines)
    assert sorted(n.kind for n in d.amounts) == ["CENTS", "CENTS", "CREDIT", "CREDIT"]


async def test_table_cells_with_cents_and_credits(extract):
    doc = table_quote([("Switchgear lineup", "$1,306,350.50"), ("Volume discount", "($12,000)")], "$1,294,350.50")
    env = await extract([doc], "V-G")
    assert [li["amount"] for li in env["result"]["line_items"]] == [1306351, -12000]
    assert env["result"]["printed_total"]["amount"] == 1294351
    codes = [w["code"] for w in env["warnings"]]
    assert codes.count("AMOUNT_CENTS_ROUNDED") == 2 and codes.count("AMOUNT_CREDIT") == 1
    assert any("1294350.50" in w["message"] for w in env["warnings"])           # the exact cents are surfaced, not lost
    assert env["status"] == "OK" and env["hitl"]["required"] and not env["hitl"]["blocking"]
    assert env["hitl"]["reasons"][0]["trigger_type"] == "LOW_CONFIDENCE"


async def test_a_credit_is_netted_by_the_leveler_not_added(store, client, extract):
    doc = table_quote([("Switchgear lineup", "$1,000,000"), ("Volume discount", "-$12,000")], "$988,000")
    env = await extract([doc], "V-G")
    assert [li["amount"] for li in env["result"]["line_items"]] == [1000000, -12000]
    lev = await T.call_checked(client, SERVER, "level_bids", {
        "quote_refs": [put_json(store, env)], "allowances_ref": put_json(store, T.budget_workbook()), "scope_items": SC["scope_items"]})
    row = next(r for r in lev["result"]["bid_tab"] if r["vendor_id"] == "V-G")
    assert row["line_item_sum"] == 988000 and row["printed_total"] == 988000 and row["arithmetic_ok"] is True   # not 1,012,000
    assert row["leveled_total"] == 988000 + sum(a["amount"] for a in row["adders"])


async def test_alpha_oracles_are_unchanged_by_the_new_money_grammar(extract):
    env = await extract([T.va_quote()], "V-A")
    assert env["result"]["printed_total"]["amount"] == 1128400
    assert not [w for w in env.get("warnings", []) if w["code"].startswith("AMOUNT_")]
    assert env["status"] == "OK"


async def test_forty_weeks_lead_time_extracts_with_numeric_weeks(extract):
    doc = text_quote(["Switchgear lineup|$1,000,000"], "$1,000,000", "Lead time: 40 weeks")
    env = await extract([doc], "V-G")
    lt = env["result"]["lead_time"]
    assert (lt["lo_weeks"], lt["hi_weeks"], lt["basis"]) == (40, 40, "UNSTATED") and lt["raw"] == "40 weeks"


# ------------------------------------------------------------------------------------------------ R-67: validity
async def test_validity_is_exposed_with_the_computed_expiry_date_for_the_harness(extract):
    doc = text_quote(["Switchgear lineup|$1,000,000"], "$1,000,000", "This quotation is valid for 30 days from its date.")
    mail = T.vb_email_parsed()                                                  # dated 2026-12-07
    env = await extract([mail, doc], "V-G")
    w = next(x for x in env["warnings"] if x["code"] == "QUOTE_VALIDITY")
    assert "valid_until=2027-01-06" in w["message"] and "quote_date=2026-12-07" in w["message"] and "validity_days=30" in w["message"]


async def test_absolute_validity_date_needs_no_quote_date_and_unknown_is_labelled(extract):
    abs_doc = text_quote(["Switchgear lineup|$1,000,000"], "$1,000,000", "Prices valid until 2027-01-05.", name="q_abs")
    w = next(x for x in (await extract([abs_doc], "V-G"))["warnings"] if x["code"] == "QUOTE_VALIDITY")
    assert "valid_until=2027-01-05" in w["message"]
    rel_doc = text_quote(["Switchgear lineup|$1,000,000"], "$1,000,000", "Validity: 30 days", name="q_rel")
    w = next(x for x in (await extract([rel_doc], "V-G"))["warnings"] if x["code"] == "QUOTE_VALIDITY")
    assert "valid_until=unknown" in w["message"] and "quote_date=unknown" in w["message"]
    none_doc = text_quote(["Switchgear lineup|$1,000,000"], "$1,000,000", name="q_none")
    assert "QUOTE_VALIDITY" not in [x["code"] for x in (await extract([none_doc], "V-G")).get("warnings", [])]
