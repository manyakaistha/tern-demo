"""LIVE (Claude Sonnet 5.5) requirement extraction and vendor-text mapping. NOT run by ``make verify`` (marker ``live``).
Without ANTHROPIC_API_KEY these skip: the live path is INCONCLUSIVE (never run)."""
from __future__ import annotations

import os

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import AnthropicStructuredLLM
from mcp import Client
from mcp_spec_compliance.claude_impl import ClaudeRequirementsExtractor
from mcp_spec_compliance.server import SERVER, build_server

SC = T.scenario()
pytestmark = [pytest.mark.live, pytest.mark.anyio,
              pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="no ANTHROPIC_API_KEY: live path INCONCLUSIVE")]


async def test_claude_requirements_equal_the_scenario_requirements(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    async with Client(build_server(store=store, requirements_extractor=ClaudeRequirementsExtractor(AnthropicStructuredLLM()))) as c:
        env = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": put_json(store, T.spec_doc())})
    got = {r["req_id"]: (r["param"], r["op"], r["value"], r["critical"]) for r in env["result"]["requirements"]}
    want = {r["req_id"]: (r["param"], r.get("op", "=="), r["required"], r["critical"]) for r in SC["spec_requirements"]}
    assert got == want
