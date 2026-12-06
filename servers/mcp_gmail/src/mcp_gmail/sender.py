"""Approved outbound mail through Google's official remote Gmail MCP server (E5 / #39).

Tool names and argument spellings come from the public docs (nothing here has ever called Google):
  send_message  (to[], cc[], bcc[], subject, body, htmlBody, attachments[{filename,mimeType,content(base64)}], draftId,
                 replyToMessageId | replyThreadId)  -> Message {id, threadId, viewUrl}
  create_draft  (to[], cc[], bcc[], subject, body, replyToMessageId, attachments[])  -> Draft {id, threadId, ...}
  search_threads / get_message (see ``reconcile``)
  https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/send_message
  https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server  (``/mcp/v1`` full tools + form elicitation;
  ``/mcp/v1self`` = fallback without elicitation: the sensitive send tools are not offered, so this connector is DRAFT-ONLY there)

What this module guarantees (the vendor's MCP does not):
* ``Packet`` is the immutable rendered email. Its canonical args are what the approval receipt binds (``request_hash``), so
  mutating a recipient, the body, an attachment or the thread binding changes the hash and invalidates the receipt.
  Attachments are bound by filename + SHA-256 and re-verified byte for byte against the resolved content at send time.
* A correlation marker ``AMBER-<24 hex>`` is part of the approved body (the MCP send tool accepts no custom header and no
  caller Message-ID), so a lost send can be found again by ``reconcile.find_sent``.
* ``SendJournal`` is a local write-ahead record per idempotency key (CALLING before the request leaves, ACCEPTED after the
  answer). ``probe`` is the ledger's reconciliation hook: DELIVERED / NEVER_SENT (provable) / UNKNOWN (never guessed).
* A request that left without a usable answer raises ``SendOutcomeUnknown`` (``outcome_unknown = True``): the ledger parks the
  effect UNKNOWN_OUTCOME and nothing is ever re-sent blindly.
This module contains NO approval logic: the ledger/receipt gate and the E1 mandate gate wrap it (``amber_harness.outbound``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from amber_connectors_sdk.protocols import ConnectorUnavailable

from mcp_gmail.reconcile import ReconcileUnavailable, find_sent, marker_for

_ADDR = re.compile(r"^[^\s<>@,;\"']+@[^\s<>@,;\"']+\.[^\s<>@,;\"']+$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
SEND_TOOL, DRAFT_TOOL = "send_message", "create_draft"


class PacketError(ValueError):
    """The packet is malformed (nothing was sent)."""

    amber_kind = "invalid"


class SendRefused(Exception):
    """The provider/human refused the send (declined elicitation, policy, bad request). Definitive: nothing was sent."""

    amber_kind = "refused"


class SendNotDelivered(ConnectorUnavailable):
    """Definitive pre-send failure that may succeed later (e.g. expired credentials). Nothing was sent; the same key may retry."""

    amber_kind = "not_delivered"

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SendOutcomeUnknown(ConnectorUnavailable):
    """The request left (or may have) and no usable answer came back. Never retried; resolved by reconciliation."""

    outcome_unknown = True


# ----------------------------------------------------------------------------------------------------------- packet
def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


@dataclass(frozen=True)
class AttachmentRef:
    filename: str
    sha256: str
    mime_type: str = "application/octet-stream"

    def as_dict(self) -> dict[str, str]:
        return {"filename": self.filename, "sha256": self.sha256, "mime_type": self.mime_type}


@dataclass(frozen=True)
class Packet:
    to: tuple[str, ...]
    subject: str
    body_text: str
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    attachments: tuple[AttachmentRef, ...] = ()
    thread_id: str | None = None           # Gmail thread to stay in (replyThreadId)
    reply_to_message_id: str | None = None  # Gmail message id being answered (replyToMessageId; needs read scope)
    in_reply_to: str | None = None          # RFC 5322 Message-ID of the parent (recorded; Gmail sets the header itself)
    references: tuple[str, ...] = ()
    correlation_id: str = ""

    def validate(self) -> Packet:
        if not self.to:
            raise PacketError("a send needs at least one recipient")
        for a in (*self.to, *self.cc, *self.bcc):
            if not _ADDR.match(a):
                raise PacketError(f"malformed address {a!r}")
        if "\n" in self.subject or "\r" in self.subject:
            raise PacketError("subject must be one line")
        if not re.fullmatch(r"[0-9a-f]{24}", self.correlation_id):
            raise PacketError("correlation_id must be 24 hex chars (use render_packet)")
        for at in self.attachments:
            if not _HEX64.match(at.sha256) or not at.filename or "/" in at.filename or "\\" in at.filename:
                raise PacketError(f"bad attachment ref {at.filename!r}")
        return self

    def args(self) -> dict[str, Any]:
        """Canonical effect args: this dict is what the approval receipt binds. Empty optionals are omitted."""
        out: dict[str, Any] = {"to_addrs": list(self.to), "subject": self.subject, "body_text": self.body_text,
                               "correlation_id": self.correlation_id}
        if self.cc:
            out["cc_addrs"] = list(self.cc)
        if self.bcc:
            out["bcc_addrs"] = list(self.bcc)
        if self.attachments:
            out["attachments"] = [a.as_dict() for a in self.attachments]
        for k in ("thread_id", "reply_to_message_id", "in_reply_to"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.references:
            out["references"] = list(self.references)
        return out

    @classmethod
    def from_args(cls, a: dict[str, Any]) -> Packet:
        return cls(tuple(a["to_addrs"]), a["subject"], a.get("body_text", ""), tuple(a.get("cc_addrs", ())),
                   tuple(a.get("bcc_addrs", ())), tuple(AttachmentRef(x["filename"], x["sha256"], x.get("mime_type", "application/octet-stream"))
                                                        for x in a.get("attachments", ())),
                   a.get("thread_id"), a.get("reply_to_message_id"), a.get("in_reply_to"), tuple(a.get("references", ())),
                   a.get("correlation_id", "")).validate()

    def rendered_body(self) -> str:
        """The EXACT body that is sent: the approved text plus the correlation line."""
        return f"{self.body_text}\n\n--\nAmber reference: {marker_for(self.correlation_id)}"

    def packet_hash(self) -> str:
        return sha256_hex(canonical(self.args()))

    def preview(self) -> dict[str, Any]:
        """What the approver is shown: byte-for-byte what will be sent (headers Gmail sets itself are not claimed)."""
        return {"to": list(self.to), "cc": list(self.cc), "bcc": list(self.bcc), "subject": self.subject,
                "body": self.rendered_body(), "attachments": [a.as_dict() for a in self.attachments],
                "thread_id": self.thread_id, "reply_to_message_id": self.reply_to_message_id,
                "in_reply_to": self.in_reply_to, "references": list(self.references),
                "correlation_marker": marker_for(self.correlation_id), "packet_hash": self.packet_hash()}


def render_packet(job_id: str, node_id: str, *, to: list[str], subject: str, body_text: str, cc: list[str] | None = None,
                  bcc: list[str] | None = None, attachments: list[AttachmentRef] | None = None, thread_id: str | None = None,
                  reply_to_message_id: str | None = None, in_reply_to: str | None = None,
                  references: list[str] | None = None) -> Packet:
    """Build the immutable packet. The correlation id is derived from (job, node, content), so identical content from a
    different node/job gets a different marker, and any content change yields a different id (hence a different receipt)."""
    base = Packet(tuple(to), subject, body_text, tuple(cc or ()), tuple(bcc or ()), tuple(attachments or ()), thread_id,
                  reply_to_message_id, in_reply_to, tuple(references or ()), "0" * 24)
    cid = sha256_hex(f"{job_id}|{node_id}|{canonical({k: v for k, v in base.args().items() if k != 'correlation_id'})}")[:24]
    return Packet(**{**base.__dict__, "correlation_id": cid}).validate()


# ----------------------------------------------------------------------------------------------------------- journal
class SendJournal:
    """Local write-ahead record of each send attempt (own sqlite file; never the harness DB)."""

    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time) -> None:
        self._c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self._c.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._clock = clock
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.execute("CREATE TABLE IF NOT EXISTS sends(idem_key TEXT PRIMARY KEY, state TEXT NOT NULL CHECK (state IN "
                        "('CALLING','ACCEPTED','NOT_SENT','RELEASED')), correlation_id TEXT NOT NULL, packet_hash TEXT NOT NULL,"
                        " attempts INTEGER NOT NULL, response TEXT, detail TEXT, updated_at REAL NOT NULL)")

    def close(self) -> None:
        self._c.close()

    def get(self, key: str) -> sqlite3.Row | None:
        with self._lock:
            return self._c.execute("SELECT * FROM sends WHERE idem_key=?", (key,)).fetchone()

    def begin(self, key: str, correlation_id: str, packet_hash: str) -> tuple[str, dict[str, Any] | None]:
        """``("GO", None)`` (now CALLING), or ``("ACCEPTED", response)``, or ``("CALLING", None)`` (an earlier attempt's
        outcome is still unresolved: the caller must NOT send)."""
        with self._lock:
            self._c.execute("BEGIN IMMEDIATE")
            try:
                r = self._c.execute("SELECT * FROM sends WHERE idem_key=?", (key,)).fetchone()
                if r is not None and r["packet_hash"] != packet_hash:
                    raise PacketError("idempotency key reused with a different packet")
                if r is None:
                    self._c.execute("INSERT INTO sends VALUES (?,?,?,?,?,?,?,?)",
                                    (key, "CALLING", correlation_id, packet_hash, 1, None, None, self._clock()))
                    out: tuple[str, dict[str, Any] | None] = ("GO", None)
                elif r["state"] == "ACCEPTED":
                    out = ("ACCEPTED", json.loads(r["response"]))
                elif r["state"] == "CALLING":
                    out = ("CALLING", None)
                else:  # NOT_SENT / RELEASED: provably nothing left, a new attempt is allowed
                    self._c.execute("UPDATE sends SET state='CALLING', attempts=attempts+1, updated_at=? WHERE idem_key=?",
                                    (self._clock(), key))
                    out = ("GO", None)
                self._c.execute("COMMIT")
                return out
            except BaseException:
                self._c.execute("ROLLBACK")
                raise

    def mark(self, key: str, state: str, *, response: dict[str, Any] | None = None, detail: str | None = None) -> None:
        with self._lock:
            self._c.execute("UPDATE sends SET state=?, response=COALESCE(?, response), detail=?, updated_at=? WHERE idem_key=?",
                            (state, canonical(response) if response is not None else None, detail, self._clock(), key))

    def attempts(self, key: str) -> int:
        r = self.get(key)
        return 0 if r is None else int(r["attempts"])


# ----------------------------------------------------------------------------------------------------------- connector
class RemoteTools(Protocol):
    async def list_tools(self, **kw: Any) -> list[Any]: ...
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any: ...


_AUTH = ("unauthenticated", "401", "invalid_grant", "token expired", "auth_expired", "credential")
_TRANSIENT = ("deadline", "unavailable", "internal", "timeout", "timed out", "500", "502", "503", "504", "backend")


def _result_dict(res: Any) -> dict[str, Any]:
    if getattr(res, "structured", None):
        return dict(res.structured)
    try:
        v = json.loads(getattr(res, "text", "") or "")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


@dataclass
class GmailOutboundConnector:
    """``LedgeredConnector`` (+ ``probe`` / ``operator_release``) over the remote Gmail MCP server.

    ``draft_only=True`` is the ``/mcp/v1self`` posture: COMMIT sends are refused up front, DRAFT creates a draft.
    ``attachment_source(sha256) -> bytes`` resolves approved attachment refs; bytes whose digest differs are refused."""

    client: RemoteTools
    journal: SendJournal
    attachment_source: Callable[[str], bytes] | None = None
    draft_only: bool = False
    name: str = "gmail"
    _tools: set[str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # A write/send client must have exactly ONE endpoint: failing over to a second endpoint after a timeout would be a
        # blind resend (the first request may have been accepted). Use /mcp/v1 for sends, /mcp/v1self only as a separate
        # draft-only connector.
        if len(getattr(self.client, "endpoints", [None])) != 1:
            raise ValueError("GmailOutboundConnector needs a RemoteMCPClient with exactly one endpoint (no failover for sends)")

    async def _discovered(self) -> set[str]:
        if self._tools is None:
            try:
                self._tools = {t.name for t in await self.client.list_tools()}
            except Exception as e:  # noqa: BLE001 - tools/list is read-only: no send request has been made yet
                code = getattr(e, "code", "DISCOVERY_FAILED")
                raise SendNotDelivered(code if code in ("AUTH_EXPIRED", "PAUSED") else "DISCOVERY_FAILED",
                                       f"Gmail MCP tool discovery failed ({type(e).__name__}); nothing was sent") from e
        return self._tools

    def _mail_args(self, p: Packet, tool: str) -> dict[str, Any]:
        atts = []
        for a in p.attachments:
            if self.attachment_source is None:
                raise SendRefused(f"attachment {a.filename} cannot be resolved (no attachment source configured)")
            data = self.attachment_source(a.sha256)
            if sha256_hex(data) != a.sha256:
                raise SendRefused(f"attachment {a.filename} does not match its approved SHA-256")
            atts.append({"filename": a.filename, "mimeType": a.mime_type, "content": base64.b64encode(data).decode()})
        out: dict[str, Any] = {"to": list(p.to), "subject": p.subject, "body": p.rendered_body()}
        if p.cc:
            out["cc"] = list(p.cc)
        if p.bcc:
            out["bcc"] = list(p.bcc)
        if atts:
            out["attachments"] = atts
        if tool == SEND_TOOL:
            if p.reply_to_message_id:
                out["replyToMessageId"] = p.reply_to_message_id
            elif p.thread_id:
                out["replyThreadId"] = p.thread_id
        elif p.reply_to_message_id:
            out["replyToMessageId"] = p.reply_to_message_id
        return out

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if action != "send_email":
            raise SendRefused(f"unsupported action {action!r}")
        p = Packet.from_args(args)
        tool = SEND_TOOL if mode == "COMMIT" else DRAFT_TOOL
        if tool == SEND_TOOL and self.draft_only:
            raise SendRefused("this connection is draft-only (/mcp/v1self): sending is not available")
        if tool not in await self._discovered():
            raise SendRefused(f"the Gmail MCP server does not offer {tool}")
        payload = self._mail_args(p, tool)  # may refuse BEFORE anything is journaled or sent
        state, stored = self.journal.begin(idempotency_key, p.correlation_id, p.packet_hash())
        if state == "ACCEPTED":
            return dict(stored or {})
        if state == "CALLING":
            raise SendOutcomeUnknown("an earlier attempt of this key has no recorded answer")
        try:
            res = await self.client.call_tool(tool, payload)
        except Exception as e:  # noqa: BLE001 - classified below
            code = getattr(e, "code", "")
            if code == "AUTH_EXPIRED":
                self.journal.mark(idempotency_key, "NOT_SENT", detail="auth expired (HTTP 401)")
                raise SendNotDelivered("AUTH_EXPIRED", "Gmail MCP credentials were rejected (401); nothing was sent") from e
            if code == "PAUSED":
                self.journal.mark(idempotency_key, "NOT_SENT", detail="client paused")
                raise SendNotDelivered("PAUSED", "Gmail MCP client is paused; nothing was sent") from e
            # timeout / 5xx / transport error: the request may have been accepted. Journal stays CALLING.
            raise SendOutcomeUnknown(f"{type(e).__name__}: {str(e)[:200]}") from e
        text = (getattr(res, "text", "") or "")[:300]
        if getattr(res, "is_error", False):
            low = text.lower()
            if any(m in low for m in _AUTH):
                self.journal.mark(idempotency_key, "NOT_SENT", detail=f"auth: {text}")
                raise SendNotDelivered("AUTH_EXPIRED", f"Gmail MCP rejected the credentials: {text}")
            if any(m in low for m in _TRANSIENT):
                raise SendOutcomeUnknown(f"tool error after the request was accepted: {text}")
            self.journal.mark(idempotency_key, "NOT_SENT", detail=f"refused: {text}")
            raise SendRefused(text or "the provider refused the request")
        body = _result_dict(res)
        mid = body.get("id")
        if not mid:
            raise SendOutcomeUnknown("the provider answered without a message id")
        response = {"external_ref": str(mid), "message_id": str(mid), "thread_id": body.get("threadId"),
                    "view_url": body.get("viewUrl"), "correlation_id": p.correlation_id, "tool": tool,
                    "status": "SENT" if tool == SEND_TOOL else "DRAFTED"}
        self.journal.mark(idempotency_key, "ACCEPTED", response=response)
        return response

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        r = self.journal.get(idempotency_key)
        return json.loads(r["response"]) if r is not None and r["state"] == "ACCEPTED" else None

    async def probe(self, action: str, *, idempotency_key: str) -> dict[str, Any]:
        """The ledger's reconciliation hook. NEVER_SENT only when the journal proves the request never left; an empty search
        result NEVER proves non-delivery (-> UNKNOWN)."""
        r = self.journal.get(idempotency_key)
        if r is None or r["state"] in ("NOT_SENT", "RELEASED"):
            return {"state": "NEVER_SENT"}
        if r["state"] == "ACCEPTED":
            return {"state": "DELIVERED", "response": json.loads(r["response"])}
        try:
            ev = await find_sent(self.client, r["correlation_id"])
        except (ReconcileUnavailable, Exception):  # noqa: BLE001 - an inconclusive probe is not a negative
            return {"state": "UNKNOWN"}
        if ev is None:
            return {"state": "UNKNOWN"}
        response = {"external_ref": ev.message_id, "message_id": ev.message_id, "thread_id": ev.thread_id,
                    "correlation_id": ev.correlation_id, "tool": SEND_TOOL, "status": "SENT", "via": ev.via}
        self.journal.mark(idempotency_key, "ACCEPTED", response=response, detail="resolved by sent-mail evidence")
        return {"state": "DELIVERED", "response": response}

    async def operator_release(self, action: str, *, idempotency_key: str, operator: str, note: str = "") -> None:
        """An operator verified non-delivery: the journal may allow ONE new attempt under the same key."""
        r = self.journal.get(idempotency_key)
        if r is not None and r["state"] == "CALLING":
            self.journal.mark(idempotency_key, "RELEASED", detail=f"operator {operator}: {note}"[:300])
