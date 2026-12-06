"""MCP-first pluggable connector base (E9 / #43, features 59-61 foundation).

A :class:`RemoteConnector` is a ``LedgeredConnector`` (``act``/``lookup``) over a :class:`Transport`. The normal
transport is :class:`McpTransport`, a thin wrapper around E3's ``RemoteMCPClient`` (Streamable HTTP). Rules enforced here:

* **Tenant/project scope**: a connector is bound to one :class:`Scope`; a call that names another scope is refused.
* **Side-effect classification is ours**: only operations declared in the connector's :class:`OpSpec` table can be called,
  with OUR ``side_effect`` class. The remote server's own annotations/tool list never widen it. ``read`` refuses
  anything that is not ``read_only``.
* **Every write is an effect**: it needs a configured :class:`EffectGate` (fail closed when absent). Gates provided:
  :class:`MandateGate` (E1 RBAC + mandates: tenant/project and USD ceiling) and :class:`HarnessReceiptGate`
  (re-validates the dispatch receipt the ledger consumed for this idempotency key; the ledger claims it before ``act``).
* **Idempotency**: a local durable store keyed by ``idempotency_key`` (request-hash bound) returns the original result for
  a duplicate; a remote ``reconcile`` read ("did this key already take effect?") runs before any first send/re-send.
* **Never blind-retry a write**: a transport failure/timeout AFTER a write may have been sent is ``UNKNOWN_OUTCOME``.
  The key is reconciled (read-only lookup); a miss keeps it UNKNOWN until a human calls :meth:`resolve_unknown`. A
  server-declared rate limit (tool error, rejected before any effect) is retried with the SAME key, bounded.
* **Evidence**: every remote call captures request hash, raw response digest and a REDACTED response body.
* **Credentials** come from the injected provider (the E1 vault via :func:`vault_credentials`); they are never stored,
  logged or written to evidence (known token values are redacted from captured text).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import anyio
from amber_connectors_sdk.protocols import ConnectorUnavailable, SideEffect
from amber_connectors_sdk.registry import TraceContext, log_event
from amber_connectors_sdk.remote_mcp import AuthExpired, RemoteMCPError


# ------------------------------------------------------------------------------------------------ errors
class AdapterError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class ScopeViolation(AdapterError):
    def __init__(self, message: str):
        super().__init__("SCOPE_VIOLATION", message)


class GateDenied(AdapterError):
    def __init__(self, message: str):
        super().__init__("GATE_DENIED", message)


class IdempotencyConflict(AdapterError):
    def __init__(self, key: str):
        super().__init__("IDEMPOTENCY_CONFLICT", f"idempotency key {key!r} was already used for a different request")


class UnknownOutcome(ConnectorUnavailable):
    """The write may or may not have happened. The ledger retries with the SAME key; the connector reconciles and never re-sends."""

    outcome = "UNKNOWN_OUTCOME"


class RateLimited(ConnectorUnavailable):
    outcome = "RATE_LIMITED"


# ------------------------------------------------------------------------------------------------ scope, ops
@dataclass(frozen=True)
class Scope:
    tenant_id: str
    project_id: str

    def key(self) -> str:
        return f"{self.tenant_id}/{self.project_id}"


@dataclass(frozen=True)
class OpSpec:
    """One logical operation: OUR classification + the remote tool it maps to."""

    name: str
    remote_tool: str
    side_effect: SideEffect = "read_only"
    reconcile: str | None = None  # logical read-only op answering "did this idempotency key already take effect?"
    permission: str = "update_record"  # E1 Permission value checked by MandateGate for writes
    description: str = ""

    @property
    def is_write(self) -> bool:
        return self.side_effect != "read_only"


def validate_endpoint(url: str, *, allow_loopback: bool = False) -> str:
    """Customer-configured endpoints must be https to a public host (loopback only for in-process test servers)."""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if p.username or p.password or not host:
        raise AdapterError("BAD_ENDPOINT", "endpoint must not embed credentials and needs a host")
    loopback = host == "localhost"
    try:
        ip = ip_address(host)
        loopback = ip.is_loopback
        if not loopback and (ip.is_private or ip.is_link_local or ip.is_reserved):
            raise AdapterError("BAD_ENDPOINT", "endpoint host is a private/link-local address")
    except ValueError:
        pass
    if loopback:
        if not allow_loopback:
            raise AdapterError("BAD_ENDPOINT", "loopback endpoints are only allowed for in-process tests")
        return url
    if p.scheme != "https":
        raise AdapterError("BAD_ENDPOINT", "remote MCP endpoints must use https")
    return url


# ------------------------------------------------------------------------------------------------ transport
@dataclass(frozen=True)
class TransportResult:
    is_error: bool
    structured: dict[str, Any] | None
    text: str
    endpoint: str = ""

    def payload(self) -> Any:
        if self.structured is not None:
            return self.structured
        try:
            return json.loads(self.text)
        except ValueError:
            return {"text": self.text}


class TransportUnavailable(Exception):
    """Transport failed (connect error, 429/503, timeout). For a write the effect may or may not have happened."""


class Transport(Protocol):
    async def tools(self) -> set[str]: ...
    async def call(self, tool: str, args: dict[str, Any], trace: TraceContext | None) -> TransportResult: ...


class McpTransport:
    """Official/hosted remote MCP server through E3's ``RemoteMCPClient``. A write-capable connector needs exactly one
    endpoint: the SDK fails over across endpoints on timeouts, which for a write would be a blind re-send."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def tools(self) -> set[str]:
        try:
            return {t.name for t in await self.client.list_tools()}
        except AuthExpired:
            raise
        except RemoteMCPError as e:
            raise TransportUnavailable(e.code) from e

    async def call(self, tool: str, args: dict[str, Any], trace: TraceContext | None) -> TransportResult:
        try:
            r = await self.client.call_tool(tool, args, trace=trace)
        except AuthExpired:
            raise
        except RemoteMCPError as e:
            raise TransportUnavailable(e.code) from e
        return TransportResult(r.is_error, r.structured, r.text, r.endpoint)


