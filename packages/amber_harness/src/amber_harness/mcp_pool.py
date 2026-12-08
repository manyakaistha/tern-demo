"""Pooled Streamable HTTP sessions with contract pinning and failure isolation."""
from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass, field
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.validate import registry, validate_boundary
from mcp import Client
from mcp_types import RequestParamsMeta

from amber_harness.core import EngineError
from amber_harness.events import canonical, sha256_hex


class ContractMismatch(RuntimeError):
    """A server advertises a tool schema that differs from the frozen contract."""


# Contract tools a server may leave unadvertised (feature-flagged). Anything it DOES advertise must still match the
# contract exactly, and calling one it did not advertise is refused. E6 (#40): mcp-erp exposes the PO lifecycle only
# with --enable-lifecycle.
OPTIONAL_TOOLS: dict[str, frozenset[str]] = {
    "mcp-erp": frozenset({"issue_po", "record_supplier_ack", "amend_po", "record_delivery", "resolve_po_exception",
                          "get_po"}),
}


@dataclass
class McpEndpoint:
    server: str
    url: str
    timeout_s: float = 120.0
    max_concurrency: int = 4
    failure_threshold: int = 3
    breaker_seconds: float = 30.0
    bearer_token_env: str | None = field(default=None, repr=False)
    _owner: asyncio.Task | None = field(default=None, init=False, repr=False)
    _ready: asyncio.Future | None = field(default=None, init=False, repr=False)
    _failures: int = field(default=0, init=False)
    _open_until: float = field(default=0.0, init=False)
    _half_open: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _gate: asyncio.Semaphore = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if min(self.timeout_s, self.max_concurrency, self.failure_threshold, self.breaker_seconds) <= 0:
            raise ValueError("MCP pool limits must be positive")
        self._gate = asyncio.Semaphore(self.max_concurrency)
        if self.bearer_token_env is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.bearer_token_env):
            raise ValueError("MCP bearer_token_env must name an environment variable")

    @property
    def pinned(self) -> bool:
        ready = self._ready
        return bool(self._owner and not self._owner.done() and ready and ready.done()
                    and not ready.cancelled() and ready.exception() is None)

    @property
    def breaker_open(self) -> bool:
        return time.monotonic() < self._open_until

    @property
    def healthy(self) -> bool:
        return self.pinned and self._failures == 0

    async def _own_session(self, ready: asyncio.Future[tuple[Client, dict[str, str]]]) -> None:
        """Enter and exit the client's AnyIO scopes in this one task."""
        try:
            async with AsyncExitStack() as stack:
                target: Any = self.url
                if self.bearer_token_env:
                    import httpx2
                    from mcp.client.streamable_http import streamable_http_client

                    token = os.environ.get(self.bearer_token_env, "")
                    if not token.strip() or token != token.strip() or "\n" in token or "\r" in token:
                        raise ConnectorUnavailable(f"{self.server} credential is missing or malformed")
                    http = await stack.enter_async_context(httpx2.AsyncClient(
                        headers={"Authorization": f"Bearer {token}"}, timeout=self.timeout_s,
                        follow_redirects=False, trust_env=False))
                    target = streamable_http_client(self.url, http_client=http)
                client = await stack.enter_async_context(Client(target, read_timeout_seconds=self.timeout_s, cache=None))
                try:
                    hashes = await self._pin_client(client)
                except ContractMismatch as exc:
                    ready.set_exception(exc)
                    return
                ready.set_result((client, hashes))
                await asyncio.Future()
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            if not ready.done():
                error = exc if isinstance(exc, ContractMismatch) else ConnectorUnavailable(
                    f"{self.server} connection failed: {exc}")
                ready.set_exception(error)

    async def _pin_client(self, client: Client) -> dict[str, str]:
        want = set(registry()[self.server])
        async with asyncio.timeout(min(10, self.timeout_s)):
            advertised = await client.list_tools()
        tools = {tool.name: tool for tool in advertised.tools}
        required = want - OPTIONAL_TOOLS.get(self.server, frozenset())
        if advertised.next_cursor or len(tools) != len(advertised.tools) or not required <= set(tools) <= want:
            raise ContractMismatch(f"{self.server} advertises {sorted(tools)}, contract has {sorted(want)}")
        hashes = {}
        for name, t in tools.items():
            if t.input_schema != contract_input_schema(self.server, name):
                raise ContractMismatch(f"{self.server}.{name} inputSchema differs from the contract")
            if t.output_schema != contract_output_schema(self.server, name):
                raise ContractMismatch(f"{self.server}.{name} outputSchema differs from the contract")
            hashes[name] = sha256_hex(canonical({"in": t.input_schema, "out": t.output_schema}))
        return hashes


    def _record_failure(self, ready: asyncio.Future) -> None:
        # Only the first failing caller invalidates this generation. Stale
        # callers must not tear down an already-recovered replacement.
        if self._ready is not ready:
            return
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._open_until = time.monotonic() + self.breaker_seconds
        if self._owner is not None:
            self._owner.cancel()
        self._ready = None

    async def _session(self) -> tuple[asyncio.Future, Client, dict[str, str]]:
        remaining = self._open_until - time.monotonic()
        if remaining > 0:
            raise ConnectorUnavailable(f"{self.server} circuit open", retry_after_ms=int(remaining * 1000))
        session_ended = (
            self._owner and self._owner.done() and self._ready and self._ready.done()
            and not self._ready.cancelled() and self._ready.exception() is None
        )
        if self._ready is None or session_ended:
            if self._owner and not self._owner.done():
                await asyncio.gather(self._owner, return_exceptions=True)
                return await self._session()
            ready = asyncio.get_running_loop().create_future()
            self._ready = ready
            self._owner = asyncio.create_task(self._own_session(ready), name=f"mcp:{self.server}")
        ready = self._ready
        try:
            client, hashes = await asyncio.wait_for(asyncio.shield(ready), timeout=min(10, self.timeout_s))
        except (TimeoutError, ConnectorUnavailable, ContractMismatch) as exc:
            self._record_failure(ready)
            if isinstance(exc, TimeoutError):
                raise ConnectorUnavailable(f"{self.server} connection timed out") from exc
            raise
        return ready, client, hashes

    async def pin(self) -> dict[str, str]:
        _, _, hashes = await self._session()
        return hashes

    async def check_health(self) -> bool:
        """Read-only contract probe. Revalidate tools/list and close the breaker after its cooldown."""
        try:
            ready, client, _ = await self._session()
        except (ConnectorUnavailable, ContractMismatch):
            return False
        try:
            # tools/list works in both negotiated protocol modes; ping is legacy-only in the installed SDK.
            await asyncio.wait_for(self._pin_client(client), min(3.0, self.timeout_s))
        except Exception:
            self._record_failure(ready)
            return False
        if self._ready is ready:
            self._failures = 0
            self._open_until = 0.0
        return self.healthy

    async def call(self, tool: str, args: dict[str, Any], *, parent_span_id: str | None = None) -> dict[str, Any]:
        if tool not in registry()[self.server]:
            raise EngineError("INVALID_INPUT", f"{self.server}.{tool} is not in the contract")
        recovery = self._half_open if self._failures >= self.failure_threshold else nullcontext()
        async with self._gate, recovery:
            ready, client, hashes = await self._session()
            if tool not in hashes:
                raise EngineError("INVALID_INPUT", f"{self.server}.{tool} is optional and not enabled on this server")
            try:
                meta = RequestParamsMeta(parent_span_id=parent_span_id) if parent_span_id else None
                reply = await client.call_tool(tool, args, read_timeout_seconds=self.timeout_s, meta=meta)
            except Exception as exc:
                self._record_failure(ready)
                raise ConnectorUnavailable(f"{self.server}.{tool} call failed: {exc}") from exc
            env = reply.structured_content
            if env is None:
                raise EngineError("SCHEMA_VALIDATION_FAILED", f"{self.server}.{tool} returned no structuredContent")
            validate_boundary(self.server, tool, env)
            if env.get("error", {}).get("retryable", False):
                self._record_failure(ready)
            elif self._ready is ready:
                self._failures = 0
                self._open_until = 0.0
            return env

    async def close(self) -> None:
        if self._owner is not None:
            self._owner.cancel()
            await asyncio.gather(self._owner, return_exceptions=True)
        self._owner = None
        self._ready = None
