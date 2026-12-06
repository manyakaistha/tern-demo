"""``mcp-email`` MCP server: ``send_email`` / ``lookup_send`` / ``list_inbound`` over the guarded sandbox mail system."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.tools import ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_email.store import EmailStore

SERVER = "mcp-email"
VERSION = "0.1.0"
INSTRUCTIONS = ("Sandbox vendor mailbox. send_email is idempotent on idempotency_key (a replay returns the same "
                "Message-ID with status ALREADY_SENT); every recipient must resolve to an ERP vendors row. "
                "lookup_send answers whether a key already sent (use it before re-sending after a crash). "
                "list_inbound pages vendor replies with an opaque cursor.")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
SEND = ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False, openWorldHint=True)


def build_server(store: EmailStore) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)

    async def send_email(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.send_email(a))

    async def lookup_send(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.lookup_send(a["idempotency_key"]))

    async def list_inbound(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.list_inbound(a.get("since_cursor"), a.get("thread_id"), a.get("limit")))

    for name, fn, ann, desc in [
        ("send_email", send_email, SEND, "Send (COMMIT) or draft (DRAFT) an email to ERP vendors. Idempotent on idempotency_key."),
        ("lookup_send", lookup_send, RO, "Did a send with this idempotency_key already happen? Returns its Message-ID."),
        ("list_inbound", list_inbound, RO, "Delivered inbound mail in delivery order, resumable with next_cursor."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=ann)
    return s
