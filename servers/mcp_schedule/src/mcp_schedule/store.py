"""mcp-schedule core: P6-shaped ``schedule.db`` reads + DRAFT-only forecast proposals.

``get_schedule`` snapshots the schedule INPUTS (tasks, constraints, relationships) as canonical JSON in the shared
BlobStore and returns its sha256 as ``schedule_ref``; ``mcp-schedule-risk`` reads that blob for CPM, so a forecast is always
tied to one exact, immutable schedule. ``propose_update`` never edits ``sched_tasks`` (DRAFT proposals only).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sqlite_actor import SqliteActor
from amber_connectors_sdk.tools import ToolFailure

from mcp_schedule.ddl import schedule_ddl

SNAPSHOT_SCHEMA = "amber.schedule/1"
FINISH_CONSTRAINTS = ("FINISH_ON_OR_BEFORE", "MANDATORY_FINISH")


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def forecast_hash(task_code: str, proposed_finish: str, basis: str, citation_ids: list[str]) -> str:
    return hashlib.sha256(canonical({"task_code": task_code, "proposed_finish": proposed_finish, "basis": basis,
                                     "citation_ids": sorted(citation_ids)})).hexdigest()


def task_citation(schedule_ref: str, task_code: str, quoted: str) -> dict[str, Any]:
    cid = "cit_" + hashlib.sha256(f"{schedule_ref}|{task_code}|{quoted}".encode()).hexdigest()[:16]
    return {"citation_id": cid, "artifact_id": schedule_ref, "logical_name": f"schedule:{task_code}",
            "anchor_type": "SCHEDULE_TASK", "schedule_task_id": task_code, "quoted_text": quoted, "verified": True,
            "verifier": "db_lookup"}


class ScheduleStore:
    name = "schedule"

    def __init__(self, path: str | Path, *, blob_dir: str | Path | None = None) -> None:
        self.db = SqliteActor(path, init_sql=schedule_ddl(), name="schedule")
        self.blobs = BlobStore(blob_dir)

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _task_out(r: sqlite3.Row) -> dict[str, Any]:
        return {"task_code": r["task_code"], "task_name": r["task_name"], "wbs": r["wbs"],
                "duration_days": r["duration_days"], "constraint_type": r["constraint_type"],
                "constraint_date": r["constraint_date"], "total_float_days": r["total_float_days"],
                "is_long_lead": bool(r["is_long_lead"])}

    async def get_task(self, task_code: str) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            r = c.execute("SELECT * FROM sched_tasks WHERE task_code=?", (task_code,)).fetchone()
            if r is None:
                raise ToolFailure("NOT_FOUND", f"task_code {task_code!r} is not in the schedule")
            return self._task_out(r)
        return await self.db.read(_r)

    async def snapshot(self) -> tuple[dict[str, Any], str]:
        """Canonical snapshot of the schedule inputs + its blob id (stored; deterministic; no wall clock)."""
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            data_date = c.execute("SELECT value FROM sched_meta WHERE key='data_date'").fetchone()
            if data_date is None:
                raise ToolFailure("INTERNAL", "schedule.db is not seeded (no data_date)")
            tasks = [{"task_code": r["task_code"], "task_name": r["task_name"], "wbs": r["wbs"],
                      "duration_days": r["duration_days"], "constraint_type": r["constraint_type"],
                      "constraint_date": r["constraint_date"], "is_long_lead": bool(r["is_long_lead"])}
                     for r in c.execute("SELECT * FROM sched_tasks ORDER BY task_code")]
            rels = [{"pred": r["pred_task_code"], "succ": r["succ_task_code"], "rel_type": r["rel_type"],
                     "lag_days": r["lag_days"]}
                    for r in c.execute("SELECT * FROM sched_relationships ORDER BY pred_task_code, succ_task_code")]
            return {"schema": SNAPSHOT_SCHEMA, "data_date": data_date[0], "tasks": tasks, "relationships": rels}
        snap = await self.db.read(_r)
        aid, _ = self.blobs.put_bytes(canonical(snap))
        return snap, aid

    async def get_schedule(self) -> dict[str, Any]:
        snap, aid = await self.snapshot()
        return {"schedule_ref": aid, "task_count": len(snap["tasks"]), "data_date": snap["data_date"]}

    async def need_date(self, package_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        def _r(c: sqlite3.Connection) -> sqlite3.Row:
            m = c.execute("SELECT task_code FROM package_tasks WHERE package_alias=?", (package_id,)).fetchone()
            if m is None:
                raise ToolFailure("NOT_FOUND", f"package {package_id!r} does not map to a schedule task (no alias in any "
                                               "source system; similar-looking packages are never merged)")
            return c.execute("SELECT * FROM sched_tasks WHERE task_code=?", (m["task_code"],)).fetchone()
        t = await self.db.read(_r)
        if t["constraint_type"] not in FINISH_CONSTRAINTS or not t["constraint_date"]:
            raise ToolFailure("CONFLICT", f"task {t['task_code']} carries no finish constraint, so it defines no need date")
        _, aid = await self.snapshot()
        quoted = f"{t['task_code']} {t['constraint_type']} {t['constraint_date']}"
        cit = task_citation(aid, t["task_code"], quoted)
        return ({"package_id": package_id, "task_code": t["task_code"], "need_date": t["constraint_date"],
                 "constraint_type": t["constraint_type"], "citation_id": cit["citation_id"]}, cit)

    async def propose_update(self, *, idempotency_key: str, task_code: str, proposed_finish: str, basis: str,
                             citation_ids: list[str]) -> dict[str, Any]:
        try:
            date.fromisoformat(proposed_finish)
        except ValueError as e:
            raise ToolFailure("INVALID_INPUT", f"proposed_finish {proposed_finish!r} is not an ISO date") from e
        fh = forecast_hash(task_code, proposed_finish, basis, citation_ids)
        pid = f"PROP-{fh[:12]}"

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            known = c.execute("SELECT p.proposal_id, p.forecast_hash FROM proposal_keys k JOIN schedule_proposals p"
                              " ON p.proposal_id=k.proposal_id WHERE k.idempotency_key=?", (idempotency_key,)).fetchone()
            if known is not None:
                if known["forecast_hash"] != fh:
                    raise ToolFailure("CONFLICT", f"idempotency_key {idempotency_key[:12]}... already proposed a "
                                                  "different forecast")
                return {"proposal_id": known["proposal_id"], "status": "DRAFT"}
            if not c.execute("SELECT 1 FROM sched_tasks WHERE task_code=?", (task_code,)).fetchone():
                raise ToolFailure("NOT_FOUND", f"task_code {task_code!r} is not in the schedule")
            # keyed by (task, forecast hash): a second key for the SAME forecast reuses the proposal (one row)
            if not c.execute("SELECT 1 FROM schedule_proposals WHERE task_code=? AND forecast_hash=?", (task_code, fh)).fetchone():
                c.execute("INSERT INTO schedule_proposals(proposal_id, task_code, forecast_hash, proposed_finish, basis,"
                          " citation_ids, status, created_at) VALUES (?,?,?,?,?,?,'DRAFT',?)",
                          (pid, task_code, fh, proposed_finish, basis, json.dumps(sorted(citation_ids)),
                           datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")))
            c.execute("INSERT INTO proposal_keys(idempotency_key, proposal_id) VALUES (?,?)", (idempotency_key, pid))
            return {"proposal_id": pid, "status": "DRAFT"}
        try:
            return await self.db.tx(_tx)
        except sqlite3.IntegrityError as e:
            raise ToolFailure("CONFLICT", f"constraint violated: {e}") from e

    async def lookup_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        def _r(c: sqlite3.Connection) -> dict[str, Any] | None:
            r = c.execute("SELECT proposal_id, status FROM proposal_keys k JOIN schedule_proposals p USING(proposal_id)"
                          " WHERE k.idempotency_key=?", (idempotency_key,)).fetchone()
            return None if r is None else {"proposal_id": r["proposal_id"], "status": r["status"]}
        return await self.db.read(_r)
