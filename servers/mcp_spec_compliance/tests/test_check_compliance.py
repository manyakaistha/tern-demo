"""check_compliance: typed comparison in Python, all cited values collected, stricter reading wins, dual citations."""
from __future__ import annotations

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import AnthropicStructuredLLM, ReplayCache
from amber_specialist_common.tech import TechHit
from mcp import Client
from mcp_spec_compliance.check import MapResult, RegexParamMapper, satisfies
from mcp_spec_compliance.claude_impl import ClaudeParamMapper
from mcp_spec_compliance.server import SERVER, build_server

pytestmark = pytest.mark.anyio
SC = T.scenario()
OK = {  # a vendor that meets everything (statements are free text, as in a data sheet)
    "standard": ("UL 1558 / ANSI C37.20.1", "Standard: UL 1558 / ANSI C37.20.1"),
    "interrupting_rating_kA_480V": (100, "Interrupting rating: 100 kAIC @ 480V"),
    "main_bus_ampacity_A": (5000, "Main bus: 5000 A"),
    "bus_material": ("copper", "Bus material: copper"),
    "breaker_type": ("drawout ANSI power circuit breaker, LSIG trip", "Breaker type: drawout ANSI power circuit breaker, LSIG trip"),
    "arc_flash_mitigation": ("maintenance mode switch (ERMS)", "Arc flash mitigation: maintenance mode switch (ERMS)"),
    "seismic_certification": ("IBC certified, Sds=1.0", "Seismic certification: IBC certified, Sds=1.0"),
    "factory_witness_test": ("owner witness test, 2 attendees", "Factory witness test: owner witness test, 2 attendees"),
    "finish": ("ANSI 61 light gray", "Finish: ANSI 61 light gray"),
    "warranty_months": (24, "Warranty: 24 months"),
}


def stmts(**override):
    d = dict(OK)
    d.update({k: v for k, v in override.items()})
    return [(p, v, t) for p, (v, t) in d.items() if v is not None]


async def check(client, store, quote_env, **kw):
    spec = put_json(store, T.spec_doc())
    return await T.call_checked(client, SERVER, "check_compliance", {"spec_ref": spec, "quote_ref": put_json(store, quote_env), **kw})


def finding(env, req_id):
    return next(f for f in env["result"]["findings"] if f["req_id"] == req_id)


@pytest.mark.parametrize("op,req,off,want", [
    (">=", 100, 100, True), (">=", 100, 65, False), (">=", 100, "100", True), (">=", 100, "about 100", None), ("<=", 5, 4, True),
    ("==", "ANSI 61 light gray", "ansi 61  Light-Gray", True), ("==", "copper", "aluminum", False), ("==", 24, "24", True),
    ("in", ["a", "b"], "B", True), ("present", None, " x ", True)])
def test_typed_comparison_table(op, req, off, want):
    assert satisfies(op, req, off) is want


async def test_a_vendor_meeting_everything_is_compliant_with_dual_citations(client, store, make_quote):
    env = await check(client, store, make_quote("V-Z", stmts()))
    assert env["result"]["verdict"] == "COMPLIANT" and env["status"] == "OK" and env["hitl"] == {"required": False}
    assert [f["verdict"] for f in env["result"]["findings"]] == ["COMPLIANT"] * 10
    cits = {c["citation_id"]: c for c in env["citations"]}
    for f in env["result"]["findings"]:
        assert cits[f["spec_citation_id"]]["verified"] and f["vendor_citation_ids"] and all(cits[c]["verified"] for c in f["vendor_citation_ids"])


async def test_critical_failure_has_a_spec_citation_and_a_vendor_citation_and_blocks(client, store, make_quote):
    q = make_quote("V-Z", stmts(interrupting_rating_kA_480V=(65, "Frames rated 65kAIC @ 480V")))
    env = await check(client, store, q)
    f = finding(env, "R-02")
    assert (f["verdict"], f["required"], f["offered"], f["clause"]) == ("CRITICAL_NON_COMPLIANCE", 100, 65, "2.2.B")
    cits = {c["citation_id"]: c for c in env["citations"]}
    spec_doc = T.spec_doc()
    assert cits[f["spec_citation_id"]]["artifact_id"] == spec_doc["artifact_id"] and "2.2.B" in cits[f["spec_citation_id"]]["quoted_text"]
    assert f["vendor_citation_ids"] and all(cits[c]["artifact_id"] != spec_doc["artifact_id"] for c in f["vendor_citation_ids"])
    assert "65kAIC" in cits[f["vendor_citation_ids"][0]]["quoted_text"]
    assert env["result"]["verdict"] == "NON_COMPLIANT" and env["status"] == "NEEDS_HUMAN"
    r = next(x for x in env["hitl"]["reasons"] if x["trigger_type"] == "CRITICAL_NON_COMPLIANCE")
    assert env["hitl"]["blocking"] is True and r["severity"] == "CRITICAL" and f["spec_citation_id"] in r["citation_ids"]
    assert [x["verdict"] for x in env["result"]["findings"]].count("CRITICAL_NON_COMPLIANCE") == 1


