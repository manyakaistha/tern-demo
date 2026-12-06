"""Specialist registry, capability discovery, scoped service tokens, health/breaker and trace propagation (E3).

Everything here is in-process and transport-agnostic: a specialist is a registration manifest plus an async
handler ``handler(tool, args, trace) -> dict`` and optional async liveness/readiness probes. Routing is
fail-closed: a call is dispatched only when the caller authenticates with a token whose scopes cover the tool's
required permission, the specialist is registered + healthy + breaker not open, the input validates against the
tool's JSON Schema and (after the call) the output validates against the declared output schema.

Errors are :class:`InteropError` with a STABLE string ``code`` (see ``INTEROP_ERROR_CODES``). These are
transport/interop-level codes (the analogue of HTTP 401/403/503); they are deliberately separate from the
``AmberEnvelope.error.code`` enum owned by ``amber_schemas``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .protocols import (
    CAPABILITY_CATALOG, COMPATIBILITY_RULES, PERMISSION_BY_SIDE_EFFECT, PROTOCOL_HEADER, PROTOCOL_VERSION,
    SIDE_EFFECTS, ToolCapability,
)

log = logging.getLogger("amber.interop")

INTEROP_ERROR_CODES = frozenset({
    "UNAUTHENTICATED", "INSUFFICIENT_SCOPE", "UNSUPPORTED_PROTOCOL", "UNKNOWN_SPECIALIST", "UNKNOWN_TOOL",
    "SPECIALIST_UNHEALTHY", "CIRCUIT_OPEN", "INVALID_INPUT", "OUTPUT_SCHEMA_VIOLATION", "SPECIALIST_ERROR",
    "REGISTRATION_REJECTED",
})
DISCOVER_PERMISSION = "amber.mcp.discover"
TRACE_HEADER, SPAN_HEADER, PARENT_SPAN_HEADER = "x-amber-trace-id", "x-amber-span-id", "x-amber-parent-span-id"


class InteropError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        if code not in INTEROP_ERROR_CODES:
            raise ValueError(f"unknown interop error code {code!r}")
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable
        self.trace: TraceContext | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if self.trace is not None:
            d["trace_id"] = self.trace.trace_id
        return d


# ------------------------------------------------------------------------------------------ trace context
def lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {k.lower(): v for k, v in (headers or {}).items()}


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    parent_span_id: str | None = None

    @staticmethod
    def new() -> TraceContext:
        return TraceContext(secrets.token_hex(16), secrets.token_hex(8))

    @staticmethod
    def from_headers(headers: Mapping[str, str] | None) -> TraceContext:
        """Continue the caller's trace as a CHILD span, or start a fresh trace when no (valid) id is sent."""
        h = lower_headers(headers)
        tid, sid = h.get(TRACE_HEADER, ""), h.get(SPAN_HEADER, "")
        if not (tid.isalnum() and 8 <= len(tid) <= 64):
            return TraceContext.new()
        return TraceContext(tid, secrets.token_hex(8), sid if sid.isalnum() and len(sid) <= 32 else None)

    def child(self) -> TraceContext:
        return TraceContext(self.trace_id, secrets.token_hex(8), self.span_id)

    def to_headers(self) -> dict[str, str]:
        h = {TRACE_HEADER: self.trace_id, SPAN_HEADER: self.span_id}
        if self.parent_span_id:
            h[PARENT_SPAN_HEADER] = self.parent_span_id
        return h


def log_event(event: str, trace: TraceContext | None, **fields: Any) -> None:
    """One structured JSON log line (``amber.interop``); carries ``trace_id``/``span_id`` when known."""
    rec = {"event": event, **fields}
    if trace is not None:
        rec.update(trace_id=trace.trace_id, span_id=trace.span_id, parent_span_id=trace.parent_span_id)
    log.info(json.dumps(rec, sort_keys=True, default=str))


# ------------------------------------------------------------------------------------------ service tokens
@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]
    audience: str | None = None


