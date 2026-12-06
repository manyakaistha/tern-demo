"""Reusable client for REMOTE MCP servers over Streamable HTTP (E3 / #37; shared by Gmail, #39, #43).

Small surface::

    client = RemoteMCPClient("gmail", ["https://primary/mcp", "https://fallback/mcp"],
                             credentials=my_provider, refresh=my_refresh, elicitation=my_bridge)
    tools  = await client.list_tools()                 # cached discovered toolset
    result = await client.call_tool("search", {...}, trace=trace)
    report = await client.check_health()               # CONNECTED / AUTH_EXPIRED / SYNC_ERROR / ERROR / PAUSED

Design rules
* One short-lived MCP session per operation (no connection lifecycle for callers to leak); the discovered toolset is cached.
* Auth: ``credentials`` is an injected async callable returning the bearer token (or ``None``); the SDK never stores
  or logs it. A 401/403-on-auth from the endpoint sets health ``AUTH_EXPIRED``. It is never retried blindly: the
  optional ``refresh`` hook is called AT MOST ONCE per operation and the call is retried only if it returns a token
  different from the one that was rejected. Otherwise the state stays ``AUTH_EXPIRED`` and later calls fail fast
  (``AuthExpired``) until ``resume()``/a successful refresh, so a dead token is not hammered at the provider.
* Endpoints: primary then fallbacks, tried in order on TRANSPORT failures only (connect error, timeout, 5xx). Auth failures
  and tool-level errors (``is_error``) are not failed over.
* Trace: every request carries ``x-amber-trace-id``/``x-amber-span-id`` (child of the caller's trace, or of
  ``trace_provider()`` such as ``amber_specialist_common.interop.current_trace``).
* Elicitation (MCP form mode) never auto-accepts: with no :class:`ElicitationBridge` the client answers ``decline``;
  URL-mode elicitation is always declined; a bridge error or an answer that fails the requested schema is
  ``cancel``/``decline``. This module must not import ``amber_harness``; the harness supplies a bridge adapter.
* No network happens at import or construction time.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import anyio
import httpx2
from jsonschema import Draft202012Validator
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import ElicitRequestFormParams, ElicitResult

from .registry import TraceContext, log_event

log = logging.getLogger("amber.remote_mcp")

HealthState = Literal["DISCONNECTED", "CONNECTED", "AUTH_EXPIRED", "SYNC_ERROR", "ERROR", "PAUSED"]
CredentialProvider = Callable[[], Awaitable[str | None]]
RefreshHook = Callable[[], Awaitable[str | None]]


class RemoteMCPError(Exception):
    """``http_status`` / ``retry_after_s`` carry what the endpoint answered (e.g. 429 + Retry-After, 503) when known."""

    def __init__(self, code: str, message: str, retryable: bool = False, *, http_status: int | None = None,
                 retry_after_s: float | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable
        self.http_status, self.retry_after_s = http_status, retry_after_s


class RemoteMCPRateLimited(RemoteMCPError):
    """HTTP 429. The request was refused, but a caller must still retry a write with the SAME idempotency key."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__("RATE_LIMITED", message, True, http_status=429, retry_after_s=retry_after_s)


class RemoteMCPOutcomeUnknown(RemoteMCPError):
    """A ``tools/call`` request may have reached the server (timeout, read error, 5xx after send) and the result
    was not observed. NEVER resent or failed over by this client; callers must mark UNKNOWN_OUTCOME and
    reconcile (lookup by idempotency key) before any retry."""

    def __init__(self, message: str, http_status: int | None = None):
        super().__init__("OUTCOME_UNKNOWN", message, False, http_status=http_status)


class AuthExpired(RemoteMCPError):
    def __init__(self, message: str = "remote MCP credential rejected (401)"):
        super().__init__("AUTH_EXPIRED", message)


# ----------------------------------------------------------------------------------------- elicitation bridge
@dataclass(frozen=True)
class ElicitationDecision:
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] | None = None


@runtime_checkable
class ElicitationBridge(Protocol):
    """Adapter contract for routing a remote server's form elicitation to Amber HITL approval.

    ``context`` is ``{"tool": <tool being called or None>, "trace_id": <str>}``. Implementations MUST obtain an
    explicit human decision (e.g. create an Amber approval and wait for ``resolve_hitl_approval``) and return
    ``accept`` only on that approval; returning ``accept`` without one is a security bug.
    """

    async def request_approval(self, server: str, message: str, requested_schema: dict[str, Any],
                               context: dict[str, Any]) -> ElicitationDecision: ...


# ----------------------------------------------------------------------------------------- results
@dataclass(frozen=True)
class RemoteTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    read_only: bool | None = None  # from the server's UNTRUSTED annotations; do not use as a security decision


@dataclass(frozen=True)
class RemoteCallResult:
    is_error: bool
    structured: dict[str, Any] | None
    text: str
    endpoint: str
    trace: TraceContext


