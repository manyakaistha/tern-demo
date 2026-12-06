"""Test helper: authorize effects through the REAL approval path (a ticket carrying ``proposed_diff.effects`` resolved
APPROVED, which mints the dispatch receipts) for tests that drive ``ledger.side_effect`` or hand-built plans directly."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from amber_harness import core
from amber_harness.events import emit
from amber_harness.nodes import email_effect
from amber_harness.receipts import effect_record

__all__ = ["approve_effects", "approve_one", "email_effect", "effect_record", "receipt_rows"]


async def approve_effects(eng: Any, job_id: str, effects: list[dict[str, Any]], *, for_node: str | None = None,
                          key: str = "t", node_id: str = "test_gate", resolved_by: str = "script:test") -> dict[str, Any]:
    """Approve ``effects`` for the effect node ``for_node`` (stamped onto effects that carry no ``node_id``): a receipt
    releases ONE node. ``node_id`` is the (synthetic) approval node."""
    effects = [{**e, "node_id": e.get("node_id", for_node)} for e in effects]
    if any(e["node_id"] is None for e in effects):
        raise ValueError("approve_effects needs for_node=<the effect node id> (receipts are bound to a node)")
    ticket = core.new_ticket(job_id, node_id, 1, trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
                             title=f"Approve {key}", question="Approve these effects?",
                             options=[{"option_id": "approve", "label": "Approve", "effect": "go"}],
                             proposed_diff={"effects": effects}, key=key)
    await eng.store.tx(lambda c: emit(
        c, job_id, "HITL_OPENED", node_id=node_id, payload={"hitl_id": ticket["id"]},
        proj=[{"t": "hitl", "status": "OPEN", **ticket}]))
    return await eng.resolve_hitl(hitl_id=ticket["id"], decision_nonce=ticket["nonce"], decision="approve",
                                  option_id="approve", resolved_by=resolved_by)


async def approve_one(eng: Any, job_id: str, connector: str, action: str, args: dict[str, Any], mode: str = "COMMIT",
                      *, for_node: str, **kw: Any) -> dict[str, Any]:
    kw.setdefault("key", effect_record(connector, action, args, mode)["request_hash"][:16] + for_node)
    return await approve_effects(eng, job_id, [effect_record(connector, action, args, mode)], for_node=for_node, **kw)


def receipt_rows(db: Path) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT status, consumed_idem_key IS NOT NULL, approver FROM dispatch_receipts"
                         " ORDER BY receipt_id").fetchall()
    finally:
        c.close()
