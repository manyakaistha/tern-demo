"""Authority gate for generated and revised plans (E7, features 38/40; depends on E1 mandates).

A model can never expand its own authority: whatever a plan says, every node is checked against the CURRENT actor
authority and project mandates by a gate the caller supplies (``amberd.identity.mandates.Authorizer`` behind a thin
adapter; this package must not import amberd). The gate is evaluated against stored mandates at planning time, again
after every structural revision, and (independently, server side) at each dispatch.

``check_plan_authority`` returns rule violations (V9) like the validator; it never repairs a plan. It fails closed:
an effect whose recipients cannot be resolved from the directory, or a gate that raises anything but a typed denial,
is a violation.
"""
from __future__ import annotations

from typing import Any, Protocol

from amber_harness.planner.plan_validator import EFFECT_TYPES, _is_binding

SEND_MESSAGE = "send_message"  # the one effect action the composed vocabulary can express (effect.email)


class AuthorityDenied(Exception):
    """Typed denial raised by a gate (``code`` mirrors amberd's AuthorizationError codes)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message = code, message


class AuthorityGate(Protocol):
    def permits(self, side_effect: str) -> bool:
        """May this actor use catalog tools of this side-effect class (read_only/draft/external_send/commit)?"""
        ...

    def authorize_effect(self, action: str, recipients: list[str], amount_usd: str | None = None) -> None:
        """Raise ``AuthorityDenied`` unless the action to these recipients is inside an active, unexpired mandate."""
        ...


def effect_recipients(node: dict[str, Any], goal_spec: dict[str, Any], vendors: list[dict[str, Any]],
                      parties: list[dict[str, Any]]) -> list[str] | None:
    """Addresses an ``effect.email`` node resolves to from the directory (same eligibility as the run), or None when
    any recipient cannot be resolved."""
    params = node.get("params", {})
    sel = params.get("vendor_ids")
    if sel is not None:
        if _is_binding(sel) and sel.get("$constraint") == "vendor_pool":
            sel = goal_spec.get("vendor_pool") or []
        by_id = {v.get("vendor_id"): v for v in vendors}
        rows = [by_id.get(i) for i in sel] if isinstance(sel, list) else [None]
        if not rows or any(r is None or not r.get("prequalified") or r.get("status") != "ACTIVE" for r in rows):
            return None
        return list(dict.fromkeys(str(r["rfq_email"]) for r in rows if r))
    roles = params.get("party_roles") or []
    found = [next((p["email"] for p in parties if str(p.get("role", "")).casefold() == str(role).casefold()
                   and p.get("email")), None) for role in roles]
    return None if not roles or any(a is None for a in found) else list(dict.fromkeys(found))  # type: ignore[arg-type]


def check_plan_authority(plan: dict[str, Any], *, gate: AuthorityGate, goal_spec: dict[str, Any],
                         vendors: list[dict[str, Any]] | None, parties: list[dict[str, Any]] | None,
                         catalog: Any = None, skip_nodes: set[str] = frozenset()) -> list[str]:  # type: ignore[assignment]
    """V9: every node is inside the actor's authority. ``skip_nodes`` = nodes already executed (their authority was
    checked when they dispatched); everything not yet run is re-checked."""
    errs: list[str] = []
    for n in plan.get("nodes", []):
        if n["id"] in skip_nodes:
            continue
        if n.get("type") == "mcp.call" and catalog is not None:
            cap = catalog.capability(n["params"].get("server"), n["params"].get("tool"))
            if cap is not None and not gate.permits(cap.side_effect):
                errs.append(f"V9 {n['id']}: the actor has no permission for {cap.side_effect} tools "
                            f"({cap.server}.{cap.tool}); this is an unauthorized capability, not a plan to repair")
        elif n.get("type") in EFFECT_TYPES:
            if not gate.permits("external_send"):
                errs.append(f"V9 {n['id']}: the actor has no permission to send messages in this project")
                continue
            if vendors is None or parties is None:
                errs.append(f"V9 {n['id']}: recipients cannot be resolved (no directory), so the mandate cannot be checked")
                continue
            to = effect_recipients(n, goal_spec, vendors, parties)
            if to is None:
                errs.append(f"V9 {n['id']}: recipients do not resolve in the directory, so the mandate cannot be checked")
                continue
            try:
                gate.authorize_effect(SEND_MESSAGE, to)
            except AuthorityDenied as e:
                errs.append(f"V9 {n['id']}: mandate denies the send ({e.code}): {e.message}")
            except Exception as e:  # a gate that fails is a denial: never assume authority
                errs.append(f"V9 {n['id']}: authority gate failed closed ({type(e).__name__})")
    return errs
