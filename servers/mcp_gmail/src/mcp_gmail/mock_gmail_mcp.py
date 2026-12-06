"""Deterministic mock of the remote Gmail MCP server over REAL Streamable HTTP on 127.0.0.1 (TEST SUPPORT ONLY).

Two uvicorn servers stand in for ``/mcp/v1`` (all tools) and ``/mcp/v1self`` (read tools only). Data and credentials come
from a ``MockGmail`` (``deliver``, ``revoke_user``, ``expire_access_tokens`` ...). The bearer token is checked per HTTP
request (401 when unknown/expired), and the tools use the documented names and argument/field spellings
(``search_threads``, ``get_thread``, ``get_message`` with ``messageFormat``; see ``remote_client`` for the doc URLs).
It binds loopback only and never contacts any other host.
"""
from __future__ import annotations

import contextvars
import json
import socket
import threading
import time
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from mcp_gmail.mock_gmail import MockGmail

_EMAIL: contextvars.ContextVar[str | None] = contextvars.ContextVar("mock_gmail_mcp_email", default=None)
PAGE_MAX = 50


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _BearerGate:
    """ASGI middleware: Authorization: Bearer <token> must be a live token of the mock, else HTTP 401."""

    def __init__(self, app: Any, gmail: MockGmail, log: list[str]) -> None:
        self.app, self.gmail, self.log = app, gmail, log

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        hdr = dict(scope["headers"]).get(b"authorization", b"").decode()
        email = self.gmail._access.get(hdr.removeprefix("Bearer "))  # noqa: SLF001
        self.log.append("401" if email is None else "ok")
        if email is None:
            body = json.dumps({"error": {"code": 401, "status": "UNAUTHENTICATED"}}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
            return
        tok = _EMAIL.set(email)
        try:
            await self.app(scope, receive, send)
        finally:
            _EMAIL.reset(tok)


class _Running:
    def __init__(self, app: Any, port: int) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        assert self.server.started, "mock gmail mcp server did not start"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)


class MockGmailMcp:
    def __init__(self, gmail: MockGmail) -> None:
        self.gmail = gmail
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []
        self.auth_log: list[str] = []
        self._running: list[_Running] = []
        self.url_v1: str | None = None
        self.url_v1self: str | None = None

    # ---- lifecycle ------------------------------------------------------------------------------------------
    def start(self, *, primary: bool = True, fallback: bool = True) -> MockGmailMcp:
        self.url_v1 = f"http://127.0.0.1:{_free_port()}/mcp/v1"  # always allocated so a DOWN primary is a refused connection
        self.url_v1self = f"http://127.0.0.1:{_free_port()}/mcp/v1self"
        for want, url, full in ((primary, self.url_v1, True), (fallback, self.url_v1self, False)):
            if want:
                port, path = int(url.split(":")[2].split("/")[0]), "/" + url.split("/", 3)[3]
                app = self._build(full).streamable_http_app(streamable_http_path=path, stateless_http=True)
                self._running.append(_Running(_BearerGate(app, self.gmail, self.auth_log), port))
        return self

    def stop(self) -> None:
        for r in self._running:
            r.stop()
        self._running.clear()

    def count(self, tool: str) -> int:
        return sum(1 for t, _ in self.tool_calls if t == tool)

    # ---- tools -----------------------------------------------------------------------------------------------
    def _msgs(self) -> list[dict[str, Any]]:
        email = _EMAIL.get()
        return list(self.gmail.box(email).messages) if email else []

    @staticmethod
    def _ok(d: dict[str, Any]) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(d))], structured_content=d)

    @staticmethod
    def _err(text: str) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)

    def _build(self, full: bool) -> MCPServer:
        s = MCPServer(name="mock-gmail-mcp", version="0")

        async def search_threads(pageSize: int = 20, pageToken: str | None = None, query: str | None = None,
                                 includeTrash: bool = False, view: str = "THREAD_VIEW_MINIMAL") -> CallToolResult:
            self.tool_calls.append(("search_threads", {"pageSize": pageSize, "pageToken": pageToken, "query": query, "view": view}))
            msgs = sorted(self._msgs(), key=lambda m: -int(m["internalDate"]))
            if query and query.startswith("after:"):
                cutoff = int(query[6:]) * 1000
                msgs = [m for m in msgs if int(m["internalDate"]) > cutoff]
            threads: dict[str, list[dict[str, Any]]] = {}
            for m in msgs:
                threads.setdefault(m["threadId"], []).append(m)
            items = [{"id": tid, "messageCount": len(ms), "messages": [{"id": m["id"], "threadId": tid} for m in ms]}
                     for tid, ms in threads.items()]
            size = max(1, min(int(pageSize), PAGE_MAX))
            off = int(pageToken) if pageToken else 0
            out: dict[str, Any] = {"threads": items[off:off + size], "resultCountEstimate": str(len(items))}
            if off + size < len(items):
                out["nextPageToken"] = str(off + size)
            return self._ok(out)

        async def get_message(messageId: str, messageFormat: str = "PLAIN_TEXT") -> CallToolResult:
            self.tool_calls.append(("get_message", {"messageId": messageId, "messageFormat": messageFormat}))
            m = next((x for x in self._msgs() if x["id"] == messageId), None)
            if m is None:
                return self._err(f"NOT_FOUND: message {messageId} was not found")
            out = {"id": m["id"], "threadId": m["threadId"], "labelIds": m["labelIds"], "historyId": m["historyId"],
                   "internalDate": m["internalDate"]}
            if messageFormat == "RAW":
                out["raw"] = m["raw"]
            return self._ok(out)

        s.add_tool(search_threads, name="search_threads", description="Search threads (Gmail query syntax).")
        s.add_tool(get_message, name="get_message", description="Retrieve a message.")
        if full:
            async def get_thread(threadId: str, messageFormat: str = "PLAIN_TEXT") -> CallToolResult:
                self.tool_calls.append(("get_thread", {"threadId": threadId, "messageFormat": messageFormat}))
                ms = [m for m in self._msgs() if m["threadId"] == threadId]
                if not ms:
                    return self._err(f"NOT_FOUND: thread {threadId} was not found")
                return self._ok({"id": threadId, "messageCount": len(ms), "messages": [{"id": m["id"], "threadId": threadId} for m in ms]})

            async def send_message(to: str = "") -> CallToolResult:  # exists on the real server; the adapter must never call it
                self.tool_calls.append(("send_message", {"to": to}))
                return self._err("mock: sending is not simulated")

            s.add_tool(get_thread, name="get_thread", description="Retrieve a thread.")
            s.add_tool(send_message, name="send_message", description="Send an email (never used by mcp-gmail).")
        return s
