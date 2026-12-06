"""Registers the E9 connectors with E3's ``SpecialistRegistry`` (``amber.mcp.v1`` manifests).

One specialist per system (``enterprise-jira``, ``enterprise-linear``, ``enterprise-procore``, ... ``enterprise-portal``). Tools are
derived from each connector's OWN op table, so the advertised side-effect class is the one the connector enforces. A
connector is addressed by ``tenant_id`` + ``project_id`` in every call; an unknown or mismatched scope is answered with
``outcome=DENIED`` and never reaches a connector. Writes still pass the connector's effect gate (E1 mandate / dispatch
receipt) and idempotency/reconcile machinery: the registry route is NOT an authorization.

Domain outcomes (``OK``, ``DUPLICATE``, ``UNKNOWN_OUTCOME``, ``RATE_LIMITED``, ``DENIED``, ``FAILED``) are returned as
data so a refused or uncertain effect does not trip the registry's circuit breaker.

The capability catalog in ``amber_connectors_sdk.protocols`` is owned by E3; :func:`proposed_catalog_rows` renders the rows
to propose for these tools (no catalog edit is made here).
"""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.registry import SpecialistManifest, SpecialistRegistry, SpecialistTool, TraceContext

from mcp_enterprise_adapters.base import AdapterError, RemoteConnector, Scope, UnknownOutcome
from mcp_enterprise_adapters.portal_fallback import PortalConnector

OUTCOMES = ["OK", "DUPLICATE", "UNKNOWN_OUTCOME", "RATE_LIMITED", "DENIED", "FAILED"]
OUTPUT_SCHEMA: dict[str, Any] = {"type": "object", "required": ["outcome"], "properties": {
    "outcome": {"enum": OUTCOMES}, "external_ref": {"type": "string"}, "created": {"type": "boolean"},
    "result": {}, "error": {"type": "object"}, "evidence_ids": {"type": "array", "items": {"type": "string"}}}}


def _input_schema(write: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    props: dict[str, Any] = {"tenant_id": {"type": "string", "minLength": 1}, "project_id": {"type": "string", "minLength": 1},
                             "args": {"type": "object"}}
    required = ["tenant_id", "project_id", "args"]
    if write:
        props["idempotency_key"] = {"type": "string", "minLength": 1}
        required.append("idempotency_key")
    return {"type": "object", "additionalProperties": False, "required": required, "properties": props | (extra or {})}


class EnterpriseHost:
    """Holds the connectors by ``(system, tenant, project)`` and serves the registry handler for each system."""

    def __init__(self) -> None:
        self._c: dict[tuple[str, str, str], Any] = {}

    def add(self, system: str, connector: Any) -> None:
        self._c[(system, connector.scope.tenant_id, connector.scope.project_id)] = connector

    def get(self, system: str, tenant_id: str, project_id: str) -> Any | None:
        return self._c.get((system, tenant_id, project_id))

    def systems(self) -> list[str]:
        return sorted({s for s, _, _ in self._c})

    def _first(self, system: str) -> Any:
        return next(c for (s, _, _), c in self._c.items() if s == system)

    def manifest(self, system: str) -> SpecialistManifest:
        c = self._first(system)
        tools: list[SpecialistTool] = []
        if isinstance(c, PortalConnector):
            tools = [
                SpecialistTool("read_page", _input_schema(False), OUTPUT_SCHEMA, "read_only", "natural", description="Allowlisted read-only page capture"),
                SpecialistTool("prepare_commit", _input_schema(True), OUTPUT_SCHEMA, "draft", "key_required",
                               description="Fill the form and capture pre-commit evidence; submits nothing"),
                SpecialistTool("portal_commit", _input_schema(True), OUTPUT_SCHEMA, "commit", "key_required",
                               description="Click submit after an approval receipt; UNKNOWN_OUTCOME is never re-clicked")]
        else:
            for op in c.ops.values():
                tools.append(SpecialistTool(op.name, _input_schema(op.is_write), OUTPUT_SCHEMA, op.side_effect,
                                            "key_required" if op.is_write else "natural", op.reconcile,
                                            op.description or f"{system}: {op.name} -> remote tool {op.remote_tool}"))
        return SpecialistManifest(f"enterprise-{system}", "0.1.0", tuple(tools))

    def handler(self, system: str):
        async def handle(tool: str, args: dict[str, Any], trace: TraceContext) -> dict[str, Any]:
            c = self.get(system, args["tenant_id"], args["project_id"])
            if c is None:
                return {"outcome": "DENIED", "error": {"code": "SCOPE_VIOLATION", "message": "no connector for this tenant/project"}}
            scope = Scope(args["tenant_id"], args["project_id"])
            a, key = dict(args["args"]), args.get("idempotency_key")
            try:
                if isinstance(c, PortalConnector):
                    if tool == "read_page":
                        snap = await c.read_page(a["url"], trace=trace)
                        return {"outcome": "OK", "result": {"url": snap.url, "dom_chars": len(snap.dom)}}
                    if tool == "prepare_commit":
                        return {"outcome": "OK", "result": await c.prepare_commit(a, trace=trace)}
                    out = await c.act("portal_commit", a, idempotency_key=key, scope=scope, trace=trace)
                elif c.ops[tool].is_write:
                    out = await c.act(tool, a, idempotency_key=key, scope=scope, trace=trace)
                else:
                    return {"outcome": "OK", "result": await c.read(tool, a, scope=scope, trace=trace)}
            except UnknownOutcome as e:
                return {"outcome": "UNKNOWN_OUTCOME", "error": {"code": "UNKNOWN_OUTCOME", "message": str(e)}}
            except ConnectorUnavailable as e:
                return {"outcome": getattr(e, "outcome", "FAILED") if hasattr(e, "outcome") else "FAILED",
                        "error": {"code": "UNAVAILABLE", "message": str(e)}}
            except AdapterError as e:
                denied = e.code in ("SCOPE_VIOLATION", "GATE_DENIED", "PORTAL_VIOLATION", "PORTAL_READ_ONLY", "IDEMPOTENCY_CONFLICT")
                return {"outcome": "DENIED" if denied else "FAILED", "error": {"code": e.code, "message": e.message}}
            res: dict[str, Any] = {"outcome": out["outcome"], "external_ref": out["external_ref"], "created": out["created"]}
            if out.get("evidence_ids"):
                res["evidence_ids"] = out["evidence_ids"]
            return res
        return handle


async def register_all(registry: SpecialistRegistry, host: EnterpriseHost) -> list[str]:
    names = []
    for system in host.systems():
        m = host.manifest(system)
        await registry.register(m, host.handler(system))
        names.append(m.name)
    return names


def proposed_catalog_rows(host: EnterpriseHost) -> list[str]:
    """Rows to PROPOSE for ``protocols.CAPABILITY_CATALOG`` (coordinator/E3-owned): one ``_caps(...)`` line per specialist."""
    lines = []
    for system in host.systems():
        rows = []
        for t in host.manifest(system).tools:
            if t.side_effect == "read_only":
                rows.append(f'"{t.name}": _RO')
            else:
                rec = f', "{t.reconcile_tool}"' if t.reconcile_tool else ""
                rows.append(f'"{t.name}": ("{t.side_effect}", "key_required"{rec})')
        lines.append(f'**_caps("enterprise-{system}", {{{", ".join(rows)}}}),')
    return lines