@dataclass(frozen=True)
class HealthReport:
    state: HealthState
    endpoint: str | None
    detail: str
    at: float


# ----------------------------------------------------------------------------------------- client
def _retry_after(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None  # HTTP-date form not interpreted


def _is_auth_failure(exc: BaseException) -> bool:
    seen: list[BaseException] = [exc]
    while seen:
        e = seen.pop()
        resp = getattr(e, "response", None)
        if getattr(resp, "status_code", None) in (401,):
            return True
        if " 401" in str(e) or "Unauthorized" in str(e) or "(401)" in str(e):
            return True
        seen += list(getattr(e, "exceptions", ()) or ())
        if e.__cause__ is not None:
            seen.append(e.__cause__)
    return False


class RemoteMCPClient:
    def __init__(self, name: str, endpoints: Sequence[str], *, credentials: CredentialProvider | None = None,
                 refresh: RefreshHook | None = None, elicitation: ElicitationBridge | None = None,
                 timeout_s: float = 30.0, tools_ttl_s: float = 300.0,
                 trace_provider: Callable[[], TraceContext | None] | None = None,
                 extra_headers: dict[str, str] | None = None, mode: str = "auto", clock: Callable[[], float] = time.monotonic) -> None:
        if not endpoints:
            raise ValueError("at least one endpoint is required")
        self.name, self.endpoints = name, list(endpoints)
        self._credentials, self._refresh, self._bridge = credentials, refresh, elicitation
        self._timeout, self._ttl, self._trace_provider = timeout_s, tools_ttl_s, trace_provider
        self._extra, self._clock, self._mode = dict(extra_headers or {}), clock, mode
        self._tools: list[RemoteTool] | None = None
        self._tools_at = 0.0
        self._state: HealthState = "DISCONNECTED"
        self._detail, self._endpoint = "not contacted", None
        self._paused = False

    # -- state
    @property
    def state(self) -> HealthState:
        return "PAUSED" if self._paused else self._state

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        """Clear PAUSED and AUTH_EXPIRED so the next operation may try again (e.g. after the user re-authorised)."""
        self._paused = False
        if self._state == "AUTH_EXPIRED":
            self._state, self._detail = "DISCONNECTED", "resumed; not contacted"

    def _set(self, state: HealthState, detail: str, endpoint: str | None = None) -> None:
        self._state, self._detail = state, detail
        self._endpoint = endpoint or self._endpoint

    def _guard(self) -> None:
        if self._paused:
            raise RemoteMCPError("PAUSED", f"{self.name}: client paused")
        if self._state == "AUTH_EXPIRED":
            raise AuthExpired(f"{self.name}: credential expired; refresh or resume() first")

    # -- plumbing
    def _trace(self, trace: TraceContext | None) -> TraceContext:
        base = trace or (self._trace_provider() if self._trace_provider else None)
        return base.child() if base else TraceContext.new()

    def _callback(self, context: dict[str, Any]):
        async def on_elicit(_ctx: Any, params: Any) -> ElicitResult:
            if not isinstance(params, ElicitRequestFormParams) or self._bridge is None:
                return ElicitResult(action="decline")  # URL mode, or nobody to ask: never auto-accept
            try:
                d = await self._bridge.request_approval(self.name, params.message, dict(params.requested_schema), context)
            except Exception:
                log.exception("elicitation bridge failed")
                return ElicitResult(action="cancel")
            if d.action != "accept":
                return ElicitResult(action=d.action if d.action in ("decline", "cancel") else "decline")
            content = d.content or {}
            if list(Draft202012Validator(params.requested_schema).iter_errors(content)):
                log.warning("elicitation answer failed requested schema; declining")
                return ElicitResult(action="decline")
            return ElicitResult(action="accept", content=content)
        return on_elicit

    async def _with_session(self, op: Callable[[Client, str, Callable[[], None]], Awaitable[Any]], trace: TraceContext,
                            context: dict[str, Any], *, mutating: bool = False) -> Any:
        """Run ``op`` on a fresh session. Failover to the next endpoint happens only when the failure is provably
        before a ``tools/call`` could have left (``op`` calls ``mark_sent()`` immediately before sending it) or for
        non-mutating ops. After mark_sent(): 429 -> RemoteMCPRateLimited; anything else -> RemoteMCPOutcomeUnknown,
        never a resend. Handles the single permitted refresh-and-retry on 401."""
        self._guard()
        token = await self._credentials() if self._credentials else None
        refreshed = False
        while True:
            last: BaseException | None = None
            last_status: int | None = None
            auth_failed = False
            for url in self.endpoints:
                headers = {**self._extra, **trace.to_headers()}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                statuses: list[int] = []
                retry_hdrs: list[str | None] = []
                sent = [False]

                async def note(resp: httpx2.Response, _s: list[int] = statuses, _r: list[str | None] = retry_hdrs) -> None:
                    _s.append(resp.status_code)  # the mcp SDK folds HTTP errors into a generic MCPError; keep the status
                    _r.append(resp.headers.get("retry-after"))

                def mark_sent(_f: list[bool] = sent) -> None:
                    _f[0] = True
                try:
                    async with httpx2.AsyncClient(headers=headers, timeout=self._timeout,
                                                  event_hooks={"response": [note]}) as http:
                        with anyio.fail_after(self._timeout):
                            async with Client(streamable_http_client(url, http_client=http), cache=None, mode=self._mode,
                                              read_timeout_seconds=self._timeout,
                                              elicitation_callback=self._callback(context)) as c:
                                out = await op(c, url, mark_sent)
                    self._set("CONNECTED", "ok", url)
                    return out
                except BaseException as e:  # noqa: BLE001 - classified below, cancellation re-raised
                    if isinstance(e, anyio.get_cancelled_exc_class()):
                        raise
                    if 401 in statuses or _is_auth_failure(e):
                        auth_failed = True
                        break  # do not fail over: the same credential is wrong everywhere
                    bad = [(st, ra) for st, ra in zip(statuses, retry_hdrs, strict=True) if st >= 400]
                    status, ra = bad[-1] if bad else (None, None)
                    if status == 429:
                        self._set("ERROR", "429 rate limited", url)
                        raise RemoteMCPRateLimited(f"{self.name}: rate limited (429)", _retry_after(ra)) from e
                    if mutating and sent[0]:
                        self._set("ERROR", "tools/call outcome unknown", url)
                        raise RemoteMCPOutcomeUnknown(
                            f"{self.name}: tools/call may have been delivered; outcome unknown ({type(e).__name__})",
                            status) from e
                    last, last_status = e, status
                    log_event("remote_mcp.endpoint_failed", trace, server=self.name, endpoint=url, error=type(e).__name__)
            if auth_failed:
                if self._refresh is not None and not refreshed:
                    refreshed = True
                    new = await self._refresh()
                    if new and new != token:
                        token = new
                        continue
                self._set("AUTH_EXPIRED", "401 from remote MCP endpoint")
                raise AuthExpired()
            self._set("ERROR", f"all endpoints failed: {type(last).__name__}")
            raise RemoteMCPError("ENDPOINT_UNAVAILABLE", f"{self.name}: all {len(self.endpoints)} endpoint(s) failed "
                                 f"({type(last).__name__})", retryable=True, http_status=last_status) from last

    # -- public API
    async def list_tools(self, *, refresh: bool = False, trace: TraceContext | None = None) -> list[RemoteTool]:
        if (not refresh and self._tools is not None and self._clock() - self._tools_at < self._ttl
                and not self._paused):
            return list(self._tools)
        t = self._trace(trace)

        async def op(c: Client, _url: str, _mark: Callable[[], None]) -> list[RemoteTool]:
            out: list[RemoteTool] = []
            cursor = None
            while True:
                page = await c.list_tools(cursor=cursor)
                for x in page.tools:
                    ann = getattr(x, "annotations", None)
                    out.append(RemoteTool(x.name, x.description or "", dict(x.input_schema),
                                          dict(x.output_schema) if getattr(x, "output_schema", None) else None,
                                          getattr(ann, "read_only_hint", None)))
                cursor = getattr(page, "next_cursor", None)
                if not cursor:
                    return out
        try:
            tools = await self._with_session(op, t, {"tool": None, "trace_id": t.trace_id})
        except RemoteMCPError as e:
            if e.code == "ENDPOINT_UNAVAILABLE":
                self._set("SYNC_ERROR", "tools/list failed on every endpoint")
            raise
        self._tools, self._tools_at = tools, self._clock()
        return list(tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *,
                        trace: TraceContext | None = None) -> RemoteCallResult:
        t = self._trace(trace)

        async def op(c: Client, url: str, mark_sent: Callable[[], None]) -> RemoteCallResult:
            mark_sent()  # from here the request may have left: no failover, no resend
            r = await c.call_tool(name, arguments or {})
            text = "".join(getattr(b, "text", "") for b in r.content)
            return RemoteCallResult(bool(r.is_error), r.structured_content, text, url, t)
        return await self._with_session(op, t, {"tool": name, "trace_id": t.trace_id}, mutating=True)

    async def check_health(self, *, trace: TraceContext | None = None) -> HealthReport:
        """Probe (initialize + tools/list). PAUSED and AUTH_EXPIRED report without touching the network."""
        if not self._paused and self._state != "AUTH_EXPIRED":
            try:
                await self.list_tools(refresh=True, trace=trace)
            except RemoteMCPError:
                pass
        return HealthReport(self.state, self._endpoint, self._detail, self._clock())
