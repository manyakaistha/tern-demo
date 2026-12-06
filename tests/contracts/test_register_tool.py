"""The shared registration surface enforces E-46 (async only) and advertises the exact contracts."""
from __future__ import annotations

import pytest
from amber_connectors_sdk.tools import ToolOutcome, contract_output_schema, register_tool
from amber_schemas.validate import registry, validate_boundary
from mcp import Client
from mcp.server import MCPServer


def test_sync_handler_is_refused():
    s = MCPServer(name="x")

    def sync_tool(args):  # noqa: ANN001
        return ToolOutcome(result={})
    with pytest.raises(TypeError, match="async"):
        register_tool(s, server_name="amber-computer", tool="list_capabilities", fn=sync_tool, description="d")


def test_unknown_tool_is_refused():
    s = MCPServer(name="x")

    async def fn(args):  # noqa: ANN001
        return ToolOutcome(result={})
    with pytest.raises(Exception, match="x-tool-registry"):
        register_tool(s, server_name="amber-computer", tool="create_job", fn=fn, description="d")


def test_output_schema_for_every_registry_tool_builds():
    for server, tools in registry().items():
        for tool in tools:
            sch = contract_output_schema(server, tool)
            assert sch["properties"]["result"]["$ref"].startswith("#/$defs/")


@pytest.mark.anyio
async def test_handler_result_that_breaks_out_contract_becomes_typed_error():
    s = MCPServer(name="amber-computer")

    async def broken(args):  # noqa: ANN001
        return ToolOutcome(result={"job_templates": "not-a-list", "servers": []})
    register_tool(s, server_name="amber-computer", tool="list_capabilities", fn=broken, description="d")
    async with Client(s) as c:
        r = await c.call_tool("list_capabilities", {})
    assert r.is_error and r.structured_content["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    validate_boundary("amber-computer", "list_capabilities", r.structured_content)


@pytest.mark.anyio
async def test_all_61_registry_tools_register_and_advertise_typed_contracts():
    """Prove every registry tool registers with a typed contract."""
    from amber_connectors_sdk.tools import contract_input_schema, typed_envelope_model
    from amber_schemas.models import envelope as E
    total = 0
    for server_name, tools in registry().items():
        s = MCPServer(name=server_name)
        for tool in tools:
            async def fn(args):  # noqa: ANN001
                return ToolOutcome(result={})
            register_tool(s, server_name=server_name, tool=tool, fn=fn, description=tool)
            assert typed_envelope_model(server_name, tool) is not E.AmberEnvelope, f"{server_name}/{tool} untyped"
        async with Client(s) as c:
            listed = {t.name: t for t in (await c.list_tools()).tools}
        assert set(listed) == set(tools)
        for tool, t in listed.items():
            assert t.input_schema == contract_input_schema(server_name, tool)
            assert t.output_schema == contract_output_schema(server_name, tool)
            total += 1
    assert total == 61  # 48 frozen + mcp-erp list_project_parties (Wave 3, #11) + 6 mcp-gmail tools (E2, #36) + 6 mcp-erp PO lifecycle tools (E6, #40)


def test_shared_blob_layout_is_content_addressed_and_verified(tmp_path):
    from amber_connectors_sdk.blobs import BlobIntegrityError, BlobStore
    from amber_harness.store import BlobStore as HarnessBlobs
    assert HarnessBlobs is BlobStore  # one layout for amberd, mcp-vault and every specialist
    b = BlobStore(tmp_path)
    aid, p = b.put_bytes(b"SYNTHETIC quote")
    assert p == tmp_path / aid[7:9] / aid[7:] and b.get(aid) == b"SYNTHETIC quote"
    with pytest.raises(BlobIntegrityError):
        b.put(aid, b"different bytes")
    p.write_bytes(b"tampered")
    with pytest.raises(BlobIntegrityError):
        b.get(aid)