class RestFallback(Protocol):
    """Direct-API fallback interface, used ONLY where a customer's system has no MCP server."""

    async def call(self, op: str, args: dict[str, Any]) -> dict[str, Any]: ...


class RestTransport:
    """Adapts a :class:`RestFallback` to the Transport shape (``remote_tool`` = the REST operation name)."""

    def __init__(self, rest: RestFallback, operations: set[str]) -> None:
        self.rest, self._ops = rest, operations

    async def tools(self) -> set[str]:
        return set(self._ops)

    async def call(self, tool: str, args: dict[str, Any], trace: TraceContext | None) -> TransportResult:
        try:
            out = await self.rest.call(tool, args)
        except (TimeoutError, ConnectionError, OSError) as e:
            raise TransportUnavailable(type(e).__name__) from e
        return TransportResult(False, out, json.dumps(out, default=str), "rest-fallback")


# ------------------------------------------------------------------------------------------------ evidence
SECRET_KEY = re.compile(r'("?(?:access_token|refresh_token|token|password|secret|api_key|authorization)"?\s*[:=]\s*)("[^"]*"|\S+)', re.I)
BEARER = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.I)


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "[REDACTED]")
    return SECRET_KEY.sub(r'\1"[REDACTED]"', BEARER.sub("Bearer [REDACTED]", text))


def sha256_hex(b: bytes | str) -> str:
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    kind: str
    scope: str
    op: str
    idempotency_key: str | None
    request_sha256: str
    response_sha256: str
    redacted_body: str
    trace_id: str | None
    at: float
    extra: dict[str, Any] = field(default_factory=dict)


