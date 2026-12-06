"""extract_quote with the deterministic TableExtractor: amounts exact from every document shape, every field cited."""
from __future__ import annotations

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common.blobio import put_json
from amber_specialist_common import testing as T
from amber_specialist_common.sources import SourceSet
from mcp_bid_leveler.server import SERVER
from mcp_bid_leveler.drafts import ExtractRequest
from mcp_bid_leveler.lead_time import parse_lead_time
from mcp_bid_leveler.table_extractor import TableExtractor

pytestmark = pytest.mark.anyio
SC = T.scenario()
ITEMS = SC["scope_items"]
ITEMS_BY = {v["vendor_id"]: [(li["line"], li["desc"], li["amount"]) for li in v["quote"]["line_items"]]
            for v in SC["vendors"] if "quote" in v and "line_items" in v["quote"]}


async def draft(docs):
    return await TableExtractor().extract(SourceSet(docs), ExtractRequest("V", "P", ITEMS))


@pytest.mark.parametrize("shape", ["table", "text", "both"])
async def test_va_amounts_exact_from_table_text_and_both_without_double_counting(shape):
    d = await draft([T.va_quote(shape=shape)])
    assert [(x.line, x.desc, x.amount) for x in d.lines] == ITEMS_BY["V-A"]
    assert d.printed_total[0] == SC["vendors"][0]["quote"]["printed_total"] == 1128400
    if shape == "table":                                           # the stitched table keeps each row's own page
        assert [x.ref.uid for x in d.lines][:2] == ["d0/t1.r1", "d0/t1.r2"]


@pytest.mark.parametrize("shape", ["text", "table", "both"])
async def test_vc_scan_amounts_exact_in_either_shape(shape):
    d = await draft([T.vc_scan(shape=shape)])
    assert [(x.line, x.desc, x.amount) for x in d.lines] == ITEMS_BY["V-C"]
    assert d.printed_total[0] == 1329000


async def test_vb_xlsx_cells_are_parsed_with_dollar_zero_strings():
    d = await draft([T.vb_email(), T.vb_pricing()])
    assert [(x.line, x.amount) for x in d.lines] == [(n, a) for n, _, a in ITEMS_BY["V-B"]]
    assert d.lines[1].ref.uid == "d1/Pricing!D8" and d.lines[1].ref.quote == "$0 - included"
    assert d.printed_total[0] == 1241750 and d.printed_total[1].uid == "d1/Pricing!D12"


async def test_repeated_header_row_in_a_stitched_table_is_not_a_line_item():
    doc = T.va_quote()
    t = doc["tables"][0]
    t["rows"].insert(4, {"row_index": 99, "page": 3, "bbox": [72, 50, 540, 64],
                         "cells": {"Line": "Line", "Description": "Description", "Amount": "Amount"}})
    assert [x.amount for x in (await draft([doc])).lines] == [a for _, _, a in ITEMS_BY["V-A"]]


async def test_every_extracted_field_has_a_verified_citation_at_its_own_anchor(extract):
    env = await extract([T.va_quote()], "V-A")
    cits = {x["citation_id"]: x for x in env["citations"]}
    q = env["result"]
    ids = [q["package_alias"]["citation_id"], q["printed_total"]["citation_id"], q["lead_time"]["citation_id"]]
    ids += [li["citation_id"] for li in q["line_items"]] + [c for s in q["scope"].values() for c in s["citation_ids"]]
    ids += [c for t in q["tech"].values() for c in t["citation_ids"]]
    assert ids and all(i in cits and cits[i]["verified"] for i in ids)
    pages = [cits[li["citation_id"]]["page"] for li in q["line_items"]]
    assert pages == [2, 2, 2, 2, 3, 3] and all(cits[li["citation_id"]]["anchor_type"] == "PDF_TABLE_CELL" for li in q["line_items"])
    assert q["package_alias"]["text"] == "480V Main Dist Swgr MSG-2" and q["rev"] == "A"
    assert q["lead_time"]["basis"] == "ARO_AFTER_APPROVED_SUBMITTALS" and (q["lead_time"]["lo_weeks"], q["lead_time"]["hi_weeks"]) == (34, 38)
    assert env["status"] == "OK" and env["confidence"]["method"] == "deterministic"
    assert env["telemetry"]["llm_calls"] == 0 and env["telemetry"]["cost_usd"] == 0


async def test_vb_sixty_five_kaic_is_cited_to_the_clarifications_cell_and_the_email_claim_is_kept_apart(extract):
    env = await extract([T.vb_email(), T.vb_pricing()], "V-B")
    q, cits = env["result"], {x["citation_id"]: x for x in env["citations"]}
    tech = q["tech"]["interrupting_rating_kA_480V"]
    assert tech["value"] == 65 and tech["conflict"] is False
    assert [cits[i]["sheet_cell"] for i in tech["citation_ids"]] == ["Clarifications!B4"]
    assert cits[tech["citation_ids"][0]]["quoted_text"] == "65kAIC"
    claim = q["tech"]["blanket_compliance_statement"]
    assert claim["value"] == "fully per plans and specs" and "conflict" not in claim
    assert cits[claim["citation_ids"][0]]["anchor_type"] == "PDF_SPAN"
    assert q["rev"] == "A" and q["package_alias"]["text"] == "Item #26-04"


