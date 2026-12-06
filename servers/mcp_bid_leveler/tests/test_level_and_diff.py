"""level_bids / diff_revisions: pure integer-USD maths from cited inputs; no guessing."""
from __future__ import annotations

import copy

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp_bid_leveler.server import SERVER

pytestmark = pytest.mark.anyio
SC = T.scenario()
ITEMS = SC["scope_items"]
ALLOW = {k: v for k, v in SC["leveling_allowances"].items() if not k.startswith("_")}


@pytest.fixture
async def quotes(extract):
    return {"V-A": await extract([T.va_quote()], "V-A"), "V-B": await extract([T.vb_email(), T.vb_pricing()], "V-B"),
            "V-B/B": await extract([T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text")], "V-B"),
            "V-C": await extract([T.vc_scan()], "V-C"), "V-X": await extract([T.vx_quote()], "V-X")}


def level_args(store, quote_envs, allow_doc=None, **kw):
    return {"quote_refs": [put_json(store, e) if isinstance(e, dict) else e for e in quote_envs],
            "allowances_ref": put_json(store, allow_doc or T.budget_workbook()), "scope_items": ITEMS, **kw}


async def level(client, store, quote_envs, **kw):
    expect = kw.pop("expect_error", None)
    return await T.call_checked(client, SERVER, "level_bids", level_args(store, quote_envs, **kw), expect_error=expect)


async def test_leveled_total_is_line_sum_plus_cited_allowance_adders_only(client, store, quotes):
    env = await level(client, store, [quotes["V-A"], quotes["V-B"], quotes["V-C"]])
    cits = {c["citation_id"]: c for c in env["citations"]}
    for row in env["result"]["bid_tab"]:
        q = quotes[row["vendor_id"]]["result"]
        assert row["line_item_sum"] == sum(li["amount"] for li in q["line_items"])
        assert row["leveled_total"] == row["line_item_sum"] + sum(a["amount"] for a in row["adders"])
        for a in row["adders"]:
            assert a["amount"] == ALLOW[a["scope_item"]] and a["reason"] == "EXCLUDED"
            allowance_cite = [cits[c] for c in a["citation_ids"] if cits[c].get("sheet_cell", "").startswith("Leveling Allowances!C")]
            exclusion_cite = [cits[c] for c in a["citation_ids"] if cits[c] not in allowance_cite]
            assert len(allowance_cite) == 1 and allowance_cite[0]["quoted_text"] == str(a["amount"])    # the allowance row ...
            assert exclusion_cite and all(c["verified"] for c in exclusion_cite)                         # ... AND the exclusion text
    assert env["result"]["ranking"] == sorted(env["result"]["ranking"], key=lambda v: next(
        r["leveled_total"] for r in env["result"]["bid_tab"] if r["vendor_id"] == v))
    assert env["telemetry"]["llm_calls"] == 0


async def test_arithmetic_discrepancy_uses_the_line_sum_and_opens_a_non_blocking_ticket(client, store, quotes):
    env = await level(client, store, [quotes["V-A"], quotes["V-C"]])
    row = next(r for r in env["result"]["bid_tab"] if r["vendor_id"] == "V-A")
    assert (row["arithmetic_ok"], row["arithmetic_delta"], row["printed_total"], row["line_item_sum"]) == (False, 54000, 1128400, 1182400)
    assert row["leveled_total"] == 1182400 + sum(a["amount"] for a in row["adders"])
    h = env["hitl"]
    assert h["required"] and h["blocking"] is False and env["status"] == "OK"
    assert h["reasons"][0]["trigger_type"] == "VENDOR_ARITHMETIC_DISCREPANCY" and "54,000" in h["reasons"][0]["message"]
    ok = next(r for r in env["result"]["bid_tab"] if r["vendor_id"] == "V-C")
    assert ok["arithmetic_ok"] is True and ok["arithmetic_delta"] == 0 and ok["adders"] == []


async def test_dispositions_are_excluded_and_never_ranked_even_when_cheapest(client, store, quotes):
    vx = put_json(store, {"vendor_id": "V-X", "disposition": "NOT_PREQUALIFIED", "quote": quotes["V-X"]})
    vd = put_json(store, {"vendor_id": "V-D", "disposition": "NO_BID"})
    env = await level(client, store, [quotes["V-A"], quotes["V-C"], vx, vd])
    r = env["result"]
    assert quotes["V-X"]["result"]["printed_total"]["amount"] == 1150000 < min(x["leveled_total"] for x in r["bid_tab"])
    assert r["excluded"] == [{"vendor_id": "V-D", "reason": "NO_BID"}, {"vendor_id": "V-X", "reason": "NOT_PREQUALIFIED"}]
    assert "V-X" not in r["ranking"] and all(x["vendor_id"] != "V-X" for x in r["bid_tab"])
    bad = put_json(store, {"vendor_id": "V-X", "disposition": "WHATEVER"})
    await level(client, store, [bad], expect_error="INVALID_INPUT")


async def test_missing_allowance_is_missing_data_not_a_guess(client, store, quotes):
    wb = T.budget_workbook()
    for k in ("A3", "B3", "C3"):                      # drop the freight allowance row
        del wb["sheets"][1]["cells"][k]
    env = await level(client, store, [quotes["V-A"], quotes["V-C"]], allow_doc=wb)
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"] is True
    assert [r["trigger_type"] for r in env["hitl"]["reasons"]] == ["MISSING_DATA"]
    assert "freight_to_jobsite" in env["hitl"]["reasons"][0]["message"]
    assert env["result"]["excluded"] == [{"vendor_id": "V-A", "reason": "INCOMPLETE"}]
    assert env["result"]["ranking"] == ["V-C"] and [r["vendor_id"] for r in env["result"]["bid_tab"]] == ["V-C"]
    assert any(w["code"] == "ALLOWANCE_ROWS_UNRESOLVED" for w in env["warnings"])


async def test_ambiguous_scope_gets_no_adder_and_no_silent_zero(client, store, quotes):
    amb = copy.deepcopy(quotes["V-A"])
    amb["result"]["scope"]["freight_to_jobsite"]["status"] = "AMBIGUOUS"
    env = await level(client, store, [amb, quotes["V-C"]])
    assert env["result"]["excluded"] == [{"vendor_id": "V-A", "reason": "INCOMPLETE"}] and env["status"] == "NEEDS_HUMAN"
    assert env["hitl"]["reasons"][0]["trigger_type"] == "LOW_CONFIDENCE" and "AMBIGUOUS" in env["hitl"]["reasons"][0]["message"]
    assert env["result"]["ranking"] == ["V-C"]


async def test_scope_item_absent_from_the_quote_is_treated_as_missing_and_gets_the_adder(client, store, quotes):
    q = copy.deepcopy(quotes["V-C"])
    del q["result"]["scope"]["rigging_offload_set"]
    env = await level(client, store, [q])
    row = env["result"]["bid_tab"][0]
    assert [(a["scope_item"], a["reason"], a["amount"]) for a in row["adders"]] == [("rigging_offload_set", "MISSING", ALLOW["rigging_offload_set"])]
    assert row["leveled_total"] == 1329000 + ALLOW["rigging_offload_set"]


async def test_same_vendor_two_revisions_levels_only_the_latest(client, store, quotes):
    env = await level(client, store, [quotes["V-B/B"], quotes["V-B"], quotes["V-C"]])
    assert [r["rev"] for r in env["result"]["bid_tab"] if r["vendor_id"] == "V-B"] == ["B"]
    assert sum(1 for w in env["warnings"] if w["code"] == "SUPERSEDED_REVISION") == 1


async def test_allowance_sheet_with_descriptions_only_and_over_cap_warning(client, store, quotes):
    env = await level(client, store, [quotes["V-A"], quotes["V-C"]], allow_doc=T.budget_workbook(labels="words"), budget_cap_usd=1300000)
    assert {r["vendor_id"]: r["leveled_total"] for r in env["result"]["bid_tab"]}["V-A"] == 1182400 + sum(ALLOW[k] for k in ALLOW if k != "startup_field_service")
    assert sorted(w["message"].split()[0] for w in env["warnings"] if w["code"] == "OVER_BUDGET_CAP") == ["V-A", "V-C"]


async def test_bare_quote_extraction_without_citation_objects_still_levels_with_a_warning(client, store, quotes):
    env = await level(client, store, [quotes["V-A"]["result"]])
    assert env["result"]["bid_tab"][0]["leveled_total"] > 0 and any(w["code"] == "UNRESOLVED_CITATIONS" for w in env["warnings"])
    assert env["confidence"]["components"]["citation_coverage"] < 1.0


async def test_ties_rank_by_vendor_id_and_money_stays_integer(client, store, quotes):
    twin = copy.deepcopy(quotes["V-C"])
    twin["result"]["vendor_id"] = "V-Z"
    env = await level(client, store, [twin, quotes["V-C"]])
    assert env["result"]["ranking"] == ["V-C", "V-Z"]
    assert all(isinstance(r[k], int) for r in env["result"]["bid_tab"] for k in ("line_item_sum", "printed_total", "leveled_total"))


async def test_diff_revisions_lists_cited_changes_and_the_integer_delta(client, store, quotes):
    env = await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": put_json(store, quotes["V-B"]),
                                                                  "new_quote_ref": put_json(store, quotes["V-B/B"])})
    r = env["result"]
    assert (r["vendor_id"], r["from_rev"], r["to_rev"], r["line_item_sum_delta_usd"]) == ("V-B", "A", "B", 52600)
    by = {c["path"]: c for c in r["changes"]}
    assert (by["tech.interrupting_rating_kA_480V"]["old"], by["tech.interrupting_rating_kA_480V"]["new"]) == (65, 100)
    assert (by["line_items[1].amount"]["old"], by["line_items[1].amount"]["new"]) == (1112950, 1165550)
    assert by["printed_total.amount"]["new"] - by["printed_total.amount"]["old"] == 52600
    assert (by["lead_time.lo_weeks"]["old"], by["lead_time.lo_weeks"]["new"]) == (28, 30)
    assert "scope.rigging_offload_set.status" not in by                       # unchanged things are not reported
    cits = {c["citation_id"] for c in env["citations"]}
    assert all(ch["citation_ids"] and set(ch["citation_ids"]) <= cits for ch in r["changes"] if ch["path"] != "rev")


