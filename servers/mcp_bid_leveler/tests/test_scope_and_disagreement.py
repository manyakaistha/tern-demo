"""Exclusion sweep (E-20) and what happens when an extractor disagrees with the deterministic baseline."""
from __future__ import annotations

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure
from amber_specialist_common import testing as T
from amber_specialist_common.llm import AnthropicStructuredLLM, LlmUsage, ReplayCache
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import TechHit
from mcp_bid_leveler.claude_extractor import ClaudeExtractor, parse_response
from mcp_bid_leveler.drafts import ExtractionDraft, ExtractRequest, LineDraft, Ref, ScopeDraft
from mcp_bid_leveler.scope import EXCLUSION_CUES, sweep_scope
from mcp_bid_leveler.server import SERVER, build_server
from mcp_bid_leveler.table_extractor import TableExtractor
from mcp import Client

pytestmark = pytest.mark.anyio
SC = T.scenario()
ITEMS = SC["scope_items"]


async def det(docs):
    src = SourceSet(docs)
    return src, await TableExtractor().extract(src, ExtractRequest("V", "P", ITEMS))


async def test_sweep_maps_one_footnote_to_two_scope_items_and_cites_the_footnote_text():
    src, d = await det([T.va_quote()])
    excl = {i: s for i, s in d.scope.items() if s.status == "EXCLUDED"}
    assert set(excl) == {"freight_to_jobsite", "rigging_offload_set", "seismic_cert_anchoring", "factory_witness_test"}
    assert any("freight, offloading and rigging by others" in r.quote for r in excl["rigging_offload_set"].refs)
    assert any("freight, offloading and rigging by others" in r.quote for r in excl["freight_to_jobsite"].refs)
    assert d.scope["startup_field_service"].status == "INCLUDED_PRICED" and d.scope["startup_field_service"].amount == 47500


async def test_sweep_does_not_flag_inclusions_and_leaves_equipment_seismic_certification_alone():
    _, v_b = await det([T.vb_email(), T.vb_pricing()])
    assert v_b.scope["freight_to_jobsite"].status == "INCLUDED_ZERO"          # "Freight FOB jobsite" is not "FOB factory"
    assert v_b.scope["rigging_offload_set"].status == "EXCLUDED"              # "by electrical contractor" family
    assert v_b.scope["seismic_cert_anchoring"].status == "INCLUDED_PRICED" and v_b.scope["seismic_cert_anchoring"].amount == 22400
    src, v_a = await det([T.va_quote()])
    seismic_tech = [h for h in v_a.tech if h.param == "seismic_certification"]
    assert [h.value for h in seismic_tech] == ["IBC certified, Sds=1.0"]       # footnote 5 does not touch the equipment rating
    _, v_c = await det([T.vc_scan()])
    assert {s.status for s in v_c.scope.values()} == {"INCLUDED_ZERO"}


async def test_missing_scope_has_no_citation_and_no_invented_status():
    doc = T.Doc("sparse").block(1, "1 Switchgear lineup $5,000").block(1, "Total $5,000").build()
    _, d = await det([doc])
    assert {s.status for s in d.scope.values()} == {"MISSING"} and all(s.refs == [] for s in d.scope.values())


@pytest.mark.parametrize("text", ["Rigging by others", "Freight not included", "Start-up excluded", "Witness test available at additional cost",
                                  "Prices FOB factory", "Anchorage by the owner", "Setting by electrical contractor", "Commissioning is optional"])
def test_exclusion_cue_vocabulary(text):
    assert EXCLUSION_CUES.search(text)


@pytest.mark.parametrize("text", ["Freight FOB jobsite", "Price includes freight", "Startup & commissioning support", "Delivery: 28 weeks"])
def test_inclusion_phrases_are_not_exclusions(text):
    assert not EXCLUSION_CUES.search(text)


async def test_unmapped_exclusion_is_reported_not_swallowed():
    doc = T.Doc("odd").block(1, "1 Switchgear $10").block(1, "Total $10").block(1, "Paint touch-up excluded").build()
    src = SourceSet([doc])
    res = sweep_scope(src, ITEMS, [])
    assert [r.quote for r in res.unmapped] == ["Paint touch-up excluded"]


class FakeExtractor:
    """An injected Extractor (a real code path, no recorded LLM response): returns whatever it is told to."""
    deterministic = False

    def __init__(self, edit, name="fake"):
        self.name, self.edit = name, edit

    async def extract(self, src, req):
        base = await TableExtractor().extract(src, req)
        base.name = self.name
        base.usage = LlmUsage()
        self.edit(base, src)
        return base


async def run(store: BlobStore, docs, extractor):
    from amber_specialist_common.blobio import put_json
    async with Client(build_server(store=store, extractor=extractor)) as c:
        return await T.call_checked(c, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, d) for d in docs], "vendor_id": "V-A", "package_id": SC["project"]["package_id"],
            "scope_items": ITEMS})


async def test_scope_disagreement_between_extractor_and_sweep_is_ambiguous(store):
    def edit(d, src):
        uid = next(u.uid for u in src.units if "Startup" in u.text and u.kind == "row")
        d.scope["freight_to_jobsite"] = ScopeDraft("INCLUDED_ZERO", [Ref(src.units[1].uid, src.units[1].text)])
    env = await run(store, [T.va_quote()], FakeExtractor(edit))
    sc = env["result"]["scope"]
    assert sc["freight_to_jobsite"]["status"] == "AMBIGUOUS" and len(sc["freight_to_jobsite"]["citation_ids"]) >= 2
    assert sc["rigging_offload_set"]["status"] == "EXCLUDED"                  # untouched items keep the sweep result
    assert env["status"] == "PARTIAL" and any(w["code"] == "EXTRACTOR_DISAGREEMENT" for w in env["warnings"])
    assert env["confidence"]["components"]["cross_source_agreement"] < 1.0 and env["confidence"]["method"] == "rule_composite"