class ServiceTokenVerifier:
    """Scoped bearer/service tokens. Only SHA-256 digests are held; comparison is constant-time. Fail closed:
    missing/malformed Authorization, unknown or expired token, wrong audience -> UNAUTHENTICATED; authenticated
    but scope missing -> INSUFFICIENT_SCOPE. With no token registered, nothing is allowed."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._tokens: list[tuple[bytes, Principal, float | None]] = []

    def add_token(self, token: str, *, name: str, scopes: set[str] | frozenset[str], audience: str | None = None,
                  expires_at: float | None = None) -> None:
        if not token or token != token.strip():
            raise ValueError("service token must be non-empty without surrounding whitespace")
        bad = set(scopes) - set(PERMISSION_BY_SIDE_EFFECT.values()) - {DISCOVER_PERMISSION}
        if bad:
            raise ValueError(f"unknown scopes {sorted(bad)}")
        self._tokens.append((hashlib.sha256(token.encode()).digest(), Principal(name, frozenset(scopes), audience),
                             expires_at))

    def authenticate(self, headers: Mapping[str, str] | None, *, audience: str | None = None) -> Principal:
        raw = lower_headers(headers).get("authorization", "")
        scheme, _, cred = raw.partition(" ")
        if scheme.lower() != "bearer" or not cred or cred != cred.strip():
            raise InteropError("UNAUTHENTICATED", "missing or malformed bearer token")
        digest = hashlib.sha256(cred.encode()).digest()
        hit: tuple[Principal, float | None] | None = None
        for d, principal, exp in self._tokens:  # scan all: no early exit on the secret
            if hmac.compare_digest(d, digest):
                hit = (principal, exp)
        if hit is None:
            raise InteropError("UNAUTHENTICATED", "invalid service token")
        principal, exp = hit
        if exp is not None and self._clock() >= exp:
            raise InteropError("UNAUTHENTICATED", "service token expired")
        if principal.audience is not None and audience is not None and principal.audience != audience:
            raise InteropError("UNAUTHENTICATED", "service token not valid for this audience")
        return principal

    def authorize(self, headers: Mapping[str, str] | None, permission: str, *, audience: str | None = None) -> Principal:
        principal = self.authenticate(headers, audience=audience)
        if permission not in principal.scopes:
            raise InteropError("INSUFFICIENT_SCOPE", f"token lacks required scope {permission!r}")
        return principal


def outbound_headers(token: str, scopes: set[str] | frozenset[str], permission: str, trace: TraceContext,
                     *, protocol: str = PROTOCOL_VERSION) -> dict[str, str]:
    """Headers for an OUTBOUND MCP call. Fail closed client-side: refuse to attach a credential whose declared
    scopes do not cover the permission the callee will demand (never send an under-scoped token)."""
    if not token:
        raise InteropError("UNAUTHENTICATED", "no service token configured for outbound call")
    if permission not in scopes:
        raise InteropError("INSUFFICIENT_SCOPE", f"outbound credential lacks scope {permission!r}")
    return {"Authorization": f"Bearer {token}", PROTOCOL_HEADER: protocol, **trace.to_headers()}


# ------------------------------------------------------------------------------------------ manifests
def schema_hash(schema: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _check_schema(label: str, schema: Any) -> None:
    if not isinstance(schema, dict):
        raise InteropError("REGISTRATION_REJECTED", f"{label}: schema must be a JSON object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise InteropError("REGISTRATION_REJECTED", f"{label}: invalid JSON Schema: {e.message}") from e


@dataclass(frozen=True)
class SpecialistTool:
    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    side_effect: str = "read_only"
    idempotency: str = "natural"
    reconcile_tool: str | None = None
    description: str = ""

    @property
    def required_permission(self) -> str:
        return PERMISSION_BY_SIDE_EFFECT[self.side_effect]

    def metadata(self) -> dict[str, Any]:
        return {"tool": self.name, "side_effect": self.side_effect, "required_permission": self.required_permission,
                "idempotency": self.idempotency, "supports_reconciliation": self.reconcile_tool is not None,
                "reconcile_tool": self.reconcile_tool, "description": self.description,
                "input_schema_sha256": schema_hash(self.input_schema),
                "output_schema_sha256": schema_hash(self.output_schema)}


@dataclass(frozen=True)
class SpecialistManifest:
    name: str
    version: str
    tools: tuple[SpecialistTool, ...]
    protocol: str = PROTOCOL_VERSION

    def validate(self) -> None:
        if self.protocol != PROTOCOL_VERSION:
            raise InteropError("REGISTRATION_REJECTED", f"{self.name}: unsupported protocol {self.protocol!r}")
        if not self.name or not self.version or not self.tools:
            raise InteropError("REGISTRATION_REJECTED", "manifest needs name, version and at least one tool")
        seen: set[str] = set()
        for t in self.tools:
            if t.name in seen:
                raise InteropError("REGISTRATION_REJECTED", f"{self.name}: duplicate tool {t.name!r}")
            seen.add(t.name)
            if t.side_effect not in SIDE_EFFECTS:
                raise InteropError("REGISTRATION_REJECTED", f"{self.name}/{t.name}: bad side_effect {t.side_effect!r}")
            if t.side_effect != "read_only" and t.idempotency != "key_required":
                raise InteropError("REGISTRATION_REJECTED",
                                   f"{self.name}/{t.name}: side-effecting tools must declare idempotency=key_required")
            if t.reconcile_tool is not None and t.reconcile_tool not in {x.name for x in self.tools}:
                raise InteropError("REGISTRATION_REJECTED", f"{self.name}/{t.name}: reconcile_tool not in manifest")
            _check_schema(f"{self.name}/{t.name} input", t.input_schema)
            _check_schema(f"{self.name}/{t.name} output", t.output_schema)


Handler = Callable[[str, dict[str, Any], TraceContext], Awaitable[dict[str, Any]]]
Probe = Callable[[], Awaitable[bool]]


async def _always_ok() -> bool:
    return True


@dataclass
class HealthEvent:
    kind: str  # registration_rejected | health_degraded | health_recovered | breaker_open | output_schema_violation
    specialist: str
    detail: str
    at: float
    trace_id: str | None = None


@dataclass
class _Entry:
    manifest: SpecialistManifest
    handler: Handler
    liveness: Probe
    readiness: Probe
    live: bool = False
    ready: bool = False
    degraded: bool = False
    failures: int = 0
    opened_at: float | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class RouteResult:
    result: dict[str, Any]
    trace: TraceContext
    specialist: str
    tool: str


def _first_errors(schema: dict[str, Any], instance: Any) -> str:
    errs = sorted(Draft202012Validator(schema).iter_errors(instance), key=lambda e: [str(p) for p in e.path])
    return "; ".join(e.message for e in errs[:3])


class SpecialistRegistry:
    def __init__(self, verifier: ServiceTokenVerifier | None = None, *, clock: Callable[[], float] = time.monotonic,
                 failure_threshold: int = 3, cooldown_s: float = 30.0,
                 on_event: Callable[[HealthEvent], None] | None = None, audience: str | None = None) -> None:
        self._verifier, self._clock = verifier, clock
        self._threshold, self._cooldown, self._on_event, self._audience = failure_threshold, cooldown_s, on_event, audience
        self._entries: dict[str, _Entry] = {}
        self.events: list[HealthEvent] = []

    def _emit(self, kind: str, specialist: str, detail: str, trace: TraceContext | None = None) -> None:
        ev = HealthEvent(kind, specialist, detail, self._clock(), trace.trace_id if trace else None)
        self.events.append(ev)
        log_event("interop." + kind, trace, specialist=specialist, detail=detail)
        if self._on_event:
            self._on_event(ev)

    # -- registration
    async def register(self, manifest: SpecialistManifest, handler: Handler, *, liveness: Probe | None = None,
                       readiness: Probe | None = None) -> None:
        """Validate the manifest (every schema must be a valid JSON Schema), then probe. A specialist whose
        probes fail IS recorded but is not routable, and ``health_degraded`` is emitted."""
        try:
            manifest.validate()
        except InteropError as e:
            self._emit("registration_rejected", manifest.name, e.message)
            raise
        self._entries[manifest.name] = _Entry(manifest, handler, liveness or _always_ok, readiness or _always_ok)
        await self._probe(manifest.name)

    def deregister(self, name: str) -> None:
        self._entries.pop(name, None)

    # -- health
    async def _probe(self, name: str) -> None:
        ent = self._entries[name]
        try:
            ent.live = bool(await ent.liveness())
            ent.ready = bool(await ent.readiness()) if ent.live else False
            why = None if ent.live and ent.ready else ("liveness probe failed" if not ent.live else "readiness probe failed")
        except Exception as e:  # a crashing probe is a failed probe
            ent.live = ent.ready = False
            why = f"probe raised {type(e).__name__}"
        ok = ent.live and ent.ready
        if not ok:
            ent.last_error = why
            if not ent.degraded:
                ent.degraded = True
                self._emit("health_degraded", name, why or "unhealthy")
        elif ent.degraded:
            ent.degraded = False
            ent.last_error = None
            self._emit("health_recovered", name, "probes passing")

    async def check_health(self) -> dict[str, dict[str, Any]]:
        for name in list(self._entries):
            await self._probe(name)
        return self.health()

    def _breaker_state(self, ent: _Entry) -> str:
        if ent.opened_at is None:
            return "closed"
        return "half_open" if self._clock() - ent.opened_at >= self._cooldown else "open"

    def health(self) -> dict[str, dict[str, Any]]:
        out = {}
        for name, ent in self._entries.items():
            breaker = self._breaker_state(ent)
            out[name] = {"live": ent.live, "ready": ent.ready, "breaker": breaker, "consecutive_failures": ent.failures,
                         "routable": ent.live and ent.ready and breaker != "open", "last_error": ent.last_error}
        return out

    # -- discovery
    def discover(self, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Versioned capability manifest of every registered specialist. When a verifier is configured the
        caller must hold ``amber.mcp.discover`` (fail closed)."""
        if self._verifier is not None:
            self._verifier.authorize(headers, DISCOVER_PERMISSION, audience=self._audience)
        h = self.health()
        return {"protocol": PROTOCOL_VERSION, "protocol_header": PROTOCOL_HEADER,
                "compatibility_rules": list(COMPATIBILITY_RULES),
                "specialists": [{"name": n, "version": e.manifest.version, "protocol": e.manifest.protocol,
                                 "health": h[n], "tools": [t.metadata() for t in e.manifest.tools]}
                                for n, e in sorted(self._entries.items())]}

    # -- routing
    async def route(self, specialist: str, tool: str, args: dict[str, Any], *,
                    headers: Mapping[str, str] | None = None) -> RouteResult:
        trace = TraceContext.from_headers(headers)
        try:
            return await self._route(specialist, tool, args, headers, trace)
        except InteropError as e:
            e.trace = trace
            log_event("interop.call_failed", trace, specialist=specialist, tool=tool, code=e.code)
            raise

    async def _route(self, specialist: str, tool: str, args: dict[str, Any], headers: Mapping[str, str] | None,
                     trace: TraceContext) -> RouteResult:
        proto = lower_headers(headers).get(PROTOCOL_HEADER)
        if proto is not None and proto != PROTOCOL_VERSION:
            raise InteropError("UNSUPPORTED_PROTOCOL", f"server speaks {PROTOCOL_VERSION}, caller asked {proto!r}")
        if self._verifier is None:
            raise InteropError("UNAUTHENTICATED", "no service-token verifier configured; refusing (fail closed)")
        ent = self._entries.get(specialist)
        spec = next((t for t in ent.manifest.tools if t.name == tool), None) if ent else None
        # Authenticate before revealing whether a specialist/tool exists.
        if spec is not None:
            self._verifier.authorize(headers, spec.required_permission, audience=self._audience)
        else:
            self._verifier.authenticate(headers, audience=self._audience)
        if ent is None:
            raise InteropError("UNKNOWN_SPECIALIST", f"no specialist {specialist!r}")
        if spec is None:
            raise InteropError("UNKNOWN_TOOL", f"{specialist} has no tool {tool!r}")
        if not (ent.live and ent.ready):
            raise InteropError("SPECIALIST_UNHEALTHY", f"{specialist}: {ent.last_error or 'not ready'}", retryable=True)
        if self._breaker_state(ent) == "open":
            raise InteropError("CIRCUIT_OPEN", f"{specialist}: circuit breaker open", retryable=True)
        bad_in = _first_errors(spec.input_schema, args)
        if bad_in:
            raise InteropError("INVALID_INPUT", bad_in)
        span = trace.child()  # the specialist call is a child span of the inbound span
        log_event("interop.call_start", span, specialist=specialist, tool=tool)
        try:
            out = await ent.handler(tool, args, span)
        except Exception as e:
            self._record_failure(ent, f"handler raised {type(e).__name__}", span)
            raise InteropError("SPECIALIST_ERROR", f"{specialist}/{tool} failed: {type(e).__name__}", retryable=True) from e
        bad_out = _first_errors(spec.output_schema, out)
        if bad_out:
            self._emit("output_schema_violation", specialist, f"{tool}: {bad_out}", span)
            self._record_failure(ent, f"output schema violation on {tool}", span)
            raise InteropError("OUTPUT_SCHEMA_VIOLATION", f"{specialist}/{tool}: {bad_out}")
        ent.failures, ent.opened_at = 0, None
        log_event("interop.call_ok", span, specialist=specialist, tool=tool)
        return RouteResult(out, span, specialist, tool)

    def _record_failure(self, ent: _Entry, why: str, trace: TraceContext) -> None:
        ent.failures += 1
        ent.last_error = why
        if ent.failures >= self._threshold or ent.opened_at is not None:  # a failed half-open trial re-opens
            was_open = ent.opened_at is not None and self._breaker_state(ent) == "open"
            ent.opened_at = self._clock()
            if not was_open:
                self._emit("breaker_open", ent.manifest.name, why, trace)


