"""Capability catalog for the adaptive planner (E7 feature 37), built FROM the E3 catalog.

The source of truth is ``amber_connectors_sdk.protocols.CAPABILITY_CATALOG`` (side-effect class, required permission,
idempotency, reconciliation per tool) joined with the contract registry (input schema, output def). Nothing is
declared a second time here except the *limitations* the planner must respect, which are derived from those two sources.

A tool is **plannable** only if all hold: it is ``read_only`` in the E3 catalog, its server is one the planner can
ground (``PLANNER_SERVERS``), the server is enabled (``available_servers``) and the actor holds the permission its side
effect class needs (``gate.permits``). Everything else is reported as missing or unauthorized so the planner can emit an
explicit CAPABILITY_GAP handoff. Effects are never planned as raw tools: the only effect is ``effect.email`` behind an
approval node, whose class is the E3 ``mcp-email.send_email`` entry (``external_send``).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from amber_connectors_sdk.protocols import CAPABILITY_CATALOG, ToolCapability
from amber_harness.mcp_pool import OPTIONAL_TOOLS
from amber_schemas.validate import _ref_closure, registry

from amber_harness.events import canonical, sha256_hex

# Servers whose reads need uploaded artifacts / opaque ids the planner cannot ground are not offered (same set the
# #27 catalog planner uses).
PLANNER_SERVERS = ("mcp-erp", "mcp-schedule", "mcp-schedule-risk", "mcp-email", "mcp-vendor-intel")
EFFECT_CAPABILITY = ("mcp-email", "send_email")  # what effect.email does, per the E3 catalog (external_send)


@dataclass(frozen=True)
class Capability:
    server: str
    tool: str
    side_effect: str
    required_permission: str
    idempotency: str
    reconcile_tool: str | None
    input_schema: dict[str, Any] | None
    output_def: str | None
    limitations: tuple[str, ...]
    plannable: bool

    @property
    def name(self) -> str:
        return f"{self.server}.{self.tool}"


def _limitations(cap: ToolCapability, in_planner_server: bool) -> tuple[str, ...]:
    out = []
    if cap.side_effect != "read_only":
        out.append(f"{cap.side_effect} tool: reachable only through an approval-gated effect node, never as a planned read")
    if not in_planner_server:
        out.append("server not offered to the planner (needs uploaded artifacts or opaque ids the planner cannot ground)")
    if cap.tool.startswith("lookup_"):
        out.append("reconciliation lookup used by the ledger, not a planning step")
    if cap.side_effect != "read_only" and cap.reconcile_tool is None and cap.idempotency != "natural":
        out.append("no reconciliation tool: a crash mid-effect cannot be proven either way")
    return tuple(out)


class CapabilityCatalog:
    """Frozen, hashable view of what the planner may use for ONE actor. Same interface the validator needs as the #27
    ``Catalog`` (``has`` / ``schema`` / ``listing`` / ``sha256``) plus capability metadata."""

    def __init__(self, available_servers: set[str] | None = None, *, gate: Any = None) -> None:
        reg = registry()
        self._all: dict[tuple[str, str], Capability] = {}
        self._tools: dict[tuple[str, str], dict[str, Any]] = {}
        self._unavailable: set[tuple[str, str]] = set()
        self._unauthorized: set[tuple[str, str]] = set()
        for (server, tool), cap in sorted(CAPABILITY_CATALOG.items()):
            in_planner = server in PLANNER_SERVERS
            schema = out_def = None
            if tool in reg.get(server, {}):
                in_def = reg[server][tool]["in"].rsplit("/", 1)[-1]
                defs = _ref_closure(in_def)
                schema = {**defs[in_def], "$defs": defs}
                out_def = reg[server][tool]["out"].rsplit("/", 1)[-1]
            # Flag-gated optional tools (mcp_pool.OPTIONAL_TOOLS, e.g. the E6 PO lifecycle) may be absent on a stock
            # server, so the planner never offers them.
            optional = tool in OPTIONAL_TOOLS.get(server, frozenset())
            offered = (cap.side_effect == "read_only" and in_planner and not tool.startswith("lookup_") and schema is not None
                       and not optional)
            enabled = available_servers is None or server in available_servers
            permitted = gate is None or gate.permits(cap.side_effect)
            self._all[(server, tool)] = Capability(
                server, tool, cap.side_effect, cap.required_permission, cap.idempotency, cap.reconcile_tool, schema,
                out_def, _limitations(cap, in_planner), offered and enabled and permitted)
            if offered and not enabled:
                self._unavailable.add((server, tool))
            elif offered and enabled and not permitted:
                self._unauthorized.add((server, tool))
            elif offered:
                self._tools[(server, tool)] = schema  # type: ignore[assignment]
        eff = CAPABILITY_CATALOG[EFFECT_CAPABILITY]
        self.effect_side_effect = eff.side_effect
        self.effect_permitted = (available_servers is None or EFFECT_CAPABILITY[0] in available_servers) and (
            gate is None or gate.permits(eff.side_effect))
        self.sha256 = sha256_hex(canonical({
            "tools": sorted(f"{s}.{t}:{self._all[(s, t)].side_effect}" for (s, t) in self._tools),
            "effects": ["effect.email:" + eff.side_effect] if self.effect_permitted else [], "grammar": 2}))

    # ---- the validator's catalog interface -------------------------------------------------------------------
    def has(self, server: Any, tool: Any) -> bool:
        return (server, tool) in self._tools

    def schema(self, server: str, tool: str) -> dict[str, Any]:
        return self._tools[(server, tool)]

    def listing(self) -> list[str]:
        out = []
        for (s, t), sch in self._tools.items():
            cap = self._all[(s, t)]
            body = json.dumps({k: v for k, v in sch.items() if k != "$defs"}, sort_keys=True, separators=(",", ":"))
            out.append(f"{s}.{t} [{cap.side_effect}; needs {cap.required_permission}] input={body}")
        return out

    # ---- E3 metadata -------------------------------------------------------------------------------------------
    def capability(self, server: Any, tool: Any) -> Capability | None:
        return self._all.get((server, tool))

    def plannable(self) -> list[Capability]:
        return [self._all[k] for k in self._tools]

    def status(self, server: str, tool: str) -> str:
        """``available`` | ``unavailable_server`` | ``unauthorized`` | ``not_plannable`` | ``unknown``."""
        key = (server, tool)
        if key in self._tools:
            return "available"
        if key in self._unavailable:
            return "unavailable_server"
        if key in self._unauthorized:
            return "unauthorized"
        return "not_plannable" if key in self._all else "unknown"

    def gaps(self, requested: list[str]) -> dict[str, list[str]]:
        """Split capability names ``server.tool`` the planner says it needs into what is unknown/unavailable (missing)
        and what exists but this actor may not use (unauthorized)."""
        missing, unauthorized = [], []
        for name in requested:
            server, _, tool = name.partition(".")
            st = self.status(server, tool)
            if st == "available":
                continue
            (unauthorized if st == "unauthorized" else missing).append(name)
        return {"missing": missing, "unauthorized": unauthorized}

    def manifest(self) -> list[dict[str, Any]]:
        """Machine-readable catalog (inputs, outputs, side-effect class, permission, limitations) for audit / handoffs."""
        return [{"server": c.server, "tool": c.tool, "side_effect": c.side_effect, "required_permission": c.required_permission,
                 "idempotency": c.idempotency, "reconcile_tool": c.reconcile_tool, "output_def": c.output_def,
                 "has_input_schema": c.input_schema is not None, "limitations": list(c.limitations),
                 "plannable": c.plannable} for c in self._all.values()]
