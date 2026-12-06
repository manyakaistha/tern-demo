"""Recipient validation ("never invent vendors") + the guarded mail connector.

``RecipientPolicy`` resolves every outbound address against the ERP ``vendors`` master (``erp.db`` opened READ-ONLY).
An address is allowed only if it equals a vendor's ``rfq_email`` (case-insensitive) AND that vendor is ``ACTIVE`` and
``prequalified``. Anything else (a typo, an invented domain, V-X, a BLOCKED vendor) is refused BEFORE ``SandboxMail``
is called, so no ``mail_messages`` row is ever written for it.

``GuardedMail`` composes the unchanged ``SandboxMail`` with the policy and is a ``LedgeredConnector`` drop-in: the
engine path (``connectors={"email": GuardedMail(SandboxMail(path), RecipientPolicy(erp_db))}``) and the MCP server share
this one enforcement point. With ``erp_db=None`` the policy is open (documented for unit tests; the server logs it).
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable, Mode
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure

log = logging.getLogger("amber.email.guard")
SEND_ACTIONS = {"send_email", "send_rfq", "reminder", "clarify", "notify"}


class RecipientPolicy:
    def __init__(self, erp_db: str | Path | None) -> None:
        self.erp_db = Path(erp_db) if erp_db else None
        if self.erp_db is None:
            log.warning("recipient policy is OPEN: no ERP db configured, outbound recipients are not validated")
        elif not self.erp_db.is_file():
            raise FileNotFoundError(f"ERP db for recipient validation not found: {self.erp_db}")

    def allowed_addresses(self) -> dict[str, str]:
        """lower-cased address -> party for every ACTIVE prequalified ERP vendor and ACTIVE project-directory party."""
        assert self.erp_db is not None
        conn = sqlite3.connect(f"file:{self.erp_db}?mode=ro", uri=True, timeout=5)
        try:
            allowed = {r[0].lower(): r[1] for r in conn.execute(
                "SELECT rfq_email, vendor_id FROM vendors WHERE status='ACTIVE' AND prequalified=1")}
            # Project-directory parties (architect, engineer, ...) are ERP records too; never free-form addresses.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_parties'").fetchone():
                allowed.update({r[0].lower(): r[1] for r in conn.execute(
                    "SELECT email, role FROM project_parties WHERE status='ACTIVE'")})
            return allowed
        finally:
            conn.close()

    def check(self, to_addrs: list[str]) -> list[str]:
        """Return the vendor ids the addresses resolve to, or raise ``ToolFailure`` naming every unresolved address."""
        if self.erp_db is None:
            return []
        allowed = self.allowed_addresses()
        bad = [a for a in to_addrs if a.strip().lower() not in allowed]
        if bad:
            raise ToolFailure("INVALID_INPUT", "RECIPIENT_NOT_AN_ERP_VENDOR: refusing to send to "
                                               f"{bad}; recipients must resolve to an ACTIVE, prequalified ERP vendors "
                                               "row (never invent or contact vendors outside the ERP master)")
        return [allowed[a.strip().lower()] for a in to_addrs]


class GuardedMail:
    """``SandboxMail`` + recipient validation. Same ``act``/``lookup`` contract as ``SandboxMail``."""

    name = "email"

    def __init__(self, mail: SandboxMail, policy: RecipientPolicy) -> None:
        self.mail, self.policy = mail, policy

    async def send_email(self, *, idempotency_key: str, to_addrs: list[str], subject: str, body_text: str, mode: Mode,
                         thread_id: str | None = None, in_reply_to: str | None = None,
                         attachment_artifact_ids: list[str] | None = None) -> dict[str, Any]:
        self.policy.check(to_addrs)
        return await self.mail.send_email(idempotency_key=idempotency_key, to_addrs=to_addrs, subject=subject,
                                          body_text=body_text, mode=mode, thread_id=thread_id, in_reply_to=in_reply_to,
                                          attachment_artifact_ids=attachment_artifact_ids)

    async def lookup_send(self, *, idempotency_key: str) -> dict[str, Any]:
        return await self.mail.lookup_send(idempotency_key=idempotency_key)

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: Mode) -> dict[str, Any]:
        if action not in SEND_ACTIONS:
            raise ValueError(f"GuardedMail cannot perform {action!r}")
        self.policy.check(list(args["to_addrs"]))
        return await self.mail.act(action, args, idempotency_key=idempotency_key, mode=mode)

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        return await self.mail.lookup(action, idempotency_key=idempotency_key)

    def fail_next(self, n: int = 1) -> None:
        self.mail.fail_next(n)

    def close(self) -> None:
        self.mail.close()


__all__ = ["ConnectorUnavailable", "GuardedMail", "RecipientPolicy"]
