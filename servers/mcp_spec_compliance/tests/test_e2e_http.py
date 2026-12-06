"""e2e: a REAL mcp.Client over Streamable HTTP against a subprocess of mcp-spec-compliance (ephemeral port, tmp blobs,
deterministic extractors, no API key in the environment)."""
from __future__ import annotations

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.validate import registry
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp import Client
from mcp_spec_compliance.server import SERVER

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


async def test_spec_compliance_over_streamable_http(tmp_path, make_quote):
    srv = T.ServerProc("mcp_spec_compliance", tmp_path).start()
    try:
        store = BlobStore(srv.blob_dir)
        async with Client(srv.url) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert set(tools) == set(registry()[SERVER]) == {"extract_requirements", "check_compliance"}
            for name, t in tools.items():
                assert t.input_schema == contract_input_schema(SERVER, name), name
                assert t.output_schema == contract_output_schema(SERVER, name), name
            spec = put_json(store, T.spec_doc())
            reqs = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": spec})
            assert len(reqs["result"]["requirements"]) == 10 and reqs["telemetry"]["llm_calls"] == 0
            cached = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": spec})
            assert cached["warnings"][0]["code"] == "CACHE_HIT" and (srv.blob_dir / "_cache" / "requirements").is_dir()
            quote = make_quote("V-B", [("interrupting_rating_kA_480V", 65, "Clarifications: frames rated 65kAIC @ 480V"),
                                       ("blanket_compliance_statement", "fully per plans and specs", "Fully per plans and specs.")])
            env = await T.call_checked(c, SERVER, "check_compliance", {"spec_ref": spec, "quote_ref": put_json(store, quote)})
            assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"] is True
            assert {r["trigger_type"] for r in env["hitl"]["reasons"]} >= {"CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT"}
            await T.call_checked(c, SERVER, "check_compliance", {"spec_ref": spec, "quote_ref": "sha256:" + "5" * 64}, expect_error="NOT_FOUND")
            await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": "not-a-ref"}, expect_error="INVALID_INPUT")
    finally:
        srv.stop()
