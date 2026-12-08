"""Recorded live Rev B answers through extract_quote -> check_compliance (real MCP tools)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import LlmResult, LlmUsage
from mcp import Client
from mcp_bid_leveler.claude_extractor import ClaudeExtractor
from mcp_bid_leveler.server import build_server as leveler
from mcp_spec_compliance.server import build_server as compliance

FIXTURES = Path(__file__).parent / "fixtures/live_demo_revision"
MODELS = ("gpt-6.1-sol", "gpt-6.1-terra", "claude-sonnet-5-5")
pytestmark = pytest.mark.anyio


class RecordedAnswer:
    def __init__(self, model):
        self.entry = json.loads((FIXTURES / f"{model}.json").read_text())

    async def complete(self, **kwargs):
        return LlmResult(self.entry["response"], LlmUsage(replay=True))


async def extract(store, docs, model):
    async with Client(leveler(store=store, extractor=ClaudeExtractor(RecordedAnswer(model)))) as client:
        return await T.call_checked(client, "mcp-bid-leveler", "extract_quote", {
            "vendor_id": "V-B", "package_id": T.scenario()["project"]["package_id"], "rev": "B",
            "scope_items": T.scenario()["scope_items"], "parsed_doc_refs": [put_json(store, d) for d in docs]})


@pytest.mark.parametrize("model", MODELS)
async def test_live_rev_b_replaces_old_rating_and_preserves_unchanged_terms(tmp_path, model):
    store = BlobStore(tmp_path / "blobs")
    docs = json.loads((FIXTURES / "documents.json").read_text())
    quote = await extract(store, docs, model)
    q = quote["result"]
    assert q["rev"] == "B" and q["printed_total"]["amount"] == 1294350
    assert len(q["line_items"]) == 5 and sum(x["amount"] for x in q["line_items"]) == 1294350
    assert q["tech"]["interrupting_rating_kA_480V"]["value"] == 100
    assert not any(v.get("conflict") for v in q["tech"].values())
    assert q["tech"]["main_bus_ampacity_A"]["value"] == 5000
    assert q["tech"]["standard"]["value"] == "UL 1558 / ANSI C37.20.1"
    assert not any(w["code"] == "EXTRACTOR_DISAGREEMENT" for w in quote.get("warnings") or [])
    cits = {c["citation_id"]: c for c in quote["citations"]}
    assert all(cits[c]["artifact_id"] != docs[2]["artifact_id"]
               for c in q["tech"]["interrupting_rating_kA_480V"]["citation_ids"])
    assert all(c["verified"] for c in cits.values())
    async with Client(compliance(store=store)) as client:
        result = await T.call_checked(client, "mcp-spec-compliance", "check_compliance", {
            "quote_ref": put_json(store, quote), "spec_ref": put_json(store, T.spec_doc())})
    # Sol also maps a priced witness-test row to a less specific term. Keep that
    # clarification visible rather than treating it as the superseded rating.
    if model == "gpt-6.1-sol":
        assert result["result"]["verdict"] == "COMPLIANT_WITH_CLARIFICATIONS"
        assert [(f["req_id"], f["verdict"]) for f in result["result"]["findings"]
                if f["verdict"] != "COMPLIANT"] == [("R-08", "MINOR_CLARIFICATION")]
    else:
        assert result["result"]["verdict"] == "COMPLIANT"
        assert all(f["verdict"] == "COMPLIANT" for f in result["result"]["findings"])


async def test_current_revision_conflict_is_still_blocking(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    docs = json.loads((FIXTURES / "documents.json").read_text())
    docs.append(T.Doc("conflicting-current-datasheet").block(1, "Interrupting rating: 65 kAIC").build())
    quote = await extract(store, docs, "gpt-6.1-terra")
    rating = quote["result"]["tech"]["interrupting_rating_kA_480V"]
    assert rating["conflict"] and set(rating["value"]) == {65, 100}
    async with Client(compliance(store=store)) as client:
        result = await T.call_checked(client, "mcp-spec-compliance", "check_compliance", {
            "quote_ref": put_json(store, quote), "spec_ref": put_json(store, T.spec_doc())})
    assert result["result"]["verdict"] == "NON_COMPLIANT" and result["hitl"]["blocking"]


async def test_carry_forward_cannot_invent_missing_prior_terms(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    docs = json.loads((FIXTURES / "documents.json").read_text())[:2]
    quote = await extract(store, docs, "gpt-6.1-terra")
    assert quote["result"]["tech"]["interrupting_rating_kA_480V"]["value"] == 100
    assert "main_bus_ampacity_A" not in quote["result"]["tech"]
    async with Client(compliance(store=store)) as client:
        result = await T.call_checked(client, "mcp-spec-compliance", "check_compliance", {
            "quote_ref": put_json(store, quote), "spec_ref": put_json(store, T.spec_doc())})
    assert result["result"]["verdict"] == "INCOMPLETE" and result["hitl"]["blocking"]


async def test_prior_terms_are_not_silently_superseded_without_carry_forward(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    docs = json.loads((FIXTURES / "documents.json").read_text())
    for block in docs[1]["blocks"]:
        block["text"] = block["text"].replace("All other terms of Rev A remain unchanged.", "")
    quote = await extract(store, docs, "gpt-6.1-terra")
    rating = quote["result"]["tech"]["interrupting_rating_kA_480V"]
    assert rating["conflict"] and set(rating["value"]) == {65, 100}
