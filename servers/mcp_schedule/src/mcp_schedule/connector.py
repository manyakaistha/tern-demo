"""``LedgeredConnector`` adapter for ``schedule.apply_forecast`` (DRAFT proposals only): ``external_ref`` = proposal_id."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.protocols import Mode

from mcp_schedule.store import ScheduleStore

ACTIONS = {"propose_update", "apply_forecast"}


class ScheduleConnector:
    name = "schedule"

    def __init__(self, store: ScheduleStore) -> None:
        self.store = store

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: Mode) -> dict[str, Any]:
        if action not in ACTIONS:
            raise ValueError(f"ScheduleConnector cannot perform {action!r}")
        out = await self.store.propose_update(idempotency_key=idempotency_key, **args)  # always DRAFT, whatever ``mode``
        return {**out, "external_ref": out["proposal_id"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        if action not in ACTIONS:
            raise ValueError(f"ScheduleConnector cannot look up {action!r}")
        out = await self.store.lookup_by_key(idempotency_key)
        return None if out is None else {**out, "external_ref": out["proposal_id"]}

    def close(self) -> None:
        self.store.close()
