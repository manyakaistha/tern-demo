"""amberd-side durable state for the Mission Control workspace (issue #54).

The harness database follows a frozen contract (``harness.sql``), so project scope, owner assignments and operator
reconciliation notes live in a separate SQLite file next to it (``<harness db dir>/amberd_workspace.db``; in memory when
the harness store is). Nothing here is a second source of truth for engine state: it only records what the engine does
not model (which project a job belongs to, who owns it, what an operator typed when reconciling).
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_PROJECT = "default"
MAX_ATTACHMENT_BYTES = 8_000_000  # per file; IdentityAuth lifts its 1 MB body cap to this + multipart overhead on the upload route
SCHEMA = """
CREATE TABLE IF NOT EXISTS job_projects(
  job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS job_owners(
  job_id TEXT PRIMARY KEY, owner_principal_id TEXT NOT NULL, assigned_by TEXT NOT NULL, assigned_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reconcile_notes(
  note_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, idem_key TEXT NOT NULL, outcome TEXT NOT NULL,
  external_ref TEXT, comment TEXT, resolved_by TEXT NOT NULL, hitl_id TEXT, path TEXT NOT NULL, created_at REAL NOT NULL);
"""


def workspace_db_path(harness_path: str | Path) -> str:
    p = str(harness_path)
    return ":memory:" if p == ":memory:" else str(Path(p).with_name("amberd_workspace.db"))


class WorkspaceStore:
    def __init__(self, path: str | Path = ":memory:", clock: Any = time.time) -> None:
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.clock = clock
        with self.lock:
            if str(path) != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # ---- project scope ------------------------------------------------------------------------------------------
    def set_project(self, job_id: str, project_id: str) -> None:
        """First write wins: an idempotent replay of a create can never re-home a job."""
        with self.lock:
            self.conn.execute("INSERT OR IGNORE INTO job_projects VALUES(?,?,?)", (job_id, project_id, self.clock()))

    def project_map(self, identity_store: Any = None) -> dict[str, str]:
        """job_id -> project for every job with a recorded scope (amberd table first, then the identity store's job
        registrations, which IdentityAuth writes for jobs created through ``/mcp``). Unmapped jobs are ``default``."""
        out: dict[str, str] = {}
        if identity_store is not None:
            with identity_store.lock:
                out.update({r[0]: r[1] for r in identity_store.conn.execute(
                    "SELECT resource_id, project_id FROM resources WHERE kind='job'")})
        with self.lock:
            out.update({r[0]: r[1] for r in self.conn.execute("SELECT job_id, project_id FROM job_projects")})
        return out

    # ---- owners -------------------------------------------------------------------------------------------------
    def owner(self, job_id: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.conn.execute("SELECT * FROM job_owners WHERE job_id=?", (job_id,)).fetchone()
        return None if r is None else {"owner_principal_id": r["owner_principal_id"], "assigned_by": r["assigned_by"],
                                       "assigned_at": r["assigned_at"]}

    def owners(self) -> dict[str, str]:
        with self.lock:
            return {r[0]: r[1] for r in self.conn.execute("SELECT job_id, owner_principal_id FROM job_owners")}

    def set_owner(self, job_id: str, owner: str | None, by: str) -> None:
        with self.lock:
            if owner is None:
                self.conn.execute("DELETE FROM job_owners WHERE job_id=?", (job_id,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO job_owners VALUES(?,?,?,?)", (job_id, owner, by, self.clock()))

    # ---- reconcile notes ----------------------------------------------------------------------------------------
    def note_reconcile(self, *, job_id: str, idem_key: str, outcome: str, external_ref: str | None, comment: str | None,
                       resolved_by: str, hitl_id: str | None, path: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO reconcile_notes(job_id,idem_key,outcome,external_ref,comment,resolved_by,hitl_id,path,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (job_id, idem_key, outcome, external_ref, comment, resolved_by, hitl_id, path, self.clock()))

    def last_note(self, job_id: str, idem_key: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.conn.execute("SELECT * FROM reconcile_notes WHERE job_id=? AND idem_key=? ORDER BY note_id DESC LIMIT 1",
                                  (job_id, idem_key)).fetchone()
        return None if r is None else {k: r[k] for k in ("outcome", "external_ref", "comment", "resolved_by", "hitl_id", "path", "created_at")}
