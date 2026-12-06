"""``mcp-vault`` MCP server: vault_put / vault_get / vault_versions / vault_supersede."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.tools import ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_vault.store import VaultStore

SERVER = "mcp-vault"
VERSION = "0.1.0"
INSTRUCTIONS = ("Content-addressed document vault. artifact_id = sha256:<hex> of the bytes, stored in the shared blob "
                "layout ($AMBER_BLOB_DIR/<hex[:2]>/<hex>). vault_put is idempotent per (logical_name, content); "
                "vault_supersede links revisions into a supersedes chain; nothing is ever overwritten or deleted.")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
IDEMPOTENT = ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False, openWorldHint=False)


def build_server(store: VaultStore) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)

    async def vault_put(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.put(a))

    async def vault_get(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.get(a["artifact_id"]))

    async def vault_versions(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.versions(a["logical_name"]))

    async def vault_supersede(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.supersede(a["old_artifact_id"], a["new_artifact_id"], a["reason"]))

    for name, fn, ann, desc in [
        ("vault_put", vault_put, IDEMPOTENT, "Store bytes (local_path or content_b64) and index them under a logical name."),
        ("vault_get", vault_get, RO, "Metadata and uri of an artifact; the blob is integrity-checked."),
        ("vault_versions", vault_versions, RO, "All registered versions of a logical name, oldest first, with supersedes links."),
        ("vault_supersede", vault_supersede, IDEMPOTENT, "Record that new_artifact_id supersedes old_artifact_id."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=ann)
    return s
