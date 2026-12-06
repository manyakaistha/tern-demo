"""Reconciliation of an uncertain Gmail send: positive evidence only.

A send whose outcome is unknown (timeout, 5xx after the request left, crash after the request started) is resolved by
SEARCHING SENT MAIL for the Amber correlation marker that the approved packet carried in its body
(``AMBER-<24 hex>``, see ``sender.Packet``). The official Gmail MCP server's ``send_message`` accepts no custom header and
no caller-chosen Message-ID, so the marker is a body line, and search is the documented ``search_threads`` tool with the
``in:sent`` operator (https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/search_threads).

HARD RULE (C-10): an EMPTY result is NOT proof of non-delivery. Search is eventually consistent, can be filtered by
DLP/security policy (``omittedContent``) and can miss a message that is still being indexed. ``find_sent`` therefore returns
evidence or ``None``, and ``None`` only ever means "no proof either way": the caller keeps the send UNKNOWN_OUTCOME until an
operator resolves it. This module never sends anything.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

MARKER_PREFIX = "AMBER-"
_MARKER = re.compile(r"AMBER-[0-9a-f]{24}")


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


@dataclass(frozen=True)
class SentEvidence:
    message_id: str
    thread_id: str | None
    correlation_id: str
    via: str  # which provider fields proved it


def marker_for(correlation_id: str) -> str:
    return f"{MARKER_PREFIX}{correlation_id}"


def _json(res: Any) -> dict[str, Any]:
    if getattr(res, "structured", None):
        return dict(res.structured)
    try:
        v = json.loads(getattr(res, "text", "") or "")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


async def find_sent(client: ToolCaller, correlation_id: str, *, page_size: int = 20) -> SentEvidence | None:
    """Positive evidence that the packet carrying ``correlation_id`` is in the mailbox's Sent mail, else ``None``.

    Candidate messages come from ``search_threads(query='in:sent "AMBER-..."')``; each is then read with ``get_message`` and
    accepted ONLY if its SENT label is present and its body contains the exact marker (a fuzzy full-text hit is not evidence).
    A tool error is an inconclusive probe, never a negative: it raises ``ReconcileUnavailable``.
    """
    marker = marker_for(correlation_id)
    res = await client.call_tool("search_threads", {"query": f'in:sent "{marker}"', "pageSize": page_size,
                                                    "view": "THREAD_VIEW_IDS_ONLY"})
    if getattr(res, "is_error", False):
        raise ReconcileUnavailable(f"search_threads failed: {getattr(res, 'text', '')[:200]}")
    candidates: list[tuple[str, str | None]] = []
    for t in _json(res).get("threads", []):
        for m in t.get("messages") or []:
            candidates.append((str(m["id"]), m.get("threadId") or t.get("id")))
    for mid, tid in candidates:
        got = await client.call_tool("get_message", {"messageId": mid, "messageFormat": "PLAIN_TEXT"})
        if getattr(got, "is_error", False):
            raise ReconcileUnavailable(f"get_message {mid} failed: {getattr(got, 'text', '')[:200]}")
        body = _json(got)
        text = str(body.get("plaintextBody") or body.get("snippet") or "")
        if "SENT" in (body.get("labelIds") or []) and marker in _MARKER.findall(text):
            return SentEvidence(mid, body.get("threadId") or tid, correlation_id, "search_threads+get_message")
    return None


class ReconcileUnavailable(Exception):
    """The reconciliation probe itself could not complete (inconclusive; the send stays UNKNOWN_OUTCOME)."""