class EvidenceStore:
    """Raw-source evidence (in memory; ``directory`` also persists one JSON file per record)."""

    def __init__(self, directory: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self.records: list[EvidenceRecord] = []
        self._dir, self._clock = directory, clock
        self._n = 0
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)

    def capture(self, *, kind: str, scope: Scope, op: str, key: str | None, request: Any, response: str,
                trace_id: str | None, secrets: tuple[str, ...] = (), **extra: Any) -> EvidenceRecord:
        self._n += 1
        rec = EvidenceRecord(f"ev_{sha256_hex(canonical([kind, scope.key(), op, key, request, response, self._n]))[:16]}",
                             kind, scope.key(), op, key, sha256_hex(canonical(request)), sha256_hex(response),
                             redact(response, secrets)[:20000], trace_id, self._clock(), dict(extra))
        self.records.append(rec)
        if self._dir is not None:
            (self._dir / f"{rec.evidence_id}.json").write_text(json.dumps(rec.__dict__, default=str), encoding="utf-8")
        return rec


# ------------------------------------------------------------------------------------------------ idempotency store
class IdempotencyStore:
    """Durable per-scope effect state: INFLIGHT -> DONE | UNKNOWN. INFLIGHT found on entry means a crash or cancellation
    mid-write and is treated exactly like UNKNOWN."""

    def __init__(self, path: str = ":memory:", clock: Callable[[], float] = time.time) -> None:
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.execute("CREATE TABLE IF NOT EXISTS effects(scope TEXT, key TEXT, op TEXT, request_hash TEXT, state TEXT,"
                          " result TEXT, at REAL, PRIMARY KEY(scope, key))")
        self._clock = clock

    def get(self, scope: Scope, key: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT op, request_hash, state, result FROM effects WHERE scope=? AND key=?",
                              (scope.key(), key)).fetchone()
        return None if r is None else {"op": r[0], "request_hash": r[1], "state": r[2],
                                       "result": json.loads(r[3]) if r[3] else None}

    def put(self, scope: Scope, key: str, op: str, request_hash: str, state: str, result: dict[str, Any] | None = None) -> None:
        self.conn.execute("INSERT INTO effects VALUES(?,?,?,?,?,?,?) ON CONFLICT(scope,key) DO UPDATE SET state=excluded.state,"
                          " result=excluded.result, at=excluded.at",
                          (scope.key(), key, op, request_hash, state, json.dumps(result) if result is not None else None,
                           self._clock()))

    def delete(self, scope: Scope, key: str) -> None:
        self.conn.execute("DELETE FROM effects WHERE scope=? AND key=?", (scope.key(), key))


# ------------------------------------------------------------------------------------------------ gates
class EffectGate(Protocol):
    async def check(self, *, scope: Scope, op: OpSpec, args: dict[str, Any], idempotency_key: str, mode: str) -> None:
        """Return normally to allow; raise :class:`GateDenied` to refuse."""


class MandateGate:
    """E1 gate: the acting principal must hold the op's permission in the connector's tenant/project and, for money
    effects, a live mandate covering the (cents-exact) amount. ``authorizer`` is ``amberd.identity.mandates.Authorizer``;
    ``action_types`` maps ``OpSpec.permission`` strings to ``amberd.identity.models.Permission`` members."""

    def __init__(self, authorizer: Any, principal: Any, action_types: dict[str, Any], *,
                 amount_of: Callable[[dict[str, Any]], str | None] | None = None) -> None:
        self.authorizer, self.principal, self._types, self._amount = authorizer, principal, action_types, amount_of

    async def check(self, *, scope: Scope, op: OpSpec, args: dict[str, Any], idempotency_key: str, mode: str) -> None:
        from amberd.identity.models import ActionSpec, AuthorizationError  # lazy: amberd is not a hard dependency
        if self.principal.tenant_id != scope.tenant_id:
            raise GateDenied("principal tenant differs from the connector's tenant")
        perm = self._types.get(op.permission)
        if perm is None:
            raise GateDenied(f"no E1 permission mapped for {op.permission!r}")
        amount = self._amount(args) if self._amount else None
        try:
            self.authorizer.authorize_action(self.principal, scope.project_id, ActionSpec(perm, amount_usd=amount))
        except AuthorizationError as e:
            raise GateDenied(f"{e.code}: {e.message}") from e


