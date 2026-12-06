"""Official Microsoft 365 / Agent 365 Mail MCP server behind the shared approved-mail connector contract (SCAFFOLD).

Tool names and argument spellings are from Microsoft's public reference (preview; Microsoft warns names/parameters may
change, so discovery is checked on every connector and a missing tool refuses the send):
  https://learn.microsoft.com/en-us/microsoft-copilot-studio/mcp-mail-tools
  server ``mcp_MailTools`` at ``https://agent365.svc.cloud.microsoft/agents/tenants/{tenantId}/servers/mcp_MailTools``
  mcp_MailTools_graph_mail_sendMail (message, subject, toRecipients, body{contentType,content}, ccRecipients, bccRecipients,
  saveToSentItems), ..._createMessage (draft), ..._reply (id, comment), ..._listSent (filter, search, orderby, top, select).

It implements the SAME contract as ``mcp_gmail.sender.GmailOutboundConnector`` (immutable ``Packet`` bound by the approval
receipt, ``SendJournal`` write-ahead record, ``probe`` / ``operator_release``, ``outcome_unknown`` on any transport failure),
so the ledger/receipt/mandate gate and UNKNOWN_OUTCOME reconciliation apply unchanged. What is ASSUMED, not established by the
docs, and must be verified at the owner's live gate: (1) ``sendMail`` returns no message id (Graph answers 202), so the
reference recorded on success is ``amber-ref:<correlation id>`` and delivery evidence comes from ``listSent`` with the body
marker; (2) the ``listSent`` result is a Graph-style ``{"value": [...]}`` whose items carry ``body.content``/``bodyPreview``;
(3) ``search`` accepts the quoted marker. Attachments are refused (the reference lists no attachment parameter).
No live endpoint has ever been contacted; tests use an in-process Streamable-HTTP mock.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from mcp_gmail.reconcile import marker_for
from mcp_gmail.sender import (
    Packet, SendJournal, SendNotDelivered, SendOutcomeUnknown, SendRefused, RemoteTools,
)

SEND, DRAFT, REPLY, LIST_SENT = ("mcp_MailTools_graph_mail_sendMail", "mcp_MailTools_graph_mail_createMessage",
                                 "mcp_MailTools_graph_mail_reply", "mcp_MailTools_graph_mail_listSent")
_AUTH = ("unauthenticated", "401", "invalid_grant", "token expired", "unauthorized", "forbidden")
_TRANSIENT = ("timeout", "timed out", "unavailable", "429", "500", "502", "503", "504", "busy", "throttl")


def _dict(res: Any) -> dict[str, Any]:
    if getattr(res, "structured", None):
        return dict(res.structured)
    try:
        v = json.loads(getattr(res, "text", "") or "")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def _rcpt(addrs: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{"emailAddress": {"address": a}} for a in addrs]


@dataclass
class OutlookOutboundConnector:
    client: RemoteTools
    journal: SendJournal
    name: str = "outlook"
    _tools: set[str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if len(getattr(self.client, "endpoints", [None])) != 1:
            raise ValueError("OutlookOutboundConnector needs a RemoteMCPClient with exactly one endpoint (no failover for sends)")

    async def _discovered(self) -> set[str]:
        if self._tools is None:
            try:
                self._tools = {t.name for t in await self.client.list_tools()}
            except Exception as e:  # noqa: BLE001 - tools/list is read-only: no send request has been made yet
                code = getattr(e, "code", "DISCOVERY_FAILED")
                raise SendNotDelivered(code if code in ("AUTH_EXPIRED", "PAUSED") else "DISCOVERY_FAILED",
                                       f"Microsoft 365 MCP tool discovery failed ({type(e).__name__}); nothing was sent") from e
        return self._tools

    def _payload(self, p: Packet, tool: str) -> dict[str, Any]:
        if p.attachments:
            raise SendRefused("attachments are not supported by the Outlook MCP scaffold")
        content = p.rendered_body()
        if tool == REPLY:
            return {"id": p.reply_to_message_id, "comment": content}
        body = {"contentType": "Text", "content": content}
        msg: dict[str, Any] = {"subject": p.subject, "body": body, "toRecipients": _rcpt(p.to)}
        if p.cc:
            msg["ccRecipients"] = _rcpt(p.cc)
        if p.bcc:
            msg["bccRecipients"] = _rcpt(p.bcc)
        out = {"message": msg, "subject": p.subject, "toRecipients": _rcpt(p.to), "body": body}
        if p.cc:
            out["ccRecipients"] = msg["ccRecipients"]
        if p.bcc:
            out["bccRecipients"] = msg["bccRecipients"]
        if tool == SEND:
            out["saveToSentItems"] = True
        return out

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if action != "send_email":
            raise SendRefused(f"unsupported action {action!r}")
        p = Packet.from_args(args)
        tool = DRAFT if mode == "DRAFT" else (REPLY if p.reply_to_message_id else SEND)
        if tool not in await self._discovered():
            raise SendRefused(f"the Microsoft 365 Mail MCP server does not offer {tool}")
        payload = self._payload(p, tool)
        state, stored = self.journal.begin(idempotency_key, p.correlation_id, p.packet_hash())
        if state == "ACCEPTED":
            return dict(stored or {})
        if state == "CALLING":
            raise SendOutcomeUnknown("an earlier attempt of this key has no recorded answer")
        try:
            res = await self.client.call_tool(tool, payload)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", "") == "AUTH_EXPIRED":
                self.journal.mark(idempotency_key, "NOT_SENT", detail="auth expired (HTTP 401)")
                raise SendNotDelivered("AUTH_EXPIRED", "Microsoft 365 MCP credentials were rejected (401); nothing was sent") from e
            raise SendOutcomeUnknown(f"{type(e).__name__}: {str(e)[:200]}") from e
        text = (getattr(res, "text", "") or "")[:300]
        if getattr(res, "is_error", False):
            low = text.lower()
            if any(m in low for m in _AUTH):
                self.journal.mark(idempotency_key, "NOT_SENT", detail=f"auth: {text}")
                raise SendNotDelivered("AUTH_EXPIRED", f"Microsoft 365 MCP rejected the credentials: {text}")
            if any(m in low for m in _TRANSIENT):
                raise SendOutcomeUnknown(f"tool error after the request was accepted: {text}")
            self.journal.mark(idempotency_key, "NOT_SENT", detail=f"refused: {text}")
            raise SendRefused(text or "the provider refused the request")
        body = _dict(res)
        ref = str(body.get("id") or f"amber-ref:{p.correlation_id}")
        response = {"external_ref": ref, "message_id": ref, "thread_id": body.get("conversationId") or p.thread_id,
                    "correlation_id": p.correlation_id, "tool": tool, "status": "DRAFTED" if tool == DRAFT else "SENT"}
        self.journal.mark(idempotency_key, "ACCEPTED", response=response)
        return response

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        r = self.journal.get(idempotency_key)
        return json.loads(r["response"]) if r is not None and r["state"] == "ACCEPTED" else None

    async def _find_sent(self, correlation_id: str) -> dict[str, Any] | None:
        marker = marker_for(correlation_id)
        res = await self.client.call_tool(LIST_SENT, {"search": f'"{marker}"', "top": 10, "select": ["id", "subject", "bodyPreview", "body"]})
        if getattr(res, "is_error", False):
            raise RuntimeError("listSent failed")
        for m in _dict(res).get("value", []):
            text = ((m.get("body") or {}).get("content") or "") + (m.get("bodyPreview") or "")
            if marker in text:
                return m
        return None

    async def probe(self, action: str, *, idempotency_key: str) -> dict[str, Any]:
        r = self.journal.get(idempotency_key)
        if r is None or r["state"] in ("NOT_SENT", "RELEASED"):
            return {"state": "NEVER_SENT"}
        if r["state"] == "ACCEPTED":
            return {"state": "DELIVERED", "response": json.loads(r["response"])}
        try:
            m = await self._find_sent(r["correlation_id"])
        except Exception:  # noqa: BLE001 - inconclusive, never a negative
            return {"state": "UNKNOWN"}
        if m is None:
            return {"state": "UNKNOWN"}  # an empty Sent search is NOT proof of non-delivery
        response = {"external_ref": str(m.get("id")), "message_id": str(m.get("id")), "correlation_id": r["correlation_id"],
                    "tool": SEND, "status": "SENT", "via": "listSent"}
        self.journal.mark(idempotency_key, "ACCEPTED", response=response, detail="resolved by sent-items evidence")
        return {"state": "DELIVERED", "response": response}

    async def operator_release(self, action: str, *, idempotency_key: str, operator: str, note: str = "") -> None:
        r = self.journal.get(idempotency_key)
        if r is not None and r["state"] == "CALLING":
            self.journal.mark(idempotency_key, "RELEASED", detail=f"operator {operator}: {note}"[:300])
