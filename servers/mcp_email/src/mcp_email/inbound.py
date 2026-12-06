"""Inbound mail delivery for the sandbox ``mail.db`` (the "IMAP side"): used by ``sim/vendor_bot.py`` and tests.

Plain synchronous sqlite3 with its OWN connection, safe to run while the ``mcp-email`` server holds the file open
(WAL + busy_timeout). Facts the frozen ``mail_messages`` block has no column for (monotonic delivery sequence,
``received_at``, the ``.eml`` artifact) live in the connector-private ``mail_inbound`` table.

* ``schedule_inbound`` stores a reply that is NOT yet visible (``delivered=0``, ``deliver_at_sim_day`` set);
* ``release_due`` makes every scheduled reply with ``deliver_at_sim_day <= sim_day`` visible, assigning the delivery
  sequence AT RELEASE TIME, so ``list_inbound``'s cursor follows delivery order (a late-released scheduled row is
  never skipped by a client that already read past its insertion position);
* a webhook re-delivery of a known Message-ID bumps ``webhook_attempts`` and changes nothing else (E-04).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sandbox_mail import _mail_ddl

# == fixtures/scenario_alpha.json project.rfq_issue_date (asserted by a test); sim day N is N days after it.
SIM_EPOCH = date(2026, 12, 1)

INBOUND_DDL = """
CREATE TABLE IF NOT EXISTS mail_inbound (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id      TEXT NOT NULL UNIQUE REFERENCES mail_messages(message_id),
  received_at     TEXT NOT NULL,
  eml_artifact_id TEXT NOT NULL
);
"""


def mail_ddl() -> str:
    return _mail_ddl() + INBOUND_DDL


def received_at_for(sim_day: float) -> str:
    base = datetime(SIM_EPOCH.year, SIM_EPOCH.month, SIM_EPOCH.day, tzinfo=UTC)
    return (base + timedelta(days=float(sim_day), hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_eml(*, message_id: str, from_addr: str, to_addrs: list[str], subject: str, body_text: str,
              in_reply_to: str | None, received_at: str, attachments: list[dict[str, Any]]) -> bytes:
    """Deterministic RFC 5322 bytes (fixed Date, fixed MIME boundary): same inputs -> same sha256."""
    m = EmailMessage(policy=SMTP)
    m["From"], m["To"], m["Subject"], m["Message-ID"] = from_addr, ", ".join(to_addrs), subject, message_id
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m["Date"] = format_datetime(datetime.fromisoformat(received_at.replace("Z", "+00:00")))
    m.set_content(body_text)
    for a in attachments:
        maintype, _, subtype = a.get("mime", "application/octet-stream").partition("/")
        m.add_attachment(a["data"], maintype=maintype, subtype=subtype or "octet-stream", filename=a["filename"])
    if attachments:
        m.set_boundary("amber-" + hashlib.sha256(message_id.encode()).hexdigest()[:24])
    return m.as_bytes()


def _connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(db_path, isolation_level=None, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=10000")
    c.execute("PRAGMA journal_mode=WAL")
    for stmt in _statements(mail_ddl()):
        c.execute(stmt)
    return c


def _statements(script: str) -> list[str]:
    out, buf = [], ""
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf += line + "\n"
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out


def schedule_inbound(db_path: str | Path, *, message_id: str, from_addr: str, to_addr: str, subject: str,
                     body_text: str, in_reply_to: str | None = None, thread_id: str | None = None,
                     deliver_at_sim_day: float, attachments: list[dict[str, Any]] | None = None,
                     blob_dir: str | Path | None = None) -> dict[str, Any]:
    """Store a reply that becomes visible when the sim clock reaches ``deliver_at_sim_day``."""
    atts = attachments or []
    blobs = BlobStore(blob_dir)
    meta = []
    for a in atts:
        aid, _ = blobs.put_bytes(a["data"])
        meta.append({"filename": a["filename"], "sha256": aid.removeprefix("sha256:"),
                     "mime": a.get("mime", "application/octet-stream")})
    c = _connect(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            if c.execute("SELECT 1 FROM mail_messages WHERE message_id=?", (message_id,)).fetchone():
                c.execute("UPDATE mail_messages SET webhook_attempts=webhook_attempts+1 WHERE message_id=?", (message_id,))
                res = {"message_id": message_id, "duplicate": True}
            else:
                tid = thread_id
                if tid is None and in_reply_to:
                    parent = c.execute("SELECT thread_id FROM mail_messages WHERE message_id=?", (in_reply_to,)).fetchone()
                    tid = parent["thread_id"] if parent else in_reply_to
                c.execute("INSERT INTO mail_messages(message_id, idempotency_key, thread_id, in_reply_to, direction,"
                          " from_addr, to_addrs, subject, body_text, attachments, deliver_at_sim_day, delivered,"
                          " webhook_attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,1)",
                          (message_id, None, tid or message_id, in_reply_to, "INBOUND", from_addr, json.dumps([to_addr]),
                           subject, body_text, json.dumps(meta), float(deliver_at_sim_day)))
                res = {"message_id": message_id, "duplicate": False}
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return res
    finally:
        c.close()


def release_due(db_path: str | Path, sim_day: float, *, blob_dir: str | Path | None = None) -> list[str]:
    """Deliver every scheduled inbound message due by ``sim_day`` (oldest scheduled first). Returns Message-IDs."""
    blobs = BlobStore(blob_dir)
    c = _connect(db_path)
    released: list[str] = []
    try:
        due = c.execute("SELECT message_id FROM mail_messages WHERE direction='INBOUND' AND delivered=0 AND"
                        " deliver_at_sim_day<=? ORDER BY deliver_at_sim_day, rowid", (float(sim_day),)).fetchall()
        for (mid,) in due:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT * FROM mail_messages WHERE message_id=? AND delivered=0", (mid,)).fetchone()
                if row is None:
                    c.execute("COMMIT")
                    continue
                received = received_at_for(row["deliver_at_sim_day"])
                atts = []
                for a in json.loads(row["attachments"]):
                    atts.append({"filename": a["filename"], "mime": a["mime"],
                                 "data": blobs.get("sha256:" + a["sha256"])})
                eml = build_eml(message_id=mid, from_addr=row["from_addr"], to_addrs=json.loads(row["to_addrs"]),
                                subject=row["subject"], body_text=row["body_text"], in_reply_to=row["in_reply_to"],
                                received_at=received, attachments=atts)
                aid, _ = blobs.put_bytes(eml)
                c.execute("UPDATE mail_messages SET delivered=1 WHERE message_id=?", (mid,))
                c.execute("INSERT INTO mail_inbound(message_id, received_at, eml_artifact_id) VALUES (?,?,?)",
                          (mid, received, aid))
                c.execute("COMMIT")
                released.append(mid)
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return released
    finally:
        c.close()


def deliver_inbound(db_path: str | Path, *, blob_dir: str | Path | None = None, sim_day: float = 0.0,
                    **kw: Any) -> dict[str, Any]:
    """Schedule and immediately release one inbound message (or bump ``webhook_attempts`` if it is a re-delivery)."""
    res = schedule_inbound(db_path, deliver_at_sim_day=sim_day, blob_dir=blob_dir, **kw)
    if not res["duplicate"]:
        release_due(db_path, sim_day, blob_dir=blob_dir)
    return res