# ------------------------------------------------------------------------------------------ contract tools
def contract_capability_manifest() -> dict[str, Any]:
    """Versioned capability metadata for EVERY tool in ``tools.schema.json`` (schema hashes come from the same
    contract defs servers advertise). A contract tool with no catalog entry is listed under ``undeclared`` instead
    of silently defaulting to read_only; the parity test requires ``undeclared == []``."""
    from amber_schemas.validate import tools_schema

    from .tools import contract_input_schema, contract_output_schema

    servers: dict[str, list[dict[str, Any]]] = {}
    undeclared: list[str] = []
    for server, tools in tools_schema()["x-tool-registry"].items():
        if server.startswith("_"):
            continue
        for tool in tools:
            cap: ToolCapability | None = CAPABILITY_CATALOG.get((server, tool))
            if cap is None:
                undeclared.append(f"{server}/{tool}")
                continue
            servers.setdefault(server, []).append({
                **cap.metadata(), "input_schema_sha256": schema_hash(contract_input_schema(server, tool)),
                "output_schema_sha256": schema_hash(contract_output_schema(server, tool))})
    return {"protocol": PROTOCOL_VERSION, "protocol_header": PROTOCOL_HEADER,
            "compatibility_rules": list(COMPATIBILITY_RULES), "servers": servers, "undeclared": sorted(undeclared)}