class HarnessReceiptGate:
    """Re-validates, immediately before the remote call, the dispatch receipt the ledger consumed for this idempotency key
    (a cancel / evidence invalidation that landed after the claim). A key with no consumed receipt is refused."""

    def __init__(self, store: Any) -> None:
        self.store = store  # amber_harness.store.HarnessStore

    async def check(self, *, scope: Scope, op: OpSpec, args: dict[str, Any], idempotency_key: str, mode: str) -> None:
        from amber_harness import receipts  # lazy

        def look(c: sqlite3.Connection) -> str | None:
            row = c.execute("SELECT job_id, node_id FROM idempotency_ledger WHERE idem_key=?", (idempotency_key,)).fetchone()
            if row is None:
                return "no ledger entry for this idempotency key (writes are reachable only through the dispatch ledger)"
            return receipts.authorize(c, job_id=row["job_id"], key=idempotency_key, request_hash="", claim=False,
                                      node_id=row["node_id"])
        reason = await self.store.tx(look)
        if reason:
            raise GateDenied(reason)


class AllOf:
    def __init__(self, *gates: EffectGate) -> None:
        self.gates = gates

    async def check(self, **kw: Any) -> None:
        for g in self.gates:
            await g.check(**kw)


def vault_credentials(vault: Any, scope: Scope, secret_id: str) -> Callable[[], Awaitable[str | None]]:
    """``CredentialProvider`` reading the bearer token from the E1 vault at call time (never cached here)."""
    async def provider() -> str | None:
        return vault.get(scope.tenant_id, scope.project_id, secret_id).decode()
    return provider


# ------------------------------------------------------------------------------------------------ connector
RATE_LIMIT = re.compile(r"\b429\b|rate.?limit|too many requests", re.I)


def args_hash(connector: str, op: str, args: dict[str, Any], mode: str) -> str:
    return sha256_hex(canonical({"connector": connector, "action": op, "args": args, "mode": mode}))


