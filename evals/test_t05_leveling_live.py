"""LIVE (Claude Sonnet 5.5) quote extraction, graded against the oracle. NOT run by ``make verify`` (marker ``live``).

Run with a real key to record the replay cache:  ANTHROPIC_API_KEY=... AMBER_LLM_RECORD=1 AMBER_LLM_REPLAY_DIR=var/llm_replay
    pytest -m live evals/test_t05_leveling_live.py
Without a key the tests skip: the live path is INCONCLUSIVE (never run), not passing.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import AnthropicStructuredLLM, Pricing
from mcp import Client
from mcp_bid_leveler.claude_extractor import ClaudeExtractor
from mcp_bid_leveler.server import SERVER, build_server

GT = json.loads((Path(__file__).resolve().parents[1] / "fixtures/ground_truth.json").read_text())
SC = T.scenario()
pytestmark = [pytest.mark.live, pytest.mark.anyio,
              pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="no ANTHROPIC_API_KEY: live path INCONCLUSIVE")]


@pytest.mark.parametrize("vid,docs", [("V-A", [T.va_quote()]), ("V-B", [T.vb_email(), T.vb_pricing()]), ("V-C", [T.vc_scan()])])
async def test_claude_extraction_matches_the_oracle_and_costs_are_recorded(tmp_path, vid, docs):
    store = BlobStore(tmp_path / "blobs")
    async with Client(build_server(store=store, extractor=ClaudeExtractor(AnthropicStructuredLLM()))) as c:
        env = await T.call_checked(c, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, d) for d in docs], "vendor_id": vid, "package_id": SC["project"]["package_id"],
            "scope_items": SC["scope_items"]})
    want = GT["phase1_rev_a"]["leveling"][vid]
    q = env["result"]
    assert sum(li["amount"] for li in q["line_items"]) == want["line_item_sum"]
    assert q["printed_total"]["amount"] == want["printed_total"]
    got = {i: s["status"] for i, s in q["scope"].items()}
    assert got == want["scope_status"]                      # an AMBIGUOUS here is a real finding about the model, not a test bug
    usage = next(w for w in env["warnings"] if w["code"] == "LLM_USAGE")
    assert "cost_usd" in usage["message"] and Pricing.default().version in usage["message"]
