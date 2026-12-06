"""Inbound auth + trace propagation for specialist MCP servers (E3, features 57/58).

``ScopedServiceAuth`` is an ASGI middleware a specialist (or amberd) can wrap around its Streamable-HTTP app:

* every request must carry a valid scoped service token (401 ``UNAUTHENTICATED`` otherwise);
* a JSON-RPC ``tools/call`` additionally needs the scope ``CAPABILITY_CATALOG`` demands for that tool; a tool
  that is not in the catalog is refused (403 ``INSUFFICIENT_SCOPE``) rather than allowed by default;
* a declared ``amber-mcp-protocol`` other than ``amber.mcp.v1`` is refused (400 ``UNSUPPORTED_PROTOCOL``);
* the caller's ``x-amber-trace-id`` is continued as a child span, bound to a context variable (see
  :func:`current_trace`) for the duration of the request and echoed on the response; one structured log line
  per request carries ``trace_id``/``span_id``.

It is opt-in wiring: existing specialist servers are unchanged and keep working without it.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from amber_connectors_sdk.protocols import CAPABILITY_CATALOG, PROTOCOL_HEADER, PROTOCOL_VERSION
from amber_connectors_sdk.registry import (
    TRACE_HEADER, InteropError, ServiceTokenVerifier, TraceContext, lower_headers, log_event,
)
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_current: ContextVar[TraceContext | None] = ContextVar("amber_trace", default=None)


def current_trace() -> TraceContext | None:
    return _current.get()


def bind_trace(trace: TraceContext) -> object:
    return _current.set(trace)


def outbound_trace_headers() -> dict[str, str]:
    """Headers a specialist adds to ITS outbound calls so the trace continues (child span of the current one)."""
    cur = _current.get()
    return (cur.child() if cur else TraceContext.new()).to_headers()


def traced(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Decorator for a specialist ``(tool, args, trace)`` handler: binds the trace for the call's duration."""
    async def wrapper(tool: str, args: dict[str, Any], trace: TraceContext) -> Any:
        token = _current.set(trace)
        try:
            return await fn(tool, args, trace)
        finally:
            _current.reset(token)
    wrapper.__name__ = getattr(fn, "__name__", "traced")
    return wrapper


def _tool_calls(body: bytes) -> list[str] | None:
    """Names of tools/call requests in a JSON-RPC payload; ``None`` if the body is not parseable JSON."""
    try:
        msg = json.loads(body) if body else None
    except ValueError:
        return None
    names: list[str] = []
    for m in (msg if isinstance(msg, list) else [msg]):
        if isinstance(m, dict) and m.get("method") == "tools/call":
            n = (m.get("params") or {}).get("name")
            names.append(n if isinstance(n, str) else "")
    return names


class ScopedServiceAuth:
    def __init__(self, app: ASGIApp, verifier: ServiceTokenVerifier, *, server_name: str, audience: str | None = None) -> None:
        self.app, self.verifier, self.server_name, self.audience = app, verifier, server_name, audience

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        trace = TraceContext.from_headers(headers)
        trace_hdr = {TRACE_HEADER: trace.trace_id}

        async def refuse(err: InteropError, status: int) -> None:
            err.trace = trace
            log_event("interop.inbound_refused", trace, server=self.server_name, code=err.code)
            extra = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
            await JSONResponse({"error": err.to_dict()}, status_code=status, headers={**trace_hdr, **extra})(scope, receive, send)

        proto = lower_headers(headers).get(PROTOCOL_HEADER)
        try:
            principal = self.verifier.authenticate(headers, audience=self.audience)
        except InteropError as e:
            await refuse(e, 401)
            return
        if proto is not None and proto != PROTOCOL_VERSION:
            await refuse(InteropError("UNSUPPORTED_PROTOCOL", f"server speaks {PROTOCOL_VERSION}"), 400)
            return

        body = b""
        if scope["method"] == "POST":
            more = True
            while more:
                msg = await receive()
                body += msg.get("body", b"")
                more = msg.get("more_body", False)
            names = _tool_calls(body)
            if names is None:
                await refuse(InteropError("INVALID_INPUT", "unparseable JSON-RPC body"), 400)
                return
            for name in names:
                cap = CAPABILITY_CATALOG.get((self.server_name, name))
                if cap is None:
                    await refuse(InteropError("INSUFFICIENT_SCOPE", f"tool {name!r} has no declared capability (fail closed)"), 403)
                    return
                if cap.required_permission not in principal.scopes:
                    await refuse(InteropError("INSUFFICIENT_SCOPE", f"token lacks required scope {cap.required_permission!r}"), 403)
                    return
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if scope["method"] == "POST" and not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def send_traced(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (TRACE_HEADER.encode(), trace.trace_id.encode())]}
            await send(message)

        token = _current.set(trace)
        log_event("interop.inbound_ok", trace, server=self.server_name, principal=principal.name)
        try:
            await self.app(scope, replay, send_traced)
        finally:
            _current.reset(token)