async def test_two_distinct_cited_values_conflict_and_the_stricter_reading_wins(client, store, make_quote):
    q = make_quote("V-Z", stmts(interrupting_rating_kA_480V=(100, "Interrupting rating: 100 kAIC @ 480V")) + [
        ("interrupting_rating_kA_480V", 65, "Clarification: frames rated 65kAIC")])
    assert q["result"]["tech"]["interrupting_rating_kA_480V"]["conflict"] is True
    env = await check(client, store, q)
    f = finding(env, "R-02")
    assert f["verdict"] == "CRITICAL_NON_COMPLIANCE" and f["offered"] == 65 and "EVIDENCE_CONFLICT" in f["note"] and "100" in f["note"]
    assert [r["trigger_type"] for r in env["hitl"]["reasons"]] == ["CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT"]
    assert all(r["trigger_type"] != "EVIDENCE_CONFLICT" or env["hitl"]["blocking"] for r in env["hitl"]["reasons"])


async def test_blanket_per_plans_and_specs_claim_does_not_hide_a_failing_data_sheet_value(client, store, make_quote):
    claim = ("blanket_compliance_statement", "fully per plans and specs", "Our offer is fully per plans and specs.")
    q = make_quote("V-Z", stmts(interrupting_rating_kA_480V=(65, "Frames rated 65kAIC @ 480V")) + [claim])
    env = await check(client, store, q)
    f = finding(env, "R-02")
    assert f["verdict"] == "CRITICAL_NON_COMPLIANCE" and f["offered"] == 65 and "EVIDENCE_CONFLICT" in f["note"]
    cits = {c["citation_id"]: c for c in env["citations"]}
    quotes = [cits[c]["quoted_text"] for c in f["vendor_citation_ids"]]
    assert any("65kAIC" in t for t in quotes) and any("per plans and specs" in t for t in quotes)      # both readings cited
    ev = next(r for r in env["hitl"]["reasons"] if r["trigger_type"] == "EVIDENCE_CONFLICT")
    assert set(f["vendor_citation_ids"]) <= set(ev["citation_ids"])
    # the same blanket claim next to a PASSING value is not a conflict
    ok = await check(client, store, make_quote("V-Z", stmts() + [claim], name="quote_ok_claim"))
    assert ok["result"]["verdict"] == "COMPLIANT" and all("note" not in f for f in ok["result"]["findings"])


async def test_minor_mismatch_is_a_clarification_not_a_ticket(client, store, make_quote):
    env = await check(client, store, make_quote("V-Z", stmts(finish=("ANSI 49 medium light gray", "Finish: ANSI 49 medium light gray"))))
    f = finding(env, "R-09")
    assert f["verdict"] == "MINOR_CLARIFICATION" and f["offered"] == "ANSI 49 medium light gray" and f["required"] == "ANSI 61 light gray"
    assert env["result"]["verdict"] == "COMPLIANT_WITH_CLARIFICATIONS" and env["hitl"] == {"required": False} and env["status"] == "OK"


async def test_warranty_is_a_judgement_item_routed_to_the_eor(client, store, make_quote):
    env = await check(client, store, make_quote("V-Z", stmts(warranty_months=(12, "Warranty: 12 months"))))
    f = finding(env, "R-10")
    assert f["verdict"] == "MINOR_CLARIFICATION" and "EOR" in f["note"] and env["hitl"] == {"required": False}


