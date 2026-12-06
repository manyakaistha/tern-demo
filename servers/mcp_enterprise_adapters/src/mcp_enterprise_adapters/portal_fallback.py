"""Controlled browser-portal fallback (E9 feature 61): legacy vendor portals with neither an MCP server nor an API.

This module is a SCAFFOLD around an injected :class:`PortalDriver` (the real browser automation lives behind that
protocol and is an owner/customer gate; nothing here launches a browser or contacts a site). The controls are:

* **Explicit https host allowlist**: exact hosts (or ``*.suffix``), https on 443 only, no userinfo, no IP literals.
  The host is re-checked AFTER every navigation, so a redirect off the allowlist aborts the session with evidence.
* **Logged-in session scope**: the operator supplies an already-authenticated driver bound to one tenant/project and
  session id. The harness NEVER types credentials: a field whose name looks like a secret (password/otp/card/ssn/...) is refused.
* **Read-only by default**: ``read_page`` only. A write needs ``enable_writes=True`` in the policy AND, per commit:
  1. ``prepare_commit`` (fills the form, changes nothing at the vendor) captures screenshot + DOM evidence the approver sees;
  2. a human approval receipt bound to the EXACT packet (``effect_record``-style hash) checked by the :class:`EffectGate`;
  3. pre-commit evidence is captured again immediately before the click.
* **``UNKNOWN_OUTCOME``**: if the click times out or the confirmation cannot be read afterwards, the key is UNKNOWN. A
  later call with that key reconciles through a read-only check and NEVER re-clicks; only a human ``resolve_unknown`` can
  clear it.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Any, Protocol
from urllib.parse import urlsplit

import anyio
from amber_connectors_sdk.protocols import SideEffect
from amber_connectors_sdk.registry import TraceContext, log_event

from mcp_enterprise_adapters.base import (
    AdapterError, EffectGate, EvidenceStore, GateDenied, IdempotencyConflict, IdempotencyStore, OpSpec, Scope,
    UnknownOutcome, args_hash, sha256_hex,
)

SECRET_FIELD = re.compile(r"pass(word|wd)?|otp|passcode|2fa|mfa|cvv|card|ssn|pin\b|secret|token", re.I)


class PortalViolation(AdapterError):
    def __init__(self, message: str):
        super().__init__("PORTAL_VIOLATION", message)


class PortalReadOnly(AdapterError):
    def __init__(self) -> None:
        super().__init__("PORTAL_READ_ONLY", "this portal session is read-only; writes are disabled in the policy")


@dataclass(frozen=True)
class Snapshot:
    screenshot_png: bytes
    dom: str
    url: str


class PortalDriver(Protocol):
    async def goto(self, url: str) -> None: ...
    async def current_url(self) -> str: ...
    async def snapshot(self) -> Snapshot: ...
    async def fill(self, selector: str, value: str) -> None: ...
    async def click(self, selector: str) -> None: ...


@dataclass(frozen=True)
class PortalPolicy:
    allowed_hosts: frozenset[str]
    session_id: str
    enable_writes: bool = False
    click_timeout_s: float = 15.0

    def host_allowed(self, url: str) -> bool:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        if p.scheme != "https" or p.username or p.password or (p.port not in (None, 443)) or not host:
            return False
        try:
            ip_address(host)
            return False
        except ValueError:
            pass
        return any(host == h or (h.startswith("*.") and host.endswith(h[1:]) and host != h[2:]) for h in self.allowed_hosts)


def read_policy(allowed_hosts: set[str], session_id: str) -> PortalPolicy:
    return PortalPolicy(frozenset(h.lower() for h in allowed_hosts), session_id)


Reconciler = Callable[[dict[str, Any], PortalDriver], Awaitable[str | None]]
OP = OpSpec("portal_commit", "portal.click", "commit", permission="update_record")


class PortalConnector:
    """``LedgeredConnector`` (``act``/``lookup``) for portal commits plus ``read_page`` / ``prepare_commit``."""

    name = "portal"

    def __init__(self, scope: Scope, policy: PortalPolicy, driver: PortalDriver, *, gate: EffectGate | None = None,
                 evidence: EvidenceStore | None = None, store: IdempotencyStore | None = None,
                 reconcile: Reconciler | None = None, side_effect: SideEffect = "commit") -> None:
        self.scope, self.policy, self.driver = scope, policy, driver
        self.gate, self.evidence, self.store = gate, evidence or EvidenceStore(), store or IdempotencyStore()
        self._reconcile_fn = reconcile
        self._prepared: dict[str, list[str]] = {}
        self.aborted: str | None = None

    # -- guards
    def _guard_url(self, url: str) -> None:
        if self.aborted:
            raise PortalViolation(f"session aborted: {self.aborted}")
        if not self.policy.host_allowed(url):
            raise PortalViolation(f"host of {urlsplit(url).hostname!r} is not on the allowlist (or not plain https)")

    async def _goto(self, url: str, trace: TraceContext | None) -> Snapshot:
        self._guard_url(url)
        await self.driver.goto(url)
        landed = await self.driver.current_url()
        if not self.policy.host_allowed(landed):  # redirected off-allowlist: abort, keep evidence, never interact
            self.aborted = f"redirected to {urlsplit(landed).hostname!r}"
            self._capture("portal_redirect_violation", {"requested": url, "landed_host": urlsplit(landed).hostname}, None, "", trace)
            raise PortalViolation(f"navigation left the allowlist ({urlsplit(landed).hostname!r}); session aborted")
        return await self.driver.snapshot()

    def _capture(self, kind: str, request: Any, key: str | None, dom: str, trace: TraceContext | None, **extra: Any) -> str:
        return self.evidence.capture(kind=kind, scope=self.scope, op="portal", key=key, request=request, response=dom,
                                     trace_id=trace.trace_id if trace else None, session_id=self.policy.session_id, **extra).evidence_id

    # -- read-only
    async def read_page(self, url: str, *, trace: TraceContext | None = None) -> Snapshot:
        snap = await self._goto(url, trace)
        self._capture("portal_read", {"url": url}, None, snap.dom, trace, screenshot_sha256=sha256_hex(snap.screenshot_png))
        return snap

    # -- two-phase commit
    @staticmethod
    def _packet(args: dict[str, Any]) -> dict[str, Any]:
        for f in ("url", "fields", "submit_selector", "confirm_pattern"):
            if f not in args:
                raise AdapterError("INVALID_INPUT", f"portal commit needs {f!r}")
        for name in args["fields"]:
            if SECRET_FIELD.search(name):
                raise PortalViolation(f"refusing to type into secret-looking field {name!r}: the harness never enters credentials")
        return {k: args[k] for k in ("url", "fields", "submit_selector", "confirm_pattern")} | {"description": args.get("description", "")}

    async def prepare_commit(self, args: dict[str, Any], *, trace: TraceContext | None = None) -> dict[str, Any]:
        """Fill the form and capture screenshot/DOM evidence. Changes nothing at the vendor (no submit click)."""
        if not self.policy.enable_writes:
            raise PortalReadOnly()
        packet = self._packet(args)
        snap = await self._goto(packet["url"], trace)
        for sel, val in packet["fields"].items():
            await self.driver.fill(sel, val)
        snap = await self.driver.snapshot()
        ph = args_hash(self.name, "portal_commit", packet, "COMMIT")
        ev = self._capture("portal_pre_commit", packet, None, snap.dom, trace, screenshot_sha256=sha256_hex(snap.screenshot_png),
                           packet_hash=ph)
        self._prepared[ph] = [ev]
        return {"packet_hash": ph, "evidence_ids": [ev], "screenshot_sha256": sha256_hex(snap.screenshot_png)}

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str = "COMMIT",
                  scope: Scope | None = None, trace: TraceContext | None = None) -> dict[str, Any]:
        if scope is not None and scope != self.scope:
            raise AdapterError("SCOPE_VIOLATION", f"portal session is bound to {self.scope.key()}")
        if action != "portal_commit":
            raise AdapterError("UNKNOWN_OPERATION", f"portal supports only portal_commit, not {action!r}")
        if not self.policy.enable_writes:
            raise PortalReadOnly()
        packet = self._packet(args)
        ph = args_hash(self.name, "portal_commit", packet, "COMMIT")
        rhash = args_hash(self.name, action, args, mode)
        prior = self.store.get(self.scope, idempotency_key)
        if prior is not None:
            if prior["request_hash"] != rhash:
                raise IdempotencyConflict(idempotency_key)
            if prior["state"] == "DONE":
                return {**(prior["result"] or {}), "created": False, "outcome": "DUPLICATE"}
            ref = await self._reconcile(packet) if self._reconcile_fn else None  # read-only; NEVER re-click
            if ref:
                self.store.put(self.scope, idempotency_key, action, rhash, "DONE", {"external_ref": ref})
                return {"external_ref": ref, "created": False, "outcome": "DUPLICATE", "via": "reconcile"}
            self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
            raise UnknownOutcome("portal commit outcome unknown and reconciliation found nothing; not re-clicking. "
                                 "A human must verify the portal and resolve_unknown().")
        self._guard_url(packet["url"])
        if self.gate is None:
            raise GateDenied("portal: no effect gate configured; commits fail closed")
        if ph not in self._prepared:
            raise GateDenied("portal commit was not prepared: pre-commit screenshot/DOM evidence is required first")
        await self.gate.check(scope=self.scope, op=OP, args=args, idempotency_key=idempotency_key, mode=mode)
        snap = await self._goto(packet["url"], trace)  # fresh page, then re-fill exactly the approved fields
        for sel, val in packet["fields"].items():
            await self.driver.fill(sel, val)
        snap = await self.driver.snapshot()
        ev = self._capture("portal_pre_click", packet, idempotency_key, snap.dom, trace,
                           screenshot_sha256=sha256_hex(snap.screenshot_png), packet_hash=ph)
        self.store.put(self.scope, idempotency_key, action, rhash, "INFLIGHT")
        try:
            with anyio.fail_after(self.policy.click_timeout_s):
                await self.driver.click(packet["submit_selector"])
                post = await self.driver.snapshot()
        except (TimeoutError, ConnectionError, OSError) as e:
            self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
            log_event("portal.unknown_outcome", trace, key=idempotency_key, error=type(e).__name__)
            raise UnknownOutcome(f"portal click did not complete ({type(e).__name__}); reconcile, never blind retry") from e
        except BaseException:
            self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
            raise
        landed = await self.driver.current_url()
        post_ev = self._capture("portal_post_click", packet, idempotency_key, post.dom, trace,
                                screenshot_sha256=sha256_hex(post.screenshot_png), landed_host=urlsplit(landed).hostname)
        m = re.search(packet["confirm_pattern"], post.dom)
        ref = (m.groupdict().get("ref") or m.group(0)) if m else None
        if not ref or not self.policy.host_allowed(landed):
            self.store.put(self.scope, idempotency_key, action, rhash, "UNKNOWN")
            raise UnknownOutcome("portal click completed but no confirmation reference was found; outcome unknown")
        result = {"external_ref": ref, "evidence_ids": [ev, post_ev]}
        self.store.put(self.scope, idempotency_key, action, rhash, "DONE", result)
        return {**result, "created": True, "outcome": "OK"}

    async def _reconcile(self, packet: dict[str, Any]) -> str | None:
        try:
            return await self._reconcile_fn(packet, self.driver) if self._reconcile_fn else None
        except Exception:  # noqa: BLE001 - a failed check is "cannot confirm", never "not applied"
            return None

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        prior = self.store.get(self.scope, idempotency_key)
        if prior is not None and prior["state"] == "DONE":
            return {**(prior["result"] or {}), "created": False}
        return None

    def resolve_unknown(self, idempotency_key: str, *, resolved_by: str) -> None:
        prior = self.store.get(self.scope, idempotency_key)
        if prior is None or prior["state"] not in ("UNKNOWN", "INFLIGHT"):
            raise AdapterError("NOT_UNKNOWN", f"{idempotency_key} is not awaiting resolution")
        self.store.delete(self.scope, idempotency_key)
        log_event("portal.unknown_resolved_not_applied", None, key=idempotency_key, by=resolved_by)
