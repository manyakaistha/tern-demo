"""``mcp-email`` core: guarded ``SandboxMail`` + inbound listing, shared by the MCP tools and tests.

Chaos (503) injection into a RUNNING server process: ``--chaos-file`` / ``AMBER_EMAIL_CHAOS_FILE`` names a JSON file
``{"fail_next": n}``; each send consumes one unit (the file is rewritten with ``n-1``) and the provider answers like a
503 (``UPSTREAM_ERROR``, ``retryable=true``) BEFORE any row is written, so the retry with the same key is the first
real attempt. ``sim/chaos.py`` writes that file.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure

from mcp_email.guard import GuardedMail, RecipientPolicy
from mcp_email.inbound import _connect
from mcp_email.live import LiveAccount, LiveMailbox

DEFAULT_LIMIT = 50
MAX_LIMIT = 500


class EmailStore:
    def __init__(self, db: str | Path, *, blob_dir: str | Path | None = None, erp_db: str | Path | None = None,
                 chaos_file: str | Path | None = None, account: LiveAccount | None = None) -> None:
        _connect(db).close()  # creates mail.db + the connector-private mail_inbound table before the actor opens it
        self.mail = SandboxMail(db)
        self.guarded = GuardedMail(self.mail, RecipientPolicy(erp_db))
        self.blobs = BlobStore(blob_dir)
        self.chaos_file = Path(chaos_file) if chaos_file else None
        # Live mode: a real IMAP/SMTP mailbox replaces the sandbox provider; the recipient guard stays in front of it.
        self.live = LiveMailbox(account, Path(db).with_suffix(".live.db"), blobs=self.blobs,
                                chaos_file=chaos_file) if account else None
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.guarded.close()

    def _consume_chaos(self) -> None:
        if self.chaos_file is None or not self.chaos_file.is_file():
            return
        try:
            plan = json.loads(self.chaos_file.read_text())
        except ValueError:
            return
        n = int(plan.get("fail_next", 0))
        if n > 0:
            self.chaos_file.write_text(json.dumps({**plan, "fail_next": n - 1}))
            self.mail.fail_next(1)

    async def send_email(self, a: dict[str, Any]) -> dict[str, Any]:
        for aid in a.get("attachment_artifact_ids") or []:
            if not self.blobs.exists(aid):
                raise ToolFailure("NOT_FOUND", f"attachment {aid} is not in the vault blob store")
        self.guarded.policy.check(a["to_addrs"])  # refuse BEFORE chaos or any write
        if self.live is not None:
            return await self.live.send_email(a)
        self._consume_chaos()
        try:
            return await self.guarded.send_email(
                idempotency_key=a["idempotency_key"], to_addrs=a["to_addrs"], subject=a["subject"],
                body_text=a["body_text"], mode=a["mode"], thread_id=a.get("thread_id"),
                in_reply_to=a.get("in_reply_to"), attachment_artifact_ids=a.get("attachment_artifact_ids"))
        except ConnectorUnavailable as e:
            raise ToolFailure("UPSTREAM_ERROR", f"mail provider unavailable (503): {e}; retry with the same "
                                                "idempotency_key", retryable=True) from e

    async def lookup_send(self, idempotency_key: str) -> dict[str, Any]:
        if self.live is not None:
            return await self.live.lookup_send(idempotency_key)
        return await self.guarded.lookup_send(idempotency_key=idempotency_key)

    async def list_inbound(self, since_cursor: str | None = None, thread_id: str | None = None,
                           limit: int | None = None) -> dict[str, Any]:
        if self.live is not None:
            return await self.live.list_inbound(since_cursor, thread_id, limit)
        after = 0
        if since_cursor is not None:
            if not since_cursor.isdigit():
                raise ToolFailure("INVALID_INPUT", f"since_cursor {since_cursor!r} is not a cursor from list_inbound")
            after = int(since_cursor)
        lim = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            sql = ("SELECT i.seq, i.received_at, i.eml_artifact_id, m.* FROM mail_inbound i JOIN mail_messages m"
                   " ON m.message_id=i.message_id WHERE i.seq>? AND m.direction='INBOUND' AND m.delivered=1")
            params: list[Any] = [after]
            if thread_id:
                sql += " AND m.thread_id=?"
                params.append(thread_id)
            rows = c.execute(sql + " ORDER BY i.seq LIMIT ?", (*params, lim)).fetchall()
            msgs = [{"message_id": r["message_id"], "thread_id": r["thread_id"], "in_reply_to": r["in_reply_to"],
                     "from_addr": r["from_addr"], "subject": r["subject"], "received_at": r["received_at"],
                     "eml_artifact_id": r["eml_artifact_id"]} for r in rows]
            nxt = str(rows[-1]["seq"]) if rows else since_cursor
            return {"messages": msgs, "next_cursor": nxt}
        return await self.mail.db.read(_r)
