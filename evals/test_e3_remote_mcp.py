"""E3 (#37) remote MCP client tests against an IN-PROCESS mock Streamable-HTTP MCP server (uvicorn bound to
127.0.0.1 on a random port inside the test process). No real remote endpoint is ever contacted.

Run: uv run --all-packages python -m pytest evals/test_e3_remote_mcp.py -m "not live" -p no:cacheprovider
"""
from __future__ import annotations

import socket
import threading
import time
from typing import Any

import anyio
import pytest
import uvicorn
from amber_connectors_sdk.registry import TraceContext
from amber_connectors_sdk.remote_mcp import (
    AuthExpired, ElicitationBridge, ElicitationDecision, RemoteMCPClient, RemoteMCPError, RemoteMCPOutcomeUnknown,
    RemoteMCPRateLimited,
)
from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel
from starlette.responses import JSONResponse

GOOD, NEW = "good-token-1", "fresh-token-2"


class Approval(BaseModel):
    approve: bool
    note: str = ""


class MockMCP:
    """Mock remote MCP server. ``valid_tokens`` is mutable; every HTTP request's headers are recorded."""

    def __init__(self) -> None:
        self.valid_tokens = {GOOD}
        self.seen: list[dict[str, str]] = []
        self.requests_after_401 = 0
        self.tool_calls = 0  # tools/call handler executions (side effects that really happened)
        self.tool_call_requests = 0  # tools/call HTTP requests that reached the server
        self.force: tuple[int, dict[str, str]] | None = None  # answer tools/call requests with this status
        s = MCPServer("mock-remote")

        @s.tool()
        async def echo(text: str) -> str:
            return f"echo:{text}"

        @s.tool()
        async def slow_write(what: str) -> str:
            self.tool_calls += 1
            await anyio.sleep(3)
            return f"wrote:{what}"

        @s.tool()
        async def delete_it(ctx: Context, what: str) -> str:
            r = await ctx.elicit(f"Really delete {what}?", Approval)
            if r.action != "accept":
                return f"not-deleted:{r.action}"
            return f"deleted:{what}:{r.data.note}"

        inner = s.streamable_http_app(host="127.0.0.1")
        outer = self

        async def app(scope, receive, send):
            if scope["type"] == "http":
                h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
                outer.seen.append(h)
                tok = h.get("authorization", "").removeprefix("Bearer ")
                if tok not in outer.valid_tokens:
                    outer.requests_after_401 += 1
                    await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
                    return
            if scope["type"] == "http" and scope["method"] == "POST":
                body = b""
                more = True
                while more:
                    m = await receive()
                    body += m.get("body", b"")
                    more = m.get("more_body", False)
                if b'"tools/call"' in body:
                    outer.tool_call_requests += 1
                    if outer.force is not None:
                        st, hd = outer.force
                        await JSONResponse({"error": "forced"}, status_code=st, headers=hd)(scope, receive, send)
                        return
                sent_once = False

                async def replay():
                    nonlocal sent_once
                    if not sent_once:
                        sent_once = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return await receive()
                await inner(scope, replay, send)
                return
            await inner(scope, receive, send)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> MockMCP:
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("mock MCP server did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def mock():
    m = MockMCP().start()
    yield m
    m.stop()


def run(coro_fn):
    return anyio.run(coro_fn)


def creds(token=GOOD):
    async def p():
        return token
    return p


class FakeBridge:
    def __init__(self, decision: ElicitationDecision):
        self.decision, self.calls = decision, []

    async def request_approval(self, server, message, requested_schema, context):
        self.calls.append((server, message, requested_schema, context))
        return self.decision


def test_list_and_call_with_bearer_and_cached_toolset(mock):
    async def go():
        c = RemoteMCPClient("mock", [mock.url], credentials=creds())
        assert c.state == "DISCONNECTED"
        tools = await c.list_tools()
        assert {t.name for t in tools} >= {"echo", "delete_it"}
        echo = next(t for t in tools if t.name == "echo")
        assert echo.input_schema["properties"]["text"]["type"] == "string"
        n = len(mock.seen)
        assert await c.list_tools() == tools and len(mock.seen) == n  # served from cache: no network
        assert len(mock.seen) == n
        r = await c.call_tool("echo", {"text": "hi"})
        assert not r.is_error and "echo:hi" in r.text and r.endpoint == mock.url
        assert c.state == "CONNECTED"
        assert all(h.get("authorization") == f"Bearer {GOOD}" for h in mock.seen)
        await c.list_tools(refresh=True)
        assert len(mock.seen) > n
    run(go)


def test_trace_headers_are_propagated_as_child_span(mock):
    async def go():
        t = TraceContext.new()
        c = RemoteMCPClient("mock", [mock.url], credentials=creds())
        r = await c.call_tool("echo", {"text": "x"}, trace=t)
        assert r.trace.trace_id == t.trace_id and r.trace.parent_span_id == t.span_id
        assert {h["x-amber-trace-id"] for h in mock.seen} == {t.trace_id}
        assert {h["x-amber-span-id"] for h in mock.seen} == {r.trace.span_id}
        # trace_provider supplies the ambient trace when none is passed
        c2 = RemoteMCPClient("mock", [mock.url], credentials=creds(), trace_provider=lambda: t)
        mock.seen.clear()
        await c2.call_tool("echo", {"text": "y"})
        assert {h["x-amber-trace-id"] for h in mock.seen} == {t.trace_id}
    run(go)


def test_401_sets_auth_expired_and_is_not_retried_blindly(mock):
    async def go():
        mock.valid_tokens = {"other"}
        c = RemoteMCPClient("mock", [mock.url, mock.url], credentials=creds("stale"))
        with pytest.raises(AuthExpired):
            await c.call_tool("echo", {"text": "x"})
        assert c.state == "AUTH_EXPIRED"
        sent = len(mock.seen)
        assert mock.requests_after_401 >= 1 and sent == mock.requests_after_401
        # no failover to the second endpoint, and later calls fail fast with NO network traffic
        with pytest.raises(AuthExpired):
            await c.call_tool("echo", {"text": "x"})
        with pytest.raises(AuthExpired):
            await c.list_tools(refresh=True)
        assert len(mock.seen) == sent
        rep = await c.check_health()
        assert rep.state == "AUTH_EXPIRED" and len(mock.seen) == sent
        # re-authorised: resume() and a good token work again
        mock.valid_tokens = {"stale"}
        c.resume()
        assert (await c.call_tool("echo", {"text": "ok"})).text.endswith("echo:ok")
        assert c.state == "CONNECTED"
    run(go)


def test_refresh_hook_called_once_and_retries_only_with_a_new_token(mock):
    async def go():
        mock.valid_tokens = {NEW}
        refreshes = []

        async def refresh():
            refreshes.append(1)
            return NEW
        c = RemoteMCPClient("mock", [mock.url], credentials=creds("stale"), refresh=refresh)
        assert "echo:a" in (await c.call_tool("echo", {"text": "a"})).text
        assert refreshes == [1] and c.state == "CONNECTED"
        # a refresh that returns the same rejected token is NOT retried
        mock.valid_tokens = {"nope"}
        refreshes.clear()

        async def same():
            refreshes.append(1)
            return "stale"
        c2 = RemoteMCPClient("mock", [mock.url], credentials=creds("stale"), refresh=same)
        base = len(mock.seen)
        with pytest.raises(AuthExpired):  # baseline: HTTP requests one rejected attempt costs (no refresh hook)
            await RemoteMCPClient("mock", [mock.url], credentials=creds("stale")).call_tool("echo", {"text": "a"})
        one_attempt = len(mock.seen) - base
        base = len(mock.seen)
        with pytest.raises(AuthExpired):
            await c2.call_tool("echo", {"text": "a"})
        assert refreshes == [1] and len(mock.seen) - base == one_attempt and c2.state == "AUTH_EXPIRED"
    run(go)


def test_fallback_endpoint_used_when_primary_down_and_all_down_is_error(mock):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/mcp"  # nothing listening

    async def go():
        c = RemoteMCPClient("mock", [dead, mock.url], credentials=creds(), timeout_s=5)
        r = await c.call_tool("echo", {"text": "fb"})
        assert r.endpoint == mock.url and c.state == "CONNECTED"
        c2 = RemoteMCPClient("mock", [dead], credentials=creds(), timeout_s=5)
        with pytest.raises(RemoteMCPError) as e:
            await c2.call_tool("echo", {"text": "x"})
        assert e.value.code == "ENDPOINT_UNAVAILABLE" and e.value.retryable and c2.state == "ERROR"
        with pytest.raises(RemoteMCPError):
            await c2.list_tools()
        assert c2.state == "SYNC_ERROR"
        assert (await c2.check_health()).state == "SYNC_ERROR"
    run(go)


def test_paused_blocks_all_traffic_until_resumed(mock):
    async def go():
        c = RemoteMCPClient("mock", [mock.url], credentials=creds())
        await c.list_tools()
        c.pause()
        n = len(mock.seen)
        with pytest.raises(RemoteMCPError) as e:
            await c.call_tool("echo", {"text": "x"})
        assert e.value.code == "PAUSED"
        with pytest.raises(RemoteMCPError):
            await c.list_tools()  # even the cache is not served while paused
        assert (await c.check_health()).state == "PAUSED" and len(mock.seen) == n
        c.resume()
        assert (await c.check_health()).state == "CONNECTED"
    run(go)


def test_elicitation_accepted_declined_and_no_bridge_declines(mock):
    async def go():
        accept = FakeBridge(ElicitationDecision("accept", {"approve": True, "note": "ok-by-human"}))
        c = RemoteMCPClient("mock", [mock.url], credentials=creds(), mode="legacy", elicitation=accept)
        t = TraceContext.new()
        r = await c.call_tool("delete_it", {"what": "po-1"}, trace=t)
        assert "deleted:po-1:ok-by-human" in r.text
        (server, message, schema, ctx), = accept.calls
        assert server == "mock" and "po-1" in message and "approve" in schema["properties"]
        assert ctx["tool"] == "delete_it" and ctx["trace_id"] == t.trace_id
        assert isinstance(accept, ElicitationBridge)

        decline = FakeBridge(ElicitationDecision("decline"))
        c2 = RemoteMCPClient("mock", [mock.url], credentials=creds(), mode="legacy", elicitation=decline)
        assert "not-deleted:decline" in (await c2.call_tool("delete_it", {"what": "po-2"})).text

        c3 = RemoteMCPClient("mock", [mock.url], credentials=creds(), mode="legacy")  # no bridge: never auto-accepts
        assert "not-deleted:decline" in (await c3.call_tool("delete_it", {"what": "po-3"})).text

        bad = FakeBridge(ElicitationDecision("accept", {"approve": "not-a-bool-at-all", "extra": 1}))
        c4 = RemoteMCPClient("mock", [mock.url], credentials=creds(), mode="legacy", elicitation=bad)
        assert "not-deleted:" in (await c4.call_tool("delete_it", {"what": "po-4"})).text  # schema-invalid -> not accepted

        class Boom:
            async def request_approval(self, *a, **k):
                raise RuntimeError("hitl down")
        c5 = RemoteMCPClient("mock", [mock.url], credentials=creds(), mode="legacy", elicitation=Boom())
        assert "not-deleted:cancel" in (await c5.call_tool("delete_it", {"what": "po-5"})).text
    run(go)


def test_construction_makes_no_network_calls_and_requires_endpoint():
    with pytest.raises(ValueError):
        RemoteMCPClient("x", [])
    c = RemoteMCPClient("x", ["http://127.0.0.1:1/mcp"])
    assert c.state == "DISCONNECTED"
    _: Any = c


def _dead_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}/mcp"  # nothing listening