class RemoteConnector:
    def __init__(self, name: str, scope: Scope, transport: Transport, ops: list[OpSpec], *, gate: EffectGate | None = None,
                 evidence: EvidenceStore | None = None, store: IdempotencyStore | None = None, secrets: tuple[str, ...] = (),
                 max_rate_retries: int = 2, read_retries: int = 2,
                 sleep: Callable[[float], Awaitable[None]] = anyio.sleep, endpoints: list[str] | None = None) -> None:
        self.name, self.scope, self.transport = name, scope, transport
        self.ops = {o.name: o for o in ops}
        self.gate, self.evidence, self.store, self._secrets = gate, evidence or EvidenceStore(), store or IdempotencyStore(), secrets
        self._rate_retries, self._read_retries, self._sleep = max_rate_retries, read_retries, sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._checked: set[str] = set()
        client = getattr(transport, "client", None)
        eps = endpoints if endpoints is not None else list(getattr(client, "endpoints", []) or [])
        if any(o.is_write for o in ops) and len(eps) > 1:
            raise ValueError(f"{name}: write-capable connectors must use a single endpoint (no failover re-send)")

    # -- helpers
    def _op(self, name: str) -> OpSpec:
        if name not in self.ops:
            raise AdapterError("UNKNOWN_OPERATION", f"{self.name} has no operation {name!r}")
        return self.ops[name]

    def _check_scope(self, scope: Scope | None) -> None:
        if scope is not None and scope != self.scope:
            raise ScopeViolation(f"{self.name} is bound to {self.scope.key()}, not {scope.key()}")

    async def _ensure_remote_tool(self, op: OpSpec) -> None:
        if op.remote_tool in self._checked:
            return
        if op.remote_tool not in await self.transport.tools():
            raise AdapterError("REMOTE_TOOL_MISSING", f"{self.name}: remote server does not expose {op.remote_tool!r} (schema drift?)")
        self._checked.add(op.remote_tool)

    async def _call(self, op: OpSpec, args: dict[str, Any], key: str | None, trace: TraceContext | None) -> TransportResult:
        await self._ensure_remote_tool(op)
        rargs = self.translate(op, args, key or "", trace) if op.is_write else args
        r = await self.transport.call(op.remote_tool, rargs, trace)
        self.evidence.capture(kind="remote_call", scope=self.scope, op=op.name, key=key,
                              request={"tool": op.remote_tool, "args": rargs}, response=r.text,
                              trace_id=trace.trace_id if trace else None, secrets=self._secrets, is_error=r.is_error)
        return r

    # -- reads
    async def read(self, op_name: str, args: dict[str, Any], *, scope: Scope | None = None,
                   trace: TraceContext | None = None) -> Any:
        self._check_scope(scope)
        op = self._op(op_name)
        if op.is_write:
            raise AdapterError("NOT_A_READ", f"{op_name} is a {op.side_effect} operation; use act()")
        attempt = 0
        while True:
            try:
                r = await self._call(op, args, None, trace)
            except TransportUnavailable as e:
                if attempt >= self._read_retries:
                    raise ConnectorUnavailable(f"{self.name}: {op_name} unavailable ({e})") from e
                attempt += 1
                await self._sleep(min(2 ** attempt * 0.1, 2.0))
                continue
            if r.is_error and RATE_LIMIT.search(r.text) and attempt < self._read_retries:
                attempt += 1
                await self._sleep(min(2 ** attempt * 0.1, 2.0))
                continue
            if r.is_error:
                raise AdapterError("REMOTE_ERROR", f"{self.name}/{op_name}: {redact(r.text, self._secrets)[:300]}")
            return r.payload()

    # -- writes (LedgeredConnector.act)
    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str = "COMMIT",
                  scope: Scope | None = None, trace: TraceContext | None = None, gate_key: str | None = None) -> dict[str, Any]:
        self._check_scope(scope)
        op = self._op(action)
        if not op.is_write:
            raise AdapterError("NOT_A_WRITE", f"{action} is read_only; use read()")
        if not idempotency_key:
            raise AdapterError("INVALID_INPUT", "writes need an idempotency_key")
        rhash = args_hash(self.name, action, args, mode)
        async with self._locks.setdefault(idempotency_key, asyncio.Lock()):
            prior = self.store.get(self.scope, idempotency_key)
            if prior is not None:
                if prior["request_hash"] != rhash:
                    raise IdempotencyConflict(idempotency_key)
                if prior["state"] == "DONE":
                    return {**(prior["result"] or {}), "created": False, "outcome": "DUPLICATE"}
            try:
                found = await self._reconcile(op, args, idempotency_key, trace)  # did it already take effect (crash / lost store)?
            except ConnectorUnavailable as e:
                if prior is not None:
                    raise UnknownOutcome(f"{self.name}/{action}: key {idempotency_key} unknown and the reconcile check is unavailable") from e
                raise ConnectorUnavailable(f"{self.name}/{action}: cannot confirm the effect is not already applied; not sending") from e
            if found is not None:
                self.store.put(self.scope, idempotency_key, action, rhash, "DONE", found)
                return {**found, "created": False, "outcome": "DUPLICATE", "via": "reconcile"}
            if prior is not None:  # UNKNOWN / INFLIGHT and reconciliation found nothing: never re-send on our own
                self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
                raise UnknownOutcome(f"{self.name}/{action}: outcome of key {idempotency_key} unknown and reconciliation found "
                                     "nothing; not re-sending. A human must resolve_unknown().")
            if self.gate is None:
                raise GateDenied(f"{self.name}: no effect gate configured; writes fail closed")
            try:
                await self._ensure_remote_tool(op)  # tools/list failure is definitely pre-effect (nothing sent yet)
            except TransportUnavailable as e:
                raise ConnectorUnavailable(f"{self.name}/{action}: remote unavailable before send ({e})") from e
            await self.gate.check(scope=self.scope, op=op, args=args, idempotency_key=gate_key or idempotency_key, mode=mode)
            self.store.put(self.scope, idempotency_key, action, rhash, "INFLIGHT")
            tries = 0
            while True:
                try:
                    r = await self._call(op, args, idempotency_key, trace)
                except TransportUnavailable as e:
                    self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
                    log_event("enterprise.unknown_outcome", trace, connector=self.name, op=action, reason=str(e))
                    raise UnknownOutcome(f"{self.name}/{action}: transport failed after the request may have been sent ({e});"
                                         " reconcile before any re-send") from e
                except BaseException:
                    self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")  # auth failure / cancel mid-flight
                    raise
                if r.is_error and RATE_LIMIT.search(r.text):  # rejected before any effect: same-key retry is safe
                    if tries >= self._rate_retries:
                        self.store.delete(self.scope, idempotency_key)
                        raise RateLimited(f"{self.name}/{action}: rate limited", retry_after_ms=1000)
                    tries += 1
                    await self._sleep(min(2 ** tries * 0.1, 2.0))
                    continue
                break
            if r.is_error:
                self.store.delete(self.scope, idempotency_key)
                raise AdapterError("REMOTE_ERROR", f"{self.name}/{action}: {redact(r.text, self._secrets)[:300]}")
            result = self.parse_write_result(op, r)
            self.store.put(self.scope, idempotency_key, action, rhash, "DONE", result)
            return {**result, "created": True, "outcome": "OK"}

    def translate(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any]:
        """Logical write args -> the remote tool's argument spelling (default: identity)."""
        return args

    def parse_write_result(self, op: OpSpec, r: TransportResult) -> dict[str, Any]:
        p = r.payload()
        ref = next((p[k] for k in ("external_ref", "po_number", "id", "key", "number") if isinstance(p, dict) and p.get(k)), None)
        if not ref:
            raise AdapterError("REMOTE_RESULT_INVALID", f"{self.name}/{op.name}: remote result carries no identifier")
        return {"external_ref": str(ref), "raw": p}

    async def _reconcile(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any] | None:
        if op.reconcile is None:
            return None
        payload = await self.read(op.reconcile, self.reconcile_args(op, args, key), trace=trace)  # unavailable -> raises: cannot confirm
        return self.parse_reconcile(op, payload)

    def reconcile_args(self, op: OpSpec, args: dict[str, Any], key: str) -> dict[str, Any]:
        return {"idempotency_key": key}

    def parse_reconcile(self, op: OpSpec, payload: Any) -> dict[str, Any] | None:
        if isinstance(payload, dict) and payload.get("found") and payload.get("external_ref"):
            return {"external_ref": str(payload["external_ref"]), "raw": payload}
        return None

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        """``LedgeredConnector.lookup``: did this key already take effect?"""
        prior = self.store.get(self.scope, idempotency_key)
        if prior is not None and prior["state"] == "DONE":
            return {**(prior["result"] or {}), "created": False}
        op = self._op(action)
        found = await self._reconcile(op, (prior or {}).get("args", {}), idempotency_key, None)
        if found is None:
            return None
        self.store.put(self.scope, idempotency_key, action, (prior or {}).get("request_hash", ""), "DONE", found)
        return {**found, "created": False}

    def resolve_unknown(self, idempotency_key: str, *, resolved_by: str) -> None:
        """Human decision: the effect was verified NOT applied. Clears the key so the ledger may send once more."""
        prior = self.store.get(self.scope, idempotency_key)
        if prior is None or prior["state"] not in ("UNKNOWN", "INFLIGHT"):
            raise AdapterError("NOT_UNKNOWN", f"{idempotency_key} is not awaiting resolution")
        self.store.delete(self.scope, idempotency_key)
        log_event("enterprise.unknown_resolved_not_applied", None, connector=self.name, key=idempotency_key, by=resolved_by)

    def record_applied(self, idempotency_key: str, external_ref: str, *, resolved_by: str) -> None:
        """Human decision: the effect was verified applied as ``external_ref``."""
        prior = self.store.get(self.scope, idempotency_key)
        if prior is None or prior["state"] not in ("UNKNOWN", "INFLIGHT"):
            raise AdapterError("NOT_UNKNOWN", f"{idempotency_key} is not awaiting resolution")
        self.store.put(self.scope, idempotency_key, prior["op"], prior["request_hash"], "DONE", {"external_ref": external_ref})
        log_event("enterprise.unknown_resolved_applied", None, connector=self.name, key=idempotency_key, by=resolved_by)
