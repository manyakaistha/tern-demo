"""``mcp-vendor-intel`` MCP server: vendor_history / registry_check / financial_flags (read-only, sourced records only)."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.tools import ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_vendor_intel.store import VendorIntel

SERVER = "mcp-vendor-intel"
VERSION = "0.1.0"
INSTRUCTIONS = ("Read-only vendor intelligence derived from ERP job history plus a SYNTHETIC SAM-like registry fixture. "
                "Returns only records that exist in those sources, each cited; an unknown vendor id is NOT_FOUND and an "
                "unknown legal name is found=false. It never generates or guesses a vendor.")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)


def build_server(intel: VendorIntel) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)

    async def vendor_history(a: dict[str, Any]) -> ToolOutcome:
        result, cits = intel.vendor_history(a["vendor_id"])
        return ToolOutcome(result=result, citations=cits)

    async def registry_check(a: dict[str, Any]) -> ToolOutcome:
        result, cits = intel.registry_check(a["legal_name"])
        return ToolOutcome(result=result, citations=cits)

    async def financial_flags(a: dict[str, Any]) -> ToolOutcome:
        result, cits = intel.financial_flags(a["vendor_id"])
        return ToolOutcome(result=result, citations=cits)

    for name, fn, desc in [
        ("vendor_history", vendor_history, "Past-job record of an ERP vendor (jobs, on-time ratio, mean slip), cited."),
        ("registry_check", registry_check, "Exact-name lookup in the registry fixture; found=false for unknown names."),
        ("financial_flags", financial_flags, "Rule-based risk flags derived from ERP history and the registry, each cited."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=RO)
    return s