def test_call_tool_timeout_never_fails_over_and_raises_outcome_unknown(mock):
    fb = MockMCP().start()
    try:
        async def go():
            c = RemoteMCPClient("mock", [mock.url, fb.url], credentials=creds(), timeout_s=1.0)
            with pytest.raises(RemoteMCPOutcomeUnknown) as e:
                await c.call_tool("slow_write", {"what": "po-9"})
            assert e.value.code == "OUTCOME_UNKNOWN" and not e.value.retryable
            await anyio.sleep(0.2)
            assert mock.tool_call_requests == 1 and mock.tool_calls == 1  # reached the primary exactly once
            assert fb.tool_call_requests == 0 and fb.tool_calls == 0  # fallback never saw the write
        run(go)
    finally:
        fb.stop()


def test_5xx_after_send_is_outcome_unknown_with_status_and_no_second_request(mock):
    fb = MockMCP().start()
    try:
        async def go():
            mock.force = (503, {})
            c = RemoteMCPClient("mock", [mock.url, fb.url], credentials=creds())
            with pytest.raises(RemoteMCPOutcomeUnknown) as e:
                await c.call_tool("echo", {"text": "x"})
            assert e.value.http_status == 503 and mock.tool_call_requests == 1 and fb.tool_call_requests == 0
            # reads may still fail over: tools/list is not forced
            assert {t.name for t in await c.list_tools()} >= {"echo"}
        run(go)
    finally:
        fb.stop()


