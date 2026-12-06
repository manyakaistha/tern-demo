"""Shared helpers: money, citations, tech readings, confidence, pricing, replay cache, output guard."""
from __future__ import annotations

import pytest
from amber_schemas.validate import validate_envelope
from amber_schemas.envelope import build_envelope
from amber_specialist_common import confidence, testing as T
from amber_specialist_common.guard import corpus_of, entities_in, unseen_entities
from amber_specialist_common.llm import (
    AnthropicStructuredLLM, LlmUsage, Pricing, ReplayCache, ReplayCacheMiss, request_key,
)
from amber_specialist_common.money import parse_money
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import BLANKET, merge_hits, norm_value, tech_hits


def test_parse_money_whole_dollars_only():
    assert parse_money("$1,128,400") == 1128400
    assert parse_money("$0 - included") == 0
    assert parse_money(1112950) == 1112950 and parse_money(52600.0) == 52600
    assert parse_money("$12.00") == 12 and parse_money("$12.50") is None     # never round cents
    assert parse_money("Amount") is None and parse_money(None) is None and parse_money(True) is None


def test_citations_are_content_hashes_verified_at_their_anchor():
    src = SourceSet([T.va_quote(), T.vb_pricing()])
    cid = src.cite("d0/b0", "Quotation Rev A")
    assert cid and cid == SourceSet([T.va_quote()]).cite("d0/b0", "Quotation Rev A")        # deterministic content hash
    assert src.cite("d0/b0", "text that is not in that block") is None                     # never an unanchored claim
    assert src.cite("d0/b9999", "x") is None
    row = src.cite("d0/t1.r5", "$74,300")                                                   # table cell, column auto-detected
    cell = src.cite("d1/Pricing!D8", "$0 - included")
    objs = {c["citation_id"]: c for c in src.citation_objects()}
    assert objs[row]["anchor_type"] == "PDF_TABLE_CELL" and objs[row]["col_key"] == "Amount" and objs[row]["page"] == 3
    assert objs[cell]["anchor_type"] == "XLSX_CELL" and objs[cell]["sheet_cell"] == "Pricing!D8"
    assert objs[cid]["anchor_type"] == "PDF_SPAN" and len(objs[cid]["bbox"]) == 4
    env = build_envelope(server="mcp-bid-leveler", tool="diff_revisions", tool_version="t", input_obj={}, result={
        "vendor_id": "x", "from_rev": "A", "to_rev": "B", "changes": [], "line_item_sum_delta_usd": 0},
        citations=src.citation_objects())
    validate_envelope(env)                                                                  # every anchor type meets its required fields


def test_ocr_blocks_verify_fuzzily_but_native_text_does_not():
    ocr = SourceSet([T.vc_scan()])
    uid = next(u.uid for u in ocr.units if "delivered to site" in u.text)
    assert ocr.cite(uid, "Price is delivered to sitc and set in place") is not None         # ocr_fuzzy >= 0.92
    assert {c["verifier"] for c in ocr.citation_objects()} == {"ocr_fuzzy"}
    native = SourceSet([T.va_quote()])
    assert native.cite("d0/b0", "Northline Electrical Supp1y") is None


def test_tech_hits_keep_all_values_and_flag_conflicts():
    doc = T.Doc("two_values").block(1, "Interrupting rating: 100 kAIC @ 480V").block(2, "Frames rated 65kAIC").build()
    src = SourceSet([doc])
    merged = merge_hits(tech_hits(src), src)
    t = merged["interrupting_rating_kA_480V"]
    assert t["conflict"] is True and t["value"] == [100, 65] and len(t["citation_ids"]) == 2
    blanket = SourceSet([T.vb_email()])
    assert merge_hits(tech_hits(blanket), blanket)[BLANKET]["value"] == "fully per plans and specs"
    assert norm_value("ANSI 61  light-gray") == norm_value("ansi 61 light gray")


def test_confidence_is_the_rule_composite_formula():
    c = confidence.composite(extraction=0.98, citation_coverage=1.0, arithmetic=1.0, cross_source_agreement=1.0)
    assert c["score"] == 0.98 and c["band"] == "HIGH" and c["method"] == "rule_composite"
    c = confidence.composite(extraction=0.9, citation_coverage=0.8, arithmetic=1.0, cross_source_agreement=0.5)
    assert c["score"] == pytest.approx(0.8 * 0.75) and c["band"] == "MEDIUM"
    assert confidence.composite(extraction=0.5, citation_coverage=1, arithmetic=1, cross_source_agreement=1)["band"] == "LOW"
    assert confidence.extraction_quality([T.vc_scan(), T.va_quote()]) == 0.93                 # OCR mean conf governs


def test_pricing_cost_comes_from_config_pricing_yaml():
    p = Pricing.default()
    u = LlmUsage(calls=2, input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=1_000_000, models=["claude-sonnet-5-5"])
    assert p.cost_usd(u) == pytest.approx(2.00 + 1.00 + 0.10)
    assert p.cost_usd(LlmUsage()) == 0.0
    t = p.telemetry(u)
    env = build_envelope(server="mcp-bid-leveler", tool="diff_revisions", tool_version="t", input_obj={}, result={
        "vendor_id": "x", "from_rev": "A", "to_rev": "B", "changes": [], "line_item_sum_delta_usd": 0},
        telemetry={"latency_ms": 1, "llm_calls": t["llm_calls"], "input_tokens": t["input_tokens"],
                   "output_tokens": t["output_tokens"], "cost_usd": t["cost_usd"], "pricing_version": t["pricing_version"]})
    assert env["telemetry"]["cost_usd"] == pytest.approx(3.1) and env["telemetry"]["pricing_version"] == p.version
    unpriced = LlmUsage(calls=1, input_tokens=5, models=["claude-unknown"])
    assert p.cost_usd(unpriced) is None  # R-57: no KeyError, no silent 0
    t = p.telemetry(unpriced)
    assert t["cost_unavailable"] is True and "cost_usd" not in t


@pytest.mark.anyio
async def test_replay_miss_without_a_key_is_a_typed_error_never_a_fabrication(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    llm = AnthropicStructuredLLM(cache=ReplayCache(tmp_path / "replay"), api_key=None)
    with pytest.raises(ReplayCacheMiss) as ei:
        await llm.complete(system="s", messages=[{"role": "user", "content": "u"}], schema={"type": "object"})
    assert ei.value.code == "UPSTREAM_ERROR" and ei.value.retryable is False
    assert not (tmp_path / "replay").exists()                                                # nothing was written
    k1 = request_key("m", "s", [{"role": "user", "content": "u"}], {"type": "object"})
    assert k1 == request_key("m", "s", [{"role": "user", "content": "u"}], {"type": "object"})
    assert k1 != request_key("m2", "s", [{"role": "user", "content": "u"}], {"type": "object"})


def test_output_guard_flags_invented_entities_and_passes_document_text():
    corpus = corpus_of([T.va_quote(), T.vb_email()])
    assert unseen_entities({"alias": "480V Main Dist Swgr MSG-2", "x": "Item #26-04"}, corpus) == []
    assert unseen_entities({"tech": {"breaker_type": "Eaton Magnum DS 100"}}, corpus) != []
    assert unseen_entities({"v": "Acme Gear Partners"}, corpus) == ["Acme Gear Partners"]
    assert unseen_entities({"p": "SWG-480V-DC02"}, corpus, allow=["SWG-480V-DC02"]) == []
    assert "Cobalt Switchgear Co" in entities_in("Cobalt Switchgear Co. (SYNTHETIC)")
