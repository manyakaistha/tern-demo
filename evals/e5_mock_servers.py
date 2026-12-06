"""TEST SUPPORT for evals/test_e5_outbound_reconcile.py: deterministic mock Streamable-HTTP MCP servers on 127.0.0.1.

``MockGmailSend``  documented Gmail MCP tools (send_message, create_draft, search_threads, get_message) + fault injection.
``MockSlack``      a Slack-shaped server (tool name is configurable; the real one is only discoverable via tools/list).
``MockOutlook``    M365 Mail MCP tool names from the public Microsoft reference (mcp_MailTools_graph_mail_*).
Each binds loopback only and contacts nothing else. Faults are consumed one per matching tool call (``faults`` list):
  "504_before"  gateway answers HTTP 504 and the request is NOT processed
  "504_after"   the request IS processed (mail recorded) but the gateway answers HTTP 504
  "hang_before" request not processed, no answer until the client times out
  "hang_after"  request processed (mail recorded), no answer until the client times out
  "tool_error"  the tool answers is_error (a definitive refusal), nothing recorded
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from typing import Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, TextContent
from pydantic import BaseModel


class Confirm(BaseModel):
    confirm: bool


class NeedText(BaseModel):
    reason: str


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ok(d: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(d))], structured_content=d)


def err(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


class MockBase:
    fault_tool = "send_message"

    def __init__(self) -> None:
        self.valid_tokens: set[str] = {"tok-1"}
        self.faults: list[str] = []
        self.http_seen: list[tuple[str, str]] = []  # (tool or "", outcome)
        self.port = free_port()
        self.path = "/mcp/v1"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.mcp = self._build()

    def _build(self) -> MCPServer:  # pragma: no cover - overridden
        raise NotImplementedError

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.path}"

    def start(self):
        inner = self.mcp.streamable_http_app(host="127.0.0.1", streamable_http_path=self.path)
        outer = self

        async def app(scope, receive, send):
            if scope["type"] != "http":
                return await inner(scope, receive, send)
            hdr = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if hdr.get("authorization", "").removeprefix("Bearer ") not in outer.valid_tokens:
                outer.http_seen.append(("", "401"))
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
            chunks, more = [], True
            while more:
                m = await receive()
                chunks.append(m.get("body", b""))
                more = m.get("more_body", False)
            body = b"".join(chunks)
            sent = [False]

            async def replay():
                if not sent[0]:
                    sent[0] = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            tool = ""
            mm = re.search(rb'"method"\s*:\s*"tools/call"', body)
            nm = re.search(rb'"name"\s*:\s*"([A-Za-z0-9_]+)"', body)
            if mm and nm:
                tool = nm.group(1).decode()
            fault = outer.faults.pop(0) if tool == outer.fault_tool and outer.faults else None
            if fault in ("504_before", "hang_before"):
                outer.http_seen.append((tool, fault))
                if fault == "hang_before":
                    await asyncio.sleep(3600)
                await send({"type": "http.response.start", "status": 504, "headers": []})
                await send({"type": "http.response.body", "body": b"gateway timeout"})
                return
            if fault in ("504_after", "hang_after"):
                outer.http_seen.append((tool, fault))

                async def swallow(_msg):
                    return None
                await inner(scope, replay, swallow)
                if fault == "hang_after":
                    await asyncio.sleep(3600)
                await send({"type": "http.response.start", "status": 504, "headers": []})
                await send({"type": "http.response.body", "body": b"gateway timeout"})
                return
            outer.http_seen.append((tool, fault or "ok"))
            if fault == "tool_error":
                outer.force_error = True
            await inner(scope, replay, send)

        self.force_error = False
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(200):
            if self._server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("mock server did not start")

    def stop(self) -> None:
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=10)

    def take_error(self) -> bool:
        v, self.force_error = self.force_error, False
        return v


class MockGmailSend(MockBase):
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.elicit: str | None = None   # None | "confirm" | "text"
        self.elicit_log: list[str] = []
        self.index_visible = True        # False: Sent mail exists but search cannot see it (indexing lag / DLP filter)
        self.full_tools = True
        super().__init__()

    def _record(self, to, subject, body, attachments, thread, reply_to) -> dict[str, Any]:
        n = len(self.sent) + len(self.drafts) + 1
        m = {"id": f"m{n}", "threadId": thread or f"th{n}", "to": list(to or []), "subject": subject, "body": body,
             "attachments": [{"filename": a.get("filename"), "content": a.get("content")} for a in attachments or []],
             "replyTo": reply_to, "labelIds": ["SENT"]}
        return m

    def _build(self) -> MCPServer:
        s = MCPServer("mock-gmail-send")
        me = self

        async def send_message(ctx: Context, to: list[str] | None = None, cc: list[str] | None = None, bcc: list[str] | None = None,
                               subject: str = "", body: str = "", attachments: list[dict] | None = None,
                               replyToMessageId: str | None = None, replyThreadId: str | None = None) -> CallToolResult:
            me.calls.append(("send_message", {"to": to, "cc": cc, "bcc": bcc, "subject": subject, "body": body,
                                              "attachments": attachments, "replyToMessageId": replyToMessageId,
                                              "replyThreadId": replyThreadId}))
            if me.take_error():
                return err("INVALID_ARGUMENT: request refused by policy")
            if me.elicit:
                msg = f"Send an email to {', '.join(to or [])} with subject {subject!r}?"
                r = await ctx.elicit(msg, Confirm if me.elicit == "confirm" else NeedText)
                me.elicit_log.append(r.action)
                if r.action != "accept":
                    return err(f"approval {r.action}d by the user" if r.action == "decline" else "approval cancelled by the user")
            thread = replyThreadId or next((x["threadId"] for x in me.sent if x["id"] == replyToMessageId), None)
            m = me._record([*(to or []), *(cc or []), *(bcc or [])], subject, body, attachments, thread, replyToMessageId)
            me.sent.append(m)
            return ok({"id": m["id"], "threadId": m["threadId"], "viewUrl": f"https://mail.example.invalid/{m['id']}"})

        async def create_draft(to: list[str] | None = None, subject: str = "", body: str = "", cc: list[str] | None = None,
                               bcc: list[str] | None = None, attachments: list[dict] | None = None,
                               replyToMessageId: str | None = None) -> CallToolResult:
            me.calls.append(("create_draft", {"to": to, "subject": subject, "body": body}))
            m = me._record(to, subject, body, attachments, None, replyToMessageId)
            m["labelIds"] = ["DRAFT"]
            m["id"] = f"d{len(me.drafts) + 1}"
            me.drafts.append(m)
            return ok({"id": m["id"], "threadId": m["threadId"]})

        async def search_threads(query: str = "", pageSize: int = 20, view: str = "THREAD_VIEW_MINIMAL") -> CallToolResult:
            me.calls.append(("search_threads", {"query": query}))
            if not me.index_visible:
                return ok({"threads": [], "resultCountEstimate": "0"})
            phrase = re.search(r'"([^"]+)"', query)
            hits = [m for m in me.sent if not phrase or phrase.group(1) in m["body"]]
            threads: dict[str, list[dict]] = {}
            for m in hits:
                threads.setdefault(m["threadId"], []).append(m)
            return ok({"threads": [{"id": t, "messageCount": len(ms), "messages": [{"id": m["id"], "threadId": t} for m in ms]}
                                   for t, ms in threads.items()], "resultCountEstimate": str(len(threads))})

        async def get_message(messageId: str, messageFormat: str = "PLAIN_TEXT") -> CallToolResult:
            me.calls.append(("get_message", {"messageId": messageId}))
            m = next((x for x in me.sent if x["id"] == messageId), None)
            if m is None:
                return err(f"NOT_FOUND: {messageId}")
            return ok({"id": m["id"], "threadId": m["threadId"], "labelIds": m["labelIds"], "plaintextBody": m["body"],
                       "subject": m["subject"]})

        s.add_tool(search_threads, name="search_threads", description="Search threads.")
        s.add_tool(get_message, name="get_message", description="Get a message.")
        s.add_tool(create_draft, name="create_draft", description="Create a draft.")
        if self.full_tools:
            s.add_tool(send_message, name="send_message", description="Send an email.")
        return s

    def n(self, tool: str) -> int:
        return sum(1 for t, _ in self.calls if t == tool)


class MockSlack(MockBase):
    fault_tool = "slack_send_message"

    def __init__(self, tool: str = "slack_send_message") -> None:
        self.tool = tool
        self.fault_tool = tool
        self.posts: list[dict[str, Any]] = []
        super().__init__()
        self.path = "/mcp"

    def _build(self) -> MCPServer:
        s = MCPServer("mock-slack")
        me = self

        async def post(channel_id: str, message: str, thread_ts: str | None = None) -> CallToolResult:
            if me.take_error():
                return err("channel_not_found")
            me.posts.append({"channel_id": channel_id, "message": message, "thread_ts": thread_ts})
            return ok({"ok": True, "ts": f"1700000000.{len(me.posts):06d}"})
        s.add_tool(post, name=self.tool, description="Send a message.")
        return s


class MockOutlook(MockBase):
    fault_tool = "mcp_MailTools_graph_mail_sendMail"

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.index_visible = True
        super().__init__()
        self.path = "/agents/tenants/t1/servers/mcp_MailTools"

    def _build(self) -> MCPServer:
        s = MCPServer("mock-outlook")
        me = self

        async def send_mail(message: dict | None = None, subject: str = "", toRecipients: list | None = None, body: dict | None = None,
                            ccRecipients: list | None = None, saveToSentItems: bool = True) -> CallToolResult:
            if me.take_error():
                return err("ErrorInvalidRecipients")
            msg = message or {}
            content = (msg.get("body") or body or {}).get("content", "")
            to = [r["emailAddress"]["address"] for r in (msg.get("toRecipients") or toRecipients or [])]
            me.sent.append({"id": f"AAMk{len(me.sent) + 1}", "subject": msg.get("subject") or subject, "to": to, "body": content})
            return ok({"status": "accepted"})  # Graph sendMail returns 202 with no message id

        async def list_sent(search: str | None = None, top: int = 10, select: list[str] | None = None) -> CallToolResult:
            if not me.index_visible:
                return ok({"value": []})
            hits = [m for m in me.sent if not search or search.strip('"') in m["body"]]
            return ok({"value": [{"id": m["id"], "subject": m["subject"], "body": {"content": m["body"]},
                                  "bodyPreview": m["body"][:200]} for m in hits[:top]]})
        s.add_tool(send_mail, name="mcp_MailTools_graph_mail_sendMail", description="Send mail.")
        s.add_tool(list_sent, name="mcp_MailTools_graph_mail_listSent", description="List sent items.")
        return s