async def test_money_disagreement_keeps_the_deterministic_value_and_blocks(store):
    def edit(d, src):
        d.lines[0] = LineDraft(d.lines[0].line, d.lines[0].desc, d.lines[0].amount + 1, d.lines[0].ref)
    env = await run(store, [T.va_quote()], FakeExtractor(edit))
    assert env["result"]["line_items"][0]["amount"] == 286400                  # never the disagreeing number
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"] is True
    assert env["hitl"]["reasons"][0]["trigger_type"] == "LOW_CONFIDENCE" and "line_items" in env["hitl"]["reasons"][0]["message"]


async def test_tech_value_disagreement_becomes_a_cited_conflict(store):
    def edit(d, src):
        u = next(u for u in src.units if u.text.startswith("Interrupting rating"))
        d.tech = [h for h in d.tech if h.param != "interrupting_rating_kA_480V"] + [
            TechHit("interrupting_rating_kA_480V", 65, u.uid, "100 kAIC")]
    env = await run(store, [T.va_quote()], FakeExtractor(edit))
    t = env["result"]["tech"]["interrupting_rating_kA_480V"]
    assert t["conflict"] is True and sorted(t["value"]) == [65, 100]
    assert any(w["code"] == "TECH_CONFLICT" for w in env["warnings"])


async def test_unverifiable_claims_are_dropped_not_trusted(store):
    def edit(d, src):
        d.scope["startup_field_service"] = ScopeDraft("EXCLUDED", [Ref("d0/b0", "this sentence is not in the document")])
        d.tech.append(TechHit("finish", "ANSI 99 pink", "d0/b0", "ANSI 99 pink"))
    env = await run(store, [T.va_quote()], FakeExtractor(edit))
    assert env["result"]["scope"]["startup_field_service"]["status"] == "INCLUDED_PRICED"   # sweep result stands
    assert env["result"]["tech"]["finish"]["value"] == "ANSI 61 light gray"


async def test_output_guard_rejects_an_invented_manufacturer(store):
    def edit(d, src):
        u = next(u for u in src.units if u.text.startswith("Breaker type"))
        d.tech.append(TechHit("breaker_type", "Eaton Magnum DS 100", u.uid, "drawout ANSI power circuit breaker"))
    from amber_specialist_common.blobio import put_json
    async with Client(build_server(store=store, extractor=FakeExtractor(edit))) as c:
        env = await T.call_checked(c, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, T.va_quote())], "vendor_id": "V-A", "package_id": "P", "scope_items": ITEMS},
            expect_error="UPSTREAM_ERROR")
    assert "Eaton Magnum" in env["error"]["message"]


async def test_claude_extractor_without_a_key_or_cache_hit_is_a_typed_error(store, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    ex = ClaudeExtractor(AnthropicStructuredLLM(cache=ReplayCache(tmp_path / "none"), api_key=None))
    from amber_specialist_common.blobio import put_json
    async with Client(build_server(store=store, extractor=ex)) as c:
        env = await T.call_checked(c, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, T.va_quote())], "vendor_id": "V-A", "package_id": "P", "scope_items": ITEMS},
            expect_error="UPSTREAM_ERROR")
    assert "ANTHROPIC_API_KEY" in env["error"]["message"] and env["error"]["retryable"] is False


def test_claude_response_guard_parses_numbers_in_python_and_drops_unanchored_claims():
    """Feeds a hand-made payload to the Python side of the live path (anchor verification + number parsing). This is NOT a
    recorded model response and says nothing about model quality; it proves unanchored claims cannot get through."""
    src = SourceSet([T.va_quote()])
    row = "d0/t1.r1"
    data = {"package_alias": [], "printed_total": [{"unit_id": "d0/b9", "amount_quote": "$1"}], "lead_time": [], "scope": [],
            "line_items": [{"line": 1, "unit_id": row, "desc_quote": "Main section", "amount_quote": "$286,400"},
                           {"line": 2, "unit_id": row, "desc_quote": "Main section", "amount_quote": "$999,999"},   # not in the row
                           {"line": 3, "unit_id": "d0/t9.r1", "desc_quote": "x", "amount_quote": "$1"}],              # no such unit
            "tech": [{"param": "interrupting_rating_kA_480V", "value_text": "one hundred", "unit_id": "d0/b0", "quote": "Quotation"}],
            "blanket_claims": [], "rev": []}
    d = parse_response(data, src, ExtractRequest("V", "P", ITEMS), LlmUsage(calls=1))
    assert [(x.line, x.amount) for x in d.lines] == [(1, 286400)] and d.tech == [] and d.printed_total is None
    assert all(s.status == "MISSING" for s in d.scope.values())


async def test_extraction_is_a_pure_function_of_the_documents(store):
    from amber_specialist_common.blobio import put_json
    async with Client(build_server(store=store)) as c:
        args = {"parsed_doc_refs": [put_json(store, T.va_quote())], "vendor_id": "V-A", "package_id": "P", "scope_items": ITEMS}
        a = await T.call_checked(c, SERVER, "extract_quote", args)
        b = await T.call_checked(c, SERVER, "extract_quote", args)
    assert a["result"] == b["result"] and a["citations"] == b["citations"]
    assert isinstance(ToolFailure("INTERNAL", "x"), Exception)
