"""Read-only job diagnostics with acknowledgements in a separate SQLite database.

Acknowledgement records awareness only; it never approves, retries, reconciles or dismisses work.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amber_harness import core, receipts
from amber_harness.clock import iso, parse_iso


def _incident(job: str, kind: str, source: str, version: str, severity: str, summary: str,
              action: str, created: str, now: datetime, clock: str) -> dict[str, Any]:
    # The version identifies a particular occurrence; age and acknowledgement do not change the ID.
    key = json.dumps([job, kind, source, version], separators=(",", ":"), ensure_ascii=True)
    ident = "inc_" + hashlib.sha256(key.encode()).hexdigest()[:32]
    age = max(0.0, (now - parse_iso(created)).total_seconds())
    return {"incident_id": ident, "kind": kind, "severity": severity, "summary": summary,
            "next_action": action, "source_id": source, "created_at": created,
            "age_seconds": age, "clock_basis": clock}


class JobSupervision:
    def __init__(self, engine: Any, state_path: str | Path) -> None:
        self.engine = engine
        self.state_path = Path(state_path).resolve()
        store_path = Path(engine.store.path).resolve()
        if self.state_path == store_path or (self.state_path.exists() and store_path.exists()
                                             and os.path.samefile(self.state_path, store_path)):
            raise ValueError("incident state must use a separate database")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.state_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS acknowledgements (job_id TEXT NOT NULL, incident_id TEXT NOT NULL, "
                      "actor TEXT NOT NULL, comment TEXT NOT NULL, acknowledged_at TEXT NOT NULL, "
                      "PRIMARY KEY(job_id, incident_id))")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.state_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    async def inspect(self, job_id: str) -> dict[str, Any]:
        engine_now = self.engine.clock.now()
        wall_now = datetime.now(UTC)
        engine_time = iso(engine_now)

        def read(c: sqlite3.Connection) -> dict[str, Any]:
            job = core.job_row(c, job_id)
            incidents: list[dict[str, Any]] = []
            for r in c.execute("SELECT wait_id,node_id,wait_kind,wake_at FROM waits WHERE job_id=? AND status='OPEN' "
                               "AND wake_at IS NOT NULL AND wake_at<=?", (job_id, engine_time)):
                incidents.append(_incident(job_id, "overdue_wait", r["wait_id"], r["wake_at"], "HIGH",
                    f"{r['wait_kind']} wait for {r['node_id']} is past its wake time.",
                    "Check that the scheduler is running and inspect the wait before intervening.",
                    r["wake_at"], engine_now, "engine"))
            for r in c.execute("SELECT hitl_id,title,severity,created_at,decision_nonce FROM hitl_requests "
                               "WHERE job_id=? AND status='OPEN'", (job_id,)):
                incidents.append(_incident(job_id, "open_decision", r["hitl_id"], r["decision_nonce"], r["severity"],
                    f"Human decision remains open: {r['title']}", "Review the decision and its evidence in the approval inbox.",
                    r["created_at"], wall_now, "wall"))
            for r in c.execute("SELECT node_id,status,last_error,updated_at,attempt,next_attempt_at FROM dag_nodes "
                               "WHERE job_id=? AND (status='FAILED' OR (status='READY' AND next_attempt_at IS NOT NULL))", (job_id,)):
                kind = "failed_node" if r["status"] == "FAILED" else "scheduled_retry"
                event = c.execute("SELECT seq,created_at FROM event_log WHERE job_id=? AND node_id=? AND event_type=? "
                                  "ORDER BY seq DESC LIMIT 1", (job_id, r["node_id"],
                                  "NODE_FAILED" if kind == "failed_node" else "NODE_RETRY_SCHEDULED")).fetchone()
                version = str(event["seq"]) if event else f"{r['attempt']}:{r['updated_at']}:{r['next_attempt_at']}"
                created = event["created_at"] if event else r["updated_at"]
                summary = f"Node {r['node_id']} {'failed' if kind == 'failed_node' else 'is scheduled to retry'}"
                if r["last_error"]:
                    summary += f": {r['last_error'][:300]}"
                action = ("Inspect the failure and resolve its cause before using an authorized retry." if kind == "failed_node"
                          else f"Inspect the retry cause; next attempt is scheduled for {r['next_attempt_at']} (engine clock).")
                incidents.append(_incident(job_id, kind, r["node_id"], version, "HIGH" if kind == "failed_node" else "MEDIUM",
                                           summary, action, created, wall_now, "wall"))
            for r in c.execute("SELECT idem_key,node_id,connector,action,prepared_at FROM idempotency_ledger "
                               "WHERE job_id=? AND status='UNKNOWN_OUTCOME'", (job_id,)):
                event = c.execute("SELECT seq,created_at FROM event_log WHERE job_id=? AND event_type='MCP_CALL_INTERRUPTED' "
                                  "AND json_extract(payload,'$.key')=? ORDER BY seq DESC LIMIT 1", (job_id, r["idem_key"])).fetchone()
                version = str(event["seq"]) if event else r["prepared_at"]
                incidents.append(_incident(job_id, "unknown_outcome", r["idem_key"], version, "CRITICAL",
                    f"Outcome of {r['connector']}/{r['action']} at {r['node_id']} is unknown.",
                    "Reconcile against provider evidence; do not resend until the outcome is resolved.",
                    event["created_at"] if event else r["prepared_at"], wall_now, "wall"))
            # Only an approved receipt on an unfinished effect can currently matter. Superseded tickets and completed
            # effects leave old ACTIVE receipts by design, and should not create a permanent false alarm.
            for r in c.execute("SELECT r.* FROM dispatch_receipts r JOIN hitl_requests h ON h.hitl_id=r.hitl_id "
                               "JOIN dag_nodes n ON n.job_id=r.job_id AND n.node_id=r.effect_node_id "
                               "WHERE r.job_id=? AND r.status='ACTIVE' AND h.status='APPROVED' "
                               "AND n.status NOT IN ('SUCCEEDED','SATISFIED','SKIPPED','CANCELLED')", (job_id,)):
                reasons = []
                if parse_iso(r["expires_at"]) <= engine_now:
                    reasons.append("expired")
                if (receipts.evidence_revision(c, job_id, r["approval_node_id"]) != r["evidence_revision"]
                        or not core.reads_current(c, job_id, r["approval_node_id"])):
                    reasons.append("evidence changed")
                if reasons:
                    version = ",".join(reasons) + ":" + receipts.evidence_revision(c, job_id, r["approval_node_id"])
                    incidents.append(_incident(job_id, "stale_receipt", r["receipt_id"], version, "HIGH",
                        f"Approval receipt for {r['effect_node_id']} is {' and '.join(reasons)}.",
                        "Review current evidence and obtain a fresh approval before dispatch.",
                        r["expires_at"] if "expired" in reasons else r["minted_at"], engine_now, "engine"))
            incidents.sort(key=lambda i: (i["created_at"], i["incident_id"]))
            return {"job_id": job_id, "status": job["status"], "incidents": incidents}

        result = await self.engine.store.read(read)
        with self._connect() as conn:
            acks = {r["incident_id"]: r for r in conn.execute(
                "SELECT incident_id,actor,comment,acknowledged_at FROM acknowledgements WHERE job_id=?", (job_id,))}
            for incident in result["incidents"]:
                if ack := acks.get(incident["incident_id"]):
                    incident.update(acknowledged_by=ack["actor"], acknowledged_at=ack["acknowledged_at"],
                                    acknowledgement_comment=ack["comment"])
        return result

    async def acknowledge(self, job_id: str, incident_id: str, actor: str, comment: str = "") -> dict[str, Any]:
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor is required")
        if not isinstance(comment, str):
            raise ValueError("comment must be text")
        state = await self.inspect(job_id)
        incident = next((i for i in state["incidents"] if i["incident_id"] == incident_id), None)
        if incident is None:
            raise KeyError(incident_id)
        now = iso(datetime.now(UTC))
        with self._connect() as c:
            c.execute("INSERT INTO acknowledgements(job_id,incident_id,actor,comment,acknowledged_at) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(job_id,incident_id) DO NOTHING", (job_id, incident_id, actor.strip(), comment, now))
            ack = c.execute("SELECT actor,comment,acknowledged_at FROM acknowledgements WHERE job_id=? AND incident_id=?",
                            (job_id, incident_id)).fetchone()
        incident.update(acknowledged_by=ack["actor"], acknowledged_at=ack["acknowledged_at"],
                        acknowledgement_comment=ack["comment"])
        return incident