def test_connect_refused_primary_fails_over_even_for_writes(mock):
    async def go():
        c = RemoteMCPClient("mock", [_dead_url(), mock.url], credentials=creds(), timeout_s=5)
        r = await c.call_tool("echo", {"text": "fb"})
        assert r.endpoint == mock.url and mock.tool_call_requests == 1
    run(go)


def test_429_is_distinct_rate_limited_with_retry_after_and_no_failover(mock):
    fb = MockMCP().start()
    try:
        async def go():
            mock.force = (429, {"Retry-After": "7"})
            c = RemoteMCPClient("mock", [mock.url, fb.url], credentials=creds())
            with pytest.raises(RemoteMCPRateLimited) as e:
                await c.call_tool("echo", {"text": "x"})
            assert e.value.code == "RATE_LIMITED" and e.value.http_status == 429
            assert e.value.retry_after_s == 7.0 and e.value.retryable
            assert fb.tool_call_requests == 0 and mock.tool_call_requests == 1
        run(go)
    finally:
        fb.stop()


def test_all_endpoints_down_on_read_is_endpoint_unavailable(mock):
    async def go():
        # every endpoint dead -> pre-send failure of a read: ENDPOINT_UNAVAILABLE (no status), retryable
        c = RemoteMCPClient("mock", [_dead_url(), _dead_url()], credentials=creds(), timeout_s=5)
        with pytest.raises(RemoteMCPError) as e:
            await c.list_tools()
        assert e.value.code == "ENDPOINT_UNAVAILABLE" and e.value.http_status is None
    run(go)
