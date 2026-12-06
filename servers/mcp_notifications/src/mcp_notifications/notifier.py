"""Idempotent job-transition notifications: official Slack MCP server (+ Teams adapter interface, webhook fallback).

Slack: official remote MCP server ``https://mcp.slack.com/mcp`` (Streamable HTTP, user-token OAuth; docs:
https://docs.slack.dev/ai/slack-mcp-server/). The public page names the capability "Send message" (scope ``chat:write``)
but does NOT publish the tool identifier or its argument names, so ``send_tool`` and the argument mapping are CONFIGURABLE
(default ``slack_send_message`` with ``channel_id``/``message``/``thread_ts`` is an UNVERIFIED assumption) and the tool must be
present in ``tools/list`` or the notification is refused (``NOT_SENT``). Teams: same interface, tool name configurable
(no public tool identifier was found); nothing Teams-specific is claimed beyond that.

Exactly-once per transition key: a local ``NotificationLog`` row is claimed BEFORE the request leaves. A definitive pre-send
failure (auth, refused, tool missing) releases the claim (``NOT_SENT``, retry allowed). A failure after the request may have
left (timeout/5xx) is ``UNKNOWN`` and is NEVER re-posted automatically (a duplicate chat post is not retried blindly).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

KINDS = ("approval_needed", "escalation", "reconciliation_required", "completed", "killed")


@dataclass(frozen=True)
class Transition:
    key: str          # unique per durable transition, e.g. "<job>:HITL_OPENED:<hitl_id>"
    kind: str         # one of KINDS
    job_id: str
    title: str
    detail: str = ""
    node_id: str | None = None
    hitl_id: str | None = None


class NotificationLog:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time) -> None:
        self._c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self._c.row_factory = sqlite3.Row
        self._lock, self._clock = threading.Lock(), clock
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.execute("CREATE TABLE IF NOT EXISTS notifications(transition_key TEXT PRIMARY KEY, channel TEXT NOT NULL,"
                        " state TEXT NOT NULL CHECK (state IN ('CLAIMED','SENT','UNKNOWN','NOT_SENT')), ref TEXT, detail TEXT,"
                        " updated_at REAL NOT NULL)")

    def close(self) -> None:
        self._c.close()

    def claim(self, key: str, channel: str) -> bool:
        """True only for the single caller that may send: a new key, or one that provably never left (NOT_SENT)."""
        with self._lock:
            self._c.execute("BEGIN IMMEDIATE")
            try:
                r = self._c.execute("SELECT state FROM notifications WHERE transition_key=?", (key,)).fetchone()
                if r is None:
                    self._c.execute("INSERT INTO notifications VALUES (?,?,?,?,?,?)", (key, channel, "CLAIMED", None, None, self._clock()))
                    go = True
                elif r["state"] == "NOT_SENT":
                    self._c.execute("UPDATE notifications SET state='CLAIMED', updated_at=? WHERE transition_key=?", (self._clock(), key))
                    go = True
                else:
                    go = False
                self._c.execute("COMMIT")
                return go
            except BaseException:
                self._c.execute("ROLLBACK")
                raise

    def finish(self, key: str, state: str, *, ref: str | None = None, detail: str | None = None) -> None:
        with self._lock:
            self._c.execute("UPDATE notifications SET state=?, ref=?, detail=?, updated_at=? WHERE transition_key=?",
                            (state, ref, detail, self._clock(), key))

    def state(self, key: str) -> str | None:
        with self._lock:
            r = self._c.execute("SELECT state FROM notifications WHERE transition_key=?", (key,)).fetchone()
        return None if r is None else r["state"]


class RemoteTools(Protocol):
    async def list_tools(self, **kw: Any) -> list[Any]: ...
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any: ...


class Webhook(Protocol):
    async def post(self, text: str) -> str | None: ...


def render_text(t: Transition, mission_control_url: str) -> str:
    link = f"{mission_control_url.rstrip('/')}/jobs/{t.job_id}" + (f"?hitl={t.hitl_id}" if t.hitl_id else "")
    head = {"approval_needed": "Approval needed", "escalation": "Escalation", "reconciliation_required": "Reconciliation required",
            "completed": "Completed", "killed": "Killed by user"}[t.kind]
    return f"[{head}] {t.title}\n{t.detail}\n{link}\n(ref {t.key})".replace("\n\n", "\n")


class _McpNotifier:
    channel = ""

    def __init__(self, client: RemoteTools | None, log: NotificationLog, *, mission_control_url: str, send_tool: str,
                 webhook: Webhook | None = None) -> None:
        if client is not None and len(getattr(client, "endpoints", [None])) != 1:
            raise ValueError("a notifier needs a client with exactly one endpoint (no failover for posts)")
        self.client, self.log, self.url, self.tool, self.webhook = client, log, mission_control_url, send_tool, webhook
        self.sent: list[str] = []

    def _args(self, text: str, thread: str | None) -> dict[str, Any]:
        raise NotImplementedError

    async def notify(self, t: Transition, *, thread: str | None = None) -> str:
        """``SENT`` | ``SKIPPED`` (already handled for this key) | ``NOT_SENT`` | ``UNKNOWN``."""
        if t.kind not in KINDS:
            raise ValueError(f"unknown transition kind {t.kind!r}")
        if not self.log.claim(t.key, self.channel):
            return "SKIPPED"
        text = render_text(t, self.url)
        if self.client is None:  # webhook-only configuration
            return await self._via_webhook(t, text)
        try:
            if self.tool not in {x.name for x in await self.client.list_tools()}:
                self.log.finish(t.key, "NOT_SENT", detail=f"{self.tool} not offered by the server")
                return "NOT_SENT"
            res = await self.client.call_tool(self.tool, self._args(text, thread))
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", "") in ("AUTH_EXPIRED", "PAUSED"):
                self.log.finish(t.key, "NOT_SENT", detail=getattr(e, "code", ""))
                return "NOT_SENT"
            self.log.finish(t.key, "UNKNOWN", detail=f"{type(e).__name__}: {str(e)[:200]}")
            return "UNKNOWN"  # the request may have left: never re-posted automatically
        if getattr(res, "is_error", False):
            self.log.finish(t.key, "NOT_SENT", detail=(getattr(res, "text", "") or "")[:200])
            return "NOT_SENT"
        s = getattr(res, "structured", None) or {}
        self.log.finish(t.key, "SENT", ref=str(s.get("ts") or ""))
        self.sent.append(t.key)
        return "SENT"

    async def _via_webhook(self, t: Transition, text: str) -> str:
        if self.webhook is None:
            self.log.finish(t.key, "NOT_SENT", detail="no transport configured")
            return "NOT_SENT"
        try:
            ref = await self.webhook.post(text)
        except Exception as e:  # noqa: BLE001
            self.log.finish(t.key, "UNKNOWN", detail=f"{type(e).__name__}")
            return "UNKNOWN"
        self.log.finish(t.key, "SENT", ref=ref)
        self.sent.append(t.key)
        return "SENT"


class SlackMcpNotifier(_McpNotifier):
    channel = "slack"

    def __init__(self, client: RemoteTools | None, log: NotificationLog, *, channel_id: str, mission_control_url: str,
                 send_tool: str = "slack_send_message", webhook: Webhook | None = None) -> None:
        super().__init__(client, log, mission_control_url=mission_control_url, send_tool=send_tool, webhook=webhook)
        self.channel_id = channel_id

    def _args(self, text: str, thread: str | None) -> dict[str, Any]:
        out = {"channel_id": self.channel_id, "message": text}
        if thread:
            out["thread_ts"] = thread
        return out


class TeamsMcpNotifier(_McpNotifier):
    """Teams adapter interface: identical idempotency contract; the tool name and target mapping are configuration."""

    channel = "teams"

    def __init__(self, client: RemoteTools | None, log: NotificationLog, *, target: dict[str, Any], mission_control_url: str,
                 send_tool: str, webhook: Webhook | None = None) -> None:
        super().__init__(client, log, mission_control_url=mission_control_url, send_tool=send_tool, webhook=webhook)
        self.target = dict(target)

    def _args(self, text: str, thread: str | None) -> dict[str, Any]:
        return {**self.target, "message": text, **({"reply_to": thread} if thread else {})}


class IncomingWebhook:
    """Fallback ONLY when configured: POST ``{"text": ...}`` to the configured URL."""

    def __init__(self, url: str, *, timeout_s: float = 10.0) -> None:
        self.url, self.timeout = url, timeout_s

    async def post(self, text: str) -> str | None:
        import httpx2

        async with httpx2.AsyncClient(timeout=self.timeout) as c:
            r = await c.post(self.url, json={"text": text})
            r.raise_for_status()
            return None


# ------------------------------------------------------------------ transitions from the durable event log
def transitions_from_events(rows: list[sqlite3.Row]) -> list[Transition]:
    """Map durable harness events to notification transitions. ``key`` embeds the stable event identity, so a re-scan after a
    crash or a duplicate delivery of the same event yields the same key (and the log suppresses the second post)."""
    out: list[Transition] = []
    for r in rows:
        p = json.loads(r["payload"])
        et = r["event_type"]
        if et == "HITL_OPENED":
            proj = (p.get("_proj") or [{}])[0]
            title = str(p.get("title") or proj.get("title") or "approval")
            kind = "reconciliation_required" if title.startswith("Reconcile uncertain send") else "approval_needed"
            out.append(Transition(f"{r['job_id']}:HITL_OPENED:{p.get('hitl_id')}", kind, r["job_id"], title,
                                  str(proj.get("question") or "")[:300], r["node_id"], p.get("hitl_id")))
        elif et == "JOB_SUCCEEDED":
            out.append(Transition(f"{r['job_id']}:JOB_SUCCEEDED", "completed", r["job_id"], "Job completed"))
        elif et == "JOB_FAILED":
            out.append(Transition(f"{r['job_id']}:JOB_FAILED", "escalation", r["job_id"], "Job failed", str(p.get("reason") or "")[:300]))
        elif et == "JOB_CANCELLED" and p.get("killed_by") == "user":
            detail = f"Reason: {p.get('reason') or 'none given'}"
            interrupted = p.get("interrupted") or []
            if interrupted:
                detail += "; interrupted: " + ", ".join(f"{i.get('label')} [{i.get('node_id')}]" for i in interrupted)
            out.append(Transition(f"{r['job_id']}:JOB_CANCELLED", "killed", r["job_id"], "Job killed by the user", detail[:300]))
    return out


def read_events(db_path: str | Path, *, after_seq: int = 0) -> list[sqlite3.Row]:
    c = sqlite3.connect(f"file:{Path(db_path).resolve().as_posix()}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        return c.execute("SELECT seq, job_id, event_type, node_id, payload FROM event_log WHERE seq>? AND event_type IN"
                         " ('HITL_OPENED','JOB_SUCCEEDED','JOB_FAILED','JOB_CANCELLED') ORDER BY seq", (after_seq,)).fetchall()
    finally:
        c.close()


async def notify_pending(db_path: str | Path, notifier: _McpNotifier, *, after_seq: int = 0) -> dict[str, str]:
    """Scan the harness event log from ``after_seq`` (0 is safe: the per-key log makes every post at-most-once)."""
    return {t.key: await notifier.notify(t) for t in transitions_from_events(read_events(db_path, after_seq=after_seq))}