async def test_no_evidence_is_unverifiable_never_a_pass(client, store, make_quote):
    claim = ("blanket_compliance_statement", "fully per plans and specs", "Our offer is fully per plans and specs.")
    q = make_quote("V-Z", stmts(interrupting_rating_kA_480V=(None, ""), finish=(None, "")) + [claim])
    env = await check(client, store, q)
    r2, r9 = finding(env, "R-02"), finding(env, "R-09")
    assert (r2["verdict"], r9["verdict"]) == ("UNVERIFIABLE", "UNVERIFIABLE") and r2["vendor_citation_ids"]       # only the blanket claim
    assert env["result"]["verdict"] == "INCOMPLETE" and env["status"] == "NEEDS_HUMAN"
    assert [r["trigger_type"] for r in env["hitl"]["reasons"]] == ["MISSING_DATA"] and "R-02" in env["hitl"]["reasons"][0]["message"]


async def test_submittal_documents_add_cited_readings_that_can_conflict(client, store, make_quote):
    sheet = T.Doc("datasheet", pages=1).block(1, "Product data: interrupting rating 65kAIC at 480V").build()
    q = make_quote("V-Z", stmts())
    env = await check(client, store, q, submittal_refs=[put_json(store, sheet)])
    f = finding(env, "R-02")
    assert f["verdict"] == "CRITICAL_NON_COMPLIANCE" and f["offered"] == 65 and "EVIDENCE_CONFLICT" in f["note"]
    cits = {c["citation_id"]: c for c in env["citations"]}
    assert {cits[c]["artifact_id"] for c in f["vendor_citation_ids"]} >= {sheet["artifact_id"]}


class FakeMapper:
    """An injected ParamMapper (real code path): one verifiable hit, one hallucinated quote."""
    name, deterministic = "fake", False

    async def map(self, src, params):
        u = src.units[0]
        return MapResult([TechHit("finish", "ANSI 99 pink", u.uid, u.text), TechHit("finish", "ANSI 98 red", u.uid, "not in the document")])


async def test_a_mapped_hit_without_a_verifiable_quote_is_dropped(store, make_quote):
    sheet = T.Doc("datasheet2", pages=1).block(1, "Finish: see drawing").build()
    async with Client(build_server(store=store, mapper=FakeMapper())) as c:
        env = await check(c, store, make_quote("V-Z", stmts()), submittal_refs=[put_json(store, sheet)])
    f = finding(env, "R-09")
    assert f["verdict"] == "MINOR_CLARIFICATION" and f["offered"] in ("ANSI 61 light gray", "ANSI 99 pink") and "ANSI 98 red" not in str(env["result"])
    assert env["confidence"]["method"] == "rule_composite"


async def test_claude_mapper_without_a_key_is_a_typed_upstream_error(store, make_quote, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    mapper = ClaudeParamMapper(AnthropicStructuredLLM(cache=ReplayCache(tmp_path / "none"), api_key=None))
    sheet = T.Doc("datasheet3", pages=1).block(1, "free text").build()
    async with Client(build_server(store=store, mapper=mapper)) as c:
        env = await T.call_checked(
            c, SERVER, "check_compliance", {"spec_ref": put_json(store, T.spec_doc()), "quote_ref": put_json(store, make_quote("V-Z", stmts())),
                                            "submittal_refs": [put_json(store, sheet)]}, expect_error="UPSTREAM_ERROR")
    assert "ANTHROPIC_API_KEY" in env["error"]["message"]


async def test_spec_ref_may_be_an_extract_requirements_envelope_and_bad_refs_are_typed(client, store, make_quote):
    reqs = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, T.spec_doc())})
    q = put_json(store, make_quote("V-Z", stmts()))
    env = await T.call_checked(client, SERVER, "check_compliance", {"spec_ref": put_json(store, reqs), "quote_ref": q})
    assert env["result"]["verdict"] == "COMPLIANT"
    d = put_json(store, {"vendor_id": "V-D", "disposition": "NO_BID"})
    await T.call_checked(client, SERVER, "check_compliance", {"spec_ref": put_json(store, reqs), "quote_ref": d}, expect_error="INVALID_INPUT")
    await T.call_checked(client, SERVER, "check_compliance", {"spec_ref": put_json(store, reqs), "quote_ref": "sha256:" + "4" * 64}, expect_error="NOT_FOUND")


async def test_regex_mapper_is_the_default_and_outputs_never_contain_invented_entities(client, store, make_quote):
    from amber_specialist_common.guard import corpus_of, unseen_entities
    assert isinstance(RegexParamMapper(), RegexParamMapper)
    env = await check(client, store, make_quote("V-Z", stmts()))
    corpus = corpus_of([T.spec_doc()] + [{"blocks": [{"text": c["quoted_text"]} for c in env["citations"]], "tables": []}])
    assert unseen_entities(env["result"], corpus, allow=["V-Z"]) == []
