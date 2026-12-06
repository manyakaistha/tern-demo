"""Durable SQLite state for ``mcp-gmail`` (one file; WAL; every multi-row change is ONE transaction).

Durability invariant (E2 / Feature 16): a message's raw blob, normalized row, attachments and its disposition
(event outbox row / quarantine row / early-buffer row) commit in a SINGLE transaction keyed by
``(mailbox_id, provider_message_id)``; ``connections.history_id`` is advanced only AFTERWARDS by ``advance_history``
(monotonic). A crash at any point therefore leaves either nothing, or the message ingested with the cursor behind it;
replay re-sees the id, finds the primary key, and does nothing.

Raw blobs are content-addressed by sha256 and immutable (``INSERT OR IGNORE``; reads re-hash).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp_gmail.correlate import OutboundRecord

STATUSES = ("CONNECTED", "AUTH_EXPIRED", "SYNC_ERROR", "PAUSED")

DDL = """
CREATE TABLE IF NOT EXISTS connections (
  mailbox_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, mailbox_address TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('CONNECTED','AUTH_EXPIRED','SYNC_ERROR','PAUSED')),
  scopes TEXT NOT NULL DEFAULT '', token_blob BLOB,
  history_id TEXT, sync_phase TEXT NOT NULL DEFAULT 'NEW', baseline_history_id TEXT, page_token TEXT, list_query TEXT,
  last_sync_at TEXT, last_error TEXT, wake_pending INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'REST' CHECK (source IN ('REST','MCP')), endpoint TEXT, toolsets_json TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (tenant_id, project_id, mailbox_address));
