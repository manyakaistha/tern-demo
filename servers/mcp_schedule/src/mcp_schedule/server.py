"""``mcp-schedule`` MCP server: get_task / need_date / get_schedule / propose_update (CPM lives in mcp-schedule-risk)."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.tools import ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_schedule.store import ScheduleStore

SERVER = "mcp-schedule"
VERSION = "0.1.0"
INSTRUCTIONS = ("P6-shaped project schedule. need_date resolves a package (any source-system alias) to its finish-constrained "
                "task with a cited SCHEDULE_TASK anchor; get_schedule returns an immutable schedule_ref for "
                "mcp-schedule-risk; propose_update only ever creates DRAFT proposals (idempotent per task + forecast).")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
IDEMPOTENT = ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False, openWorldHint=False)


def build_server(store: ScheduleStore) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)

    async def get_task(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.get_task(a["task_code"]))

    async def need_date(a: dict[str, Any]) -> ToolOutcome:
        result, citation = await store.need_date(a["package_id"])
        return ToolOutcome(result=result, citations=[citation])

    async def get_schedule(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.get_schedule())

    async def propose_update(a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(result=await store.propose_update(**a))

    async def lookup_proposal(a: dict[str, Any]) -> ToolOutcome:
        result = await store.lookup_by_key(a["idempotency_key"])
        if result is None:
            return ToolOutcome(result={"found": False})
        return ToolOutcome(result={"found": True, "external_ref": result["proposal_id"]})

    for name, fn, ann, desc in [
        ("get_task", get_task, RO, "A schedule task with its CPM-computed total float."),
        ("need_date", need_date, RO, "Need-by date of a package from its finish-constrained schedule task (cited)."),
        ("get_schedule", get_schedule, RO, "Immutable snapshot ref of the whole schedule, for CPM."),
        ("lookup_proposal", lookup_proposal, RO, "Look up a schedule proposal by ledger key."),
        ("propose_update", propose_update, IDEMPOTENT, "Record a DRAFT forecast proposal for a task. Never edits the schedule."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=ann)
    return s