async def test_rev_can_be_given_by_the_caller(extract):
    env = await extract([T.vb_email(), T.vb_pricing()], "V-B", rev="C")
    assert env["result"]["rev"] == "C"


@pytest.mark.parametrize("line,want", [
    ("Lead time: 34-38 weeks ARO after approved submittals", ("ARO_AFTER_APPROVED_SUBMITTALS", 34, 38)),
    ("Delivery: 28 to 32 wks after approved submittals", ("ARO_AFTER_APPROVED_SUBMITTALS", 28, 32)),
    ("Lead time: 30-34 weeks ARO approved submittals", ("ARO_AFTER_APPROVED_SUBMITTALS", 30, 34)),
    ("Lead time: 12 weeks ARO", ("ARO", 12, 12)),
    ("Lead time: 12-14 weeks", ("UNSTATED", 12, 14)),
])
def test_lead_time_grammar_ranges(line, want):
    p = parse_lead_time(line)
    assert (p["basis"], p["lo_weeks"], p["hi_weeks"]) == want and p["raw"] in line


def test_lead_time_grammar_fixed_ship_date_with_approval_condition():
    p = parse_lead_time("Ship 10/15/2027 provided approved submittals returned by 03/05/2027; day-for-day thereafter")
    assert p["basis"] == "FIXED_SHIP_DATE_CONDITIONAL" and p["ship_date"] == "2027-10-15" and p["approval_deadline"] == "2027-03-05"
    assert parse_lead_time("Ships 2027-10-15")["basis"] == "FIXED_SHIP_DATE"
    assert parse_lead_time("Warranty 24 months") is None


async def test_missing_inputs_are_typed_errors_not_guesses(store: BlobStore, client):
    no_total = T.Doc("no_total").block(1, "1 Switchgear lineup $5,000").build()
    no_lines = T.Doc("no_lines").block(1, "Total $5,000").build()
    e1 = await T.call_checked(client, SERVER, "extract_quote", {
        "parsed_doc_refs": ["sha256:" + "0" * 64], "vendor_id": "V", "package_id": "P", "scope_items": ITEMS}, expect_error="NOT_FOUND")
    e2 = await T.call_checked(client, SERVER, "extract_quote", {
        "parsed_doc_refs": [put_json(store, no_total)], "vendor_id": "V", "package_id": "P", "scope_items": ITEMS}, expect_error="NOT_FOUND")
    e3 = await T.call_checked(client, SERVER, "extract_quote", {
        "parsed_doc_refs": [put_json(store, no_lines)], "vendor_id": "V", "package_id": "P", "scope_items": ITEMS}, expect_error="NOT_FOUND")
    e4 = await T.call_checked(client, SERVER, "extract_quote", {
        "parsed_doc_refs": [put_json(store, {"not": "a parsed document"})], "vendor_id": "V", "package_id": "P",
        "scope_items": ITEMS}, expect_error="INVALID_INPUT")
    e5 = await T.call_checked(client, SERVER, "extract_quote", {"parsed_doc_refs": [], "vendor_id": "V", "package_id": "P",
                                                           "scope_items": ITEMS}, expect_error="INVALID_INPUT")
    assert "printed total" in e2["error"]["message"] and "line items" in e3["error"]["message"]
    assert all(e["result"] == {} for e in (e1, e2, e3, e4, e5))


@pytest.mark.parametrize("line,total", [("Total $1,128,400", 1128400), ("Total (USD) $1,128,400", 1128400), ("Quote Total: 1,128,400", 1128400),
                                        ("GRAND TOTAL USD 12,000", 12000), ("Total price $5", 5)])
async def test_printed_total_forms(line, total):
    d = await draft([T.Doc("t").block(1, "1 Switchgear $1").block(1, line).build()])
    assert d.printed_total[0] == total


async def test_a_subtotal_is_not_the_printed_total():
    doc = T.Doc("t").block(1, "1 Switchgear $10").block(1, "Subtotal $10").block(1, "Sub total $10").build()
    assert (await draft([doc])).printed_total is None


async def test_parsed_email_contract_is_accepted_and_cited_as_email_span(extract):
    """parse_email returns ParsedEmail (body_blocks + Message-ID), not ParsedDocument: both must work as inputs."""
    env_doc = await extract([T.vb_email(), T.vb_pricing()], "V-B")
    env_eml = await extract([T.vb_email_parsed(), T.vb_pricing()], "V-B")
    a, b = env_doc["result"], env_eml["result"]
    assert a["line_items"] == b["line_items"] and b["lead_time"]["raw"] == a["lead_time"]["raw"] and b["package_alias"]["text"] == "Item #26-04"
    claim = b["tech"]["blanket_compliance_statement"]
    cit = next(c for c in env_eml["citations"] if c["citation_id"] == claim["citation_ids"][0])
    mail = T.vb_email_parsed()
    assert cit["anchor_type"] == "EMAIL_SPAN" and cit["email_id"] == mail["message_id"] and cit["quoted_text"] == "fully per plans and specs"
    body = next(x for x in mail["body_blocks"] if cit["char_start"] >= x["char_start"] and cit["char_end"] <= x["char_end"])
    assert body["text"][cit["char_start"] - body["char_start"]:cit["char_end"] - body["char_start"]] == "fully per plans and specs"