CREATE TABLE IF NOT EXISTS pending_auth (
  state TEXT PRIMARY KEY, code_verifier TEXT NOT NULL, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
  scopes TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS health_alerts (
  alert_id INTEGER PRIMARY KEY AUTOINCREMENT, mailbox_id TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
  mailbox_id TEXT NOT NULL REFERENCES connections(mailbox_id), provider_message_id TEXT NOT NULL,
  project_id TEXT NOT NULL, thread_id TEXT, direction TEXT NOT NULL CHECK (direction IN ('INBOUND','OUTBOUND')),
  message_id TEXT, in_reply_to TEXT, references_json TEXT NOT NULL, from_addr TEXT NOT NULL, to_json TEXT NOT NULL,
  subject TEXT NOT NULL, received_at TEXT NOT NULL, internal_ts INTEGER NOT NULL, raw_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  raw_size INTEGER NOT NULL, body_sha256 TEXT NOT NULL, body_source TEXT NOT NULL, parser_version TEXT NOT NULL,
  disposition TEXT NOT NULL CHECK (disposition IN ('CORRELATED','QUARANTINED','BUFFERED','OUTBOUND','ASSIGNED')),
  job_id TEXT, reason TEXT, ingested_seq INTEGER NOT NULL,
  PRIMARY KEY (mailbox_id, provider_message_id));
CREATE INDEX IF NOT EXISTS messages_project ON messages(project_id, internal_ts);
CREATE INDEX IF NOT EXISTS messages_job ON messages(job_id, internal_ts);
CREATE TABLE IF NOT EXISTS attachments (
  mailbox_id TEXT NOT NULL, provider_message_id TEXT NOT NULL, part_id TEXT NOT NULL, filename TEXT NOT NULL,
  declared_mime TEXT NOT NULL, sniffed_mime TEXT, sha256 TEXT NOT NULL REFERENCES blobs(sha256), size INTEGER NOT NULL,
  extract_status TEXT NOT NULL, extracted_text TEXT NOT NULL DEFAULT '', extract_error TEXT,
  PRIMARY KEY (mailbox_id, provider_message_id, part_id),
  FOREIGN KEY (mailbox_id, provider_message_id) REFERENCES messages(mailbox_id, provider_message_id));
CREATE TABLE IF NOT EXISTS quarantine (
  quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT, mailbox_id TEXT NOT NULL, provider_message_id TEXT NOT NULL,
  project_id TEXT NOT NULL, reason TEXT NOT NULL, reasons_json TEXT NOT NULL, candidates_json TEXT NOT NULL,
  evidence_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','ASSIGNED','DISMISSED')),
  assigned_job_id TEXT, resolved_by TEXT, resolved_at TEXT, created_at TEXT NOT NULL,
  UNIQUE (mailbox_id, provider_message_id));
CREATE TABLE IF NOT EXISTS early_buffer (
  mailbox_id TEXT NOT NULL, provider_message_id TEXT NOT NULL, buffered_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  PRIMARY KEY (mailbox_id, provider_message_id));
CREATE TABLE IF NOT EXISTS event_outbox (
  mailbox_id TEXT NOT NULL, provider_message_id TEXT NOT NULL, job_id TEXT NOT NULL, dedupe_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','DELIVERED')), attempts INTEGER NOT NULL DEFAULT 0,
  routing_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, delivered_at TEXT, seq INTEGER NOT NULL,
  PRIMARY KEY (mailbox_id, provider_message_id));
CREATE TABLE IF NOT EXISTS outbound (
  message_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, project_id TEXT NOT NULL, to_json TEXT NOT NULL, thread_id TEXT);
CREATE INDEX IF NOT EXISTS outbound_thread ON outbound(thread_id);
CREATE TABLE IF NOT EXISTS vendors (
  project_id TEXT NOT NULL, address TEXT NOT NULL, vendor_id TEXT, PRIMARY KEY (project_id, address));
CREATE TABLE IF NOT EXISTS seq (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
"""


def mailbox_id_for(tenant_id: str, project_id: str, mailbox_address: str) -> str:
    return "mbx_" + hashlib.sha256(f"{tenant_id}\x1f{project_id}\x1f{mailbox_address.lower()}".encode()).hexdigest()[:16]


def _num(h: str | None) -> int:
    return int(h) if h and str(h).isdigit() else -1


class IntegrityError(Exception):
    """A preserved raw blob no longer hashes to its address."""


class GmailStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA busy_timeout=10000")
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.executescript(DDL)
        self._in_tx = False

    def close(self) -> None:
        self.c.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self._in_tx:  # nested: join the outer transaction
            yield self.c
            return
        self.c.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        try:
            yield self.c
            self.c.execute("COMMIT")
        except BaseException:
            self.c.execute("ROLLBACK")
            raise
        finally:
            self._in_tx = False

    def next_seq(self, name: str) -> int:
        with self.tx() as c:
            c.execute("INSERT INTO seq(k, v) VALUES (?, 1) ON CONFLICT(k) DO UPDATE SET v=v+1", (name,))
            return c.execute("SELECT v FROM seq WHERE k=?", (name,)).fetchone()[0]

    # ---- connections / health -------------------------------------------------------------------------------
    def upsert_connection(self, *, tenant_id: str, project_id: str, mailbox_address: str, scopes: str,
                          token_blob: bytes, now: str) -> str:
        mid = mailbox_id_for(tenant_id, project_id, mailbox_address)
        with self.tx() as c:
            c.execute("INSERT INTO connections(mailbox_id, tenant_id, project_id, mailbox_address, status, scopes, token_blob,"
                      " created_at, updated_at) VALUES (?,?,?,?, 'CONNECTED', ?,?,?,?) ON CONFLICT(mailbox_id) DO UPDATE SET"
                      " status='CONNECTED', scopes=excluded.scopes, token_blob=excluded.token_blob, last_error=NULL,"
                      " updated_at=excluded.updated_at",
                      (mid, tenant_id, project_id, mailbox_address.lower(), scopes, token_blob, now, now))
        return mid

    def connection(self, mailbox_id: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM connections WHERE mailbox_id=?", (mailbox_id,)).fetchone()

    def connections(self, *, project_id: str | None = None) -> list[sqlite3.Row]:
        if project_id:
            return self.c.execute("SELECT * FROM connections WHERE project_id=? ORDER BY mailbox_id", (project_id,)).fetchall()
        return self.c.execute("SELECT * FROM connections ORDER BY mailbox_id").fetchall()

    def connections_by_address(self, address: str) -> list[sqlite3.Row]:
        return self.c.execute("SELECT * FROM connections WHERE mailbox_address=? ORDER BY mailbox_id", (address.lower(),)).fetchall()

    def set_status(self, mailbox_id: str, status: str, *, now: str, error: str | None = None,
                   alert: tuple[str, str] | None = None) -> None:
        assert status in STATUSES, status
        with self.tx() as c:
            c.execute("UPDATE connections SET status=?, last_error=?, updated_at=? WHERE mailbox_id=?", (status, error, now, mailbox_id))
            if alert:
                self.add_alert(mailbox_id, alert[0], alert[1], now)

    def add_alert(self, mailbox_id: str, code: str, detail: str, now: str) -> None:
        self.c.execute("INSERT INTO health_alerts(mailbox_id, code, detail, created_at) VALUES (?,?,?,?)", (mailbox_id, code, detail, now))

    def alerts(self, mailbox_id: str | None = None) -> list[sqlite3.Row]:
        if mailbox_id:
            return self.c.execute("SELECT * FROM health_alerts WHERE mailbox_id=? ORDER BY alert_id", (mailbox_id,)).fetchall()
        return self.c.execute("SELECT * FROM health_alerts ORDER BY alert_id").fetchall()

    def set_source(self, mailbox_id: str, *, source: str, endpoint: str | None = None, toolsets: list[str] | None = None) -> None:
        self.c.execute("UPDATE connections SET source=?, endpoint=COALESCE(?, endpoint), toolsets_json=COALESCE(?, toolsets_json) WHERE mailbox_id=?",
                       (source, endpoint, json.dumps(sorted(toolsets)) if toolsets is not None else None, mailbox_id))

    def save_tokens(self, mailbox_id: str, token_blob: bytes | None, now: str) -> None:
        self.c.execute("UPDATE connections SET token_blob=?, updated_at=? WHERE mailbox_id=?", (token_blob, now, mailbox_id))

    def update_sync_state(self, mailbox_id: str, **fields: Any) -> None:
        allowed = {"sync_phase", "baseline_history_id", "page_token", "list_query", "last_sync_at", "last_error", "wake_pending"}
        assert set(fields) <= allowed, set(fields) - allowed
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            self.c.execute(f"UPDATE connections SET {sets} WHERE mailbox_id=?", (*fields.values(), mailbox_id))  # noqa: S608

    def advance_history(self, mailbox_id: str, history_id: str) -> bool:
        """Monotonic cursor advance. Callers invoke this only after the data it covers has committed."""
        with self.tx() as c:
            cur = c.execute("SELECT history_id FROM connections WHERE mailbox_id=?", (mailbox_id,)).fetchone()
            if cur is None or _num(history_id) <= _num(cur[0]):
                return False
            c.execute("UPDATE connections SET history_id=? WHERE mailbox_id=?", (str(history_id), mailbox_id))
            return True

    # ---- blobs -----------------------------------------------------------------------------------------------
    def put_blob(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.c.execute("INSERT OR IGNORE INTO blobs(sha256, data) VALUES (?,?)", (sha, data))
        return sha

    def get_blob(self, sha256: str) -> bytes:
        r = self.c.execute("SELECT data FROM blobs WHERE sha256=?", (sha256,)).fetchone()
        if r is None:
            raise KeyError(sha256)
        data = bytes(r[0])
        if hashlib.sha256(data).hexdigest() != sha256:
            raise IntegrityError(f"blob {sha256} does not hash to its address")
        return data

    # ---- messages --------------------------------------------------------------------------------------------
    def has_message(self, mailbox_id: str, provider_message_id: str) -> bool:
        return self.c.execute("SELECT 1 FROM messages WHERE mailbox_id=? AND provider_message_id=?",
                              (mailbox_id, provider_message_id)).fetchone() is not None

    def message(self, mailbox_id: str, provider_message_id: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM messages WHERE mailbox_id=? AND provider_message_id=?",
                              (mailbox_id, provider_message_id)).fetchone()

    def attachments(self, mailbox_id: str, provider_message_id: str) -> list[sqlite3.Row]:
        return self.c.execute("SELECT * FROM attachments WHERE mailbox_id=? AND provider_message_id=? ORDER BY part_id",
                              (mailbox_id, provider_message_id)).fetchall()

    def count_messages(self, mailbox_id: str | None = None) -> int:
        if mailbox_id:
            return self.c.execute("SELECT COUNT(*) FROM messages WHERE mailbox_id=?", (mailbox_id,)).fetchone()[0]
        return self.c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def list_messages(self, *, project_id: str | None = None, mailbox_id: str | None = None, job_id: str | None = None,
                      thread_id: str | None = None, disposition: str | None = None, after_seq: int = 0,
                      limit: int = 50) -> list[sqlite3.Row]:
        where, args = ["ingested_seq>?"], [after_seq]
        for col, val in (("project_id", project_id), ("mailbox_id", mailbox_id), ("job_id", job_id),
                         ("thread_id", thread_id), ("disposition", disposition)):
            if val is not None:
                where.append(f"{col}=?")
                args.append(val)
        return self.c.execute(f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY ingested_seq LIMIT ?",  # noqa: S608
                              (*args, limit)).fetchall()

    # ---- directory (outbound ledger mirror + authorized vendors) ----------------------------------------------
    def record_outbound(self, rec: OutboundRecord) -> None:
        self.c.execute("INSERT INTO outbound(message_id, job_id, project_id, to_json, thread_id) VALUES (?,?,?,?,?) "
                       "ON CONFLICT(message_id) DO NOTHING",
                       (rec.message_id, rec.job_id, rec.project_id, json.dumps(sorted(a.lower() for a in rec.to_addrs)), rec.thread_id))

    def upsert_vendor(self, project_id: str, address: str, vendor_id: str | None = None) -> None:
        self.c.execute("INSERT INTO vendors(project_id, address, vendor_id) VALUES (?,?,?) ON CONFLICT(project_id, address) DO UPDATE SET vendor_id=excluded.vendor_id",
                       (project_id, address.lower(), vendor_id))

    def vendor_id(self, project_id: str, address: str) -> str | None:
        r = self.c.execute("SELECT vendor_id FROM vendors WHERE project_id=? AND address=?", (project_id, address.lower())).fetchone()
        return r[0] if r else None


class StoreDirectory:
    """``correlate.Directory`` backed by the store's ``outbound`` + ``vendors`` tables."""

    def __init__(self, store: GmailStore) -> None:
        self.s = store

    @staticmethod
    def _rec(r: sqlite3.Row) -> OutboundRecord:
        return OutboundRecord(r["message_id"], r["job_id"], r["project_id"], tuple(json.loads(r["to_json"])), r["thread_id"])

    def outbound_by_message_id(self, message_id: str) -> OutboundRecord | None:
        r = self.s.c.execute("SELECT * FROM outbound WHERE message_id=?", (message_id,)).fetchone()
        return self._rec(r) if r else None

    def outbound_by_thread(self, thread_id: str) -> list[OutboundRecord]:
        return [self._rec(r) for r in self.s.c.execute("SELECT * FROM outbound WHERE thread_id=?", (thread_id,))]

    def job_project(self, job_id: str) -> str | None:
        r = self.s.c.execute("SELECT project_id FROM outbound WHERE job_id=? LIMIT 1", (job_id,)).fetchone()
        return r[0] if r else None

    def job_recipients(self, job_id: str) -> set[str]:
        out: set[str] = set()
        for (j,) in self.s.c.execute("SELECT to_json FROM outbound WHERE job_id=?", (job_id,)):
            out.update(json.loads(j))
        return out

    def is_authorized_vendor(self, project_id: str, address: str) -> bool:
        return self.s.c.execute("SELECT 1 FROM vendors WHERE project_id=? AND address=?", (project_id, address.lower())).fetchone() is not None
