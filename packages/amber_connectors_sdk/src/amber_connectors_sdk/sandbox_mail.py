"""Sandbox mail system of record (``mail.db``, ``connectors.sql -> mail_messages``).

Minimal Wave-1 implementation so the harness ledger has a REAL provider with its own DB file and
provider-side dedupe (``UNIQUE(idempotency_key)``). Wave 2 (``servers/mcp_email``) wraps this
behind MCP and adds inbound delivery / vendor_bot / chaos; it must keep these semantics.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from amber_schemas.validate import contract_text

from amber_connectors_sdk.protocols import ConnectorUnavailable, Mode
from amber_connectors_sdk.sqlite_actor import SqliteActor


def _mail_ddl() -> str:
    """Only the mail.db block of connectors.sql (each system of record owns its own file)."""
    sql = contract_text("connectors.sql")
    start = sql.index("-- ---------------- mail.db")
    end = sql.index("-- ---------------- schedule.db")
    return sql[start:end]


class SandboxMail:
    name = "email"

    def __init__(self, path: str | Path, *, from_addr: str = "procurement@amber.local") -> None:
        self.db = SqliteActor(path, init_sql=_mail_ddl(), name="mail")
        self.from_addr = from_addr
        self._fail_next = 0

    def fail_next(self, n: int = 1) -> None:
        """Chaos: the next ``n`` sends raise ConnectorUnavailable (simulated 503) before any effect."""
        self._fail_next = n

    @staticmethod
    def message_id_for(idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
        return f"<{digest}@amber.local>"

    async def send_email(self, *, idempotency_key: str, to_addrs: list[str], subject: str, body_text: str,
                         mode: Mode, thread_id: str | None = None, in_reply_to: str | None = None,
                         attachment_artifact_ids: list[str] | None = None) -> dict[str, Any]:
        if self._fail_next > 0:
            self._fail_next -= 1
            raise ConnectorUnavailable("mail provider 503 (injected)")
        mid = self.message_id_for(idempotency_key)

        def _tx(c):
            row = c.execute("SELECT message_id, thread_id, delivered FROM mail_messages WHERE idempotency_key=?",
                            (idempotency_key,)).fetchone()
            if row:
                return {"message_id": row["message_id"], "thread_id": row["thread_id"], "status": "ALREADY_SENT"}
            tid = thread_id or mid
            c.execute(
                "INSERT INTO mail_messages(message_id, idempotency_key, thread_id, in_reply_to, direction, from_addr,"
                " to_addrs, subject, body_text, attachments, delivered) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, idempotency_key, tid, in_reply_to, "OUTBOUND", self.from_addr, json.dumps(to_addrs), subject,
                 body_text, json.dumps([{"artifact_id": a} for a in attachment_artifact_ids or []]),
                 1 if mode == "COMMIT" else 0))
            return {"message_id": mid, "thread_id": tid, "status": "SENT" if mode == "COMMIT" else "DRAFTED"}

        return await self.db.tx(_tx)

    async def lookup_send(self, *, idempotency_key: str) -> dict[str, Any]:
        def _r(c):
            row = c.execute("SELECT message_id, delivered FROM mail_messages WHERE idempotency_key=?",
                            (idempotency_key,)).fetchone()
            if not row:
                return {"found": False}
            return {"found": True, "message_id": row["message_id"], "status": "SENT" if row["delivered"] else "DRAFTED"}
        return await self.db.read(_r)

    # ---- LedgeredConnector adapter -------------------------------------------------------
    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: Mode) -> dict[str, Any]:
        if action not in {"send_email", "send_rfq", "reminder", "clarify", "notify"}:
            raise ValueError(f"SandboxMail cannot perform {action!r}")
        out = await self.send_email(idempotency_key=idempotency_key, to_addrs=list(args["to_addrs"]),
                                    subject=args["subject"], body_text=args["body_text"], mode=mode,
                                    thread_id=args.get("thread_id"), in_reply_to=args.get("in_reply_to"),
                                    attachment_artifact_ids=args.get("attachment_artifact_ids"))
        return {**out, "external_ref": out["message_id"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        r = await self.lookup_send(idempotency_key=idempotency_key)
        if not r["found"]:
            return None
        return {"message_id": r["message_id"], "status": r["status"], "external_ref": r["message_id"]}

    def close(self) -> None:
        self.db.close()