async def test_diff_with_an_added_line_marks_the_absent_side_without_nulls(client, store, quotes):
    new = copy.deepcopy(quotes["V-B"])
    new["result"]["line_items"].append({"line": 6, "desc": "Extra", "amount": 10, "citation_id": new["result"]["line_items"][0]["citation_id"]})
    env = await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": put_json(store, quotes["V-B"]),
                                                                  "new_quote_ref": put_json(store, new)})
    ch = next(c for c in env["result"]["changes"] if c["path"] == "line_items[6]")
    assert ch["old"] == {"absent": True} and ch["new"] == {"desc": "Extra", "amount": 10} and env["result"]["line_item_sum_delta_usd"] == 10


async def test_diff_refuses_different_vendors_and_dispositions(client, store, quotes):
    await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": put_json(store, quotes["V-A"]),
                                                            "new_quote_ref": put_json(store, quotes["V-C"])}, expect_error="INVALID_INPUT")
    d = put_json(store, {"vendor_id": "V-D", "disposition": "NO_BID"})
    await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": d, "new_quote_ref": d}, expect_error="INVALID_INPUT")
    await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": "sha256:" + "1" * 64, "new_quote_ref": d}, expect_error="NOT_FOUND")


async def test_no_invented_vendor_or_model_strings_in_any_output(client, store, quotes):
    from amber_specialist_common.guard import corpus_of, unseen_entities
    docs = [T.va_quote(), T.vb_email(), T.vb_pricing(), T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text"), T.vc_scan(),
            T.vx_quote(), T.budget_workbook()]
    corpus = corpus_of(docs)
    lv = await level(client, store, [quotes["V-A"], quotes["V-B"], quotes["V-C"]])
    df = await T.call_checked(client, SERVER, "diff_revisions", {"old_quote_ref": put_json(store, quotes["V-B"]),
                                                                 "new_quote_ref": put_json(store, quotes["V-B/B"])})
    allow = [SC["project"]["package_id"], "V-A", "V-B", "V-C", "V-X", "V-D"]
    for env in [*quotes.values(), lv, df]:
        assert unseen_entities([env["result"], env.get("hitl", {}), env.get("warnings", [])], corpus, allow=allow) == []
    entities = [a["text"] for a in (e["result"]["package_alias"] for e in quotes.values())]
    assert "480V Main Dist Swgr MSG-2" in entities and "Item #26-04" in entities
    # negative control: the guard really fires on an invented model string in an output
    poisoned = copy.deepcopy(lv["result"])
    poisoned["bid_tab"][0]["note"] = "Eaton Magnum DS 100"
    assert unseen_entities(poisoned, corpus, allow=allow) == ["Eaton Magnum DS 100"]
