"""Construction systems of record: Procore, Autodesk ACC, SAP, NetSuite, Primavera P6 (E9 feature 59).

MCP-first: each customer configures THEIR official/hosted MCP endpoint (validated https, no private hosts) and the
connector talks to it through E3's ``RemoteMCPClient``. ONLY where a customer's system has no MCP server is a direct-API
:class:`~mcp_enterprise_adapters.base.RestFallback` supplied instead; the choice is explicit configuration, there is no
automatic MCP->REST failover (it would be a blind re-send for a write).

The remote tool names and argument spellings below are DEFAULT mappings (``SystemMapping``) and are NOT verified
against any live vendor server; customer endpoints differ, so every part is overridable and the first call fails
loudly with ``REMOTE_TOOL_MISSING`` on drift. Results are normalised into typed contracts (cents-exact ``Decimal``
money, ISO dates, integer float days); anything malformed is refused rather than guessed.

P6 is READ-ONLY here (activity dates/float): Amber never writes a baseline schedule.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from amber_connectors_sdk.registry import TraceContext

from mcp_enterprise_adapters.base import (
    AdapterError, McpTransport, OpSpec, RemoteConnector, RestFallback, RestTransport, Scope, validate_endpoint,
)

SYSTEMS = ("procore", "acc", "sap", "netsuite", "p6")


# ------------------------------------------------------------------------------------------------ typed contracts
class MappingError(AdapterError):
    def __init__(self, message: str):
        super().__init__("MAPPING_ERROR", message)


def parse_money(v: Any, field_name: str = "amount") -> Decimal:
    """Exact non-negative USD with <= 2 decimals. Floats are refused (binary rounding must never reach money)."""
    if isinstance(v, bool) or isinstance(v, float) or v is None:
        raise MappingError(f"{field_name}: money must be a decimal string or int, got {type(v).__name__}")
    try:
        d = Decimal(str(v).strip().replace(",", ""))
    except InvalidOperation:
        raise MappingError(f"{field_name}: unparseable money {v!r}") from None
    if not d.is_finite() or d < 0 or d != d.quantize(Decimal("0.01")):
        raise MappingError(f"{field_name}: {v!r} must be finite, non-negative and cents-exact")
    return d


def parse_day(v: Any, field_name: str) -> date:
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise MappingError(f"{field_name}: {v!r} is not an ISO date") from None


def _pick(row: dict[str, Any], names: tuple[str, ...], what: str, *, required: bool = True) -> Any:
    for n in names:
        if row.get(n) is not None:
            return row[n]
    if required:
        raise MappingError(f"missing {what} (looked for {', '.join(names)})")
    return None


@dataclass(frozen=True)
class Submittal:
    id: str
    number: str
    title: str
    status: str
    due_date: date | None
    ball_in_court: str | None


@dataclass(frozen=True)
class Rfi:
    id: str
    number: str
    subject: str
    status: str
    due_date: date | None


@dataclass(frozen=True)
class Commitment:
    id: str
    number: str
    vendor: str
    amount_usd: Decimal
    status: str


@dataclass(frozen=True)
class PurchaseOrder:
    po_number: str
    vendor_id: str
    amount_usd: Decimal
    status: str


@dataclass(frozen=True)
class ActivityDates:
    activity_id: str
    start: date
    finish: date
    total_float_days: int


def to_submittal(r: dict[str, Any]) -> Submittal:
    due = _pick(r, ("due_date", "required_date", "dueDate"), "due date", required=False)
    return Submittal(str(_pick(r, ("id", "submittal_id"), "id")), str(_pick(r, ("number", "submittal_number"), "number")),
                     str(_pick(r, ("title", "name"), "title")), str(_pick(r, ("status",), "status")),
                     parse_day(due, "due_date") if due else None, _pick(r, ("ball_in_court", "ballInCourt"), "ball", required=False))


def to_rfi(r: dict[str, Any]) -> Rfi:
    due = _pick(r, ("due_date", "dueDate"), "due date", required=False)
    return Rfi(str(_pick(r, ("id", "rfi_id"), "id")), str(_pick(r, ("number",), "number")), str(_pick(r, ("subject", "title"), "subject")),
               str(_pick(r, ("status",), "status")), parse_day(due, "due_date") if due else None)


def to_commitment(r: dict[str, Any]) -> Commitment:
    return Commitment(str(_pick(r, ("id",), "id")), str(_pick(r, ("number",), "number")), str(_pick(r, ("vendor", "vendor_name"), "vendor")),
                      parse_money(_pick(r, ("amount_usd", "grand_total", "amount"), "amount"), "amount"),
                      str(_pick(r, ("status",), "status")))


def to_po(r: dict[str, Any]) -> PurchaseOrder:
    return PurchaseOrder(str(_pick(r, ("po_number", "tranId", "EBELN", "id"), "po number")),
                         str(_pick(r, ("vendor_id", "entity", "LIFNR", "vendor"), "vendor")),
                         parse_money(_pick(r, ("amount_usd", "total", "NETWR", "amount"), "amount"), "amount"),
                         str(_pick(r, ("status",), "status")))


def to_activity(r: dict[str, Any]) -> ActivityDates:
    tf = _pick(r, ("total_float_days", "total_float", "totalFloat"), "total float")
    if isinstance(tf, bool) or isinstance(tf, float) and tf != int(tf):
        raise MappingError("total float must be whole days")
    return ActivityDates(str(_pick(r, ("activity_id", "id", "object_id"), "activity id")),
                         parse_day(_pick(r, ("start", "start_date", "planned_start"), "start"), "start"),
                         parse_day(_pick(r, ("finish", "finish_date", "planned_finish"), "finish"), "finish"), int(tf))


# ------------------------------------------------------------------------------------------------ mappings
@dataclass(frozen=True)
class SystemMapping:
    """Logical operation -> remote tool (+ OUR side-effect class). Override any of it for a customer's server."""

    system: str
    ops: tuple[OpSpec, ...]
    source: str = "default mapping; NOT verified against the vendor's live server"
    arg_names: dict[str, dict[str, str]] = field(default_factory=dict)  # op -> {logical arg: remote arg}


def _o(name: str, tool: str, se: str = "read_only", rec: str | None = None, perm: str = "update_record") -> OpSpec:
    return OpSpec(name, tool, se, rec, perm)  # type: ignore[arg-type]


def _po_ops(prefix: str = "") -> tuple[OpSpec, ...]:
    return (_o("get_purchase_order", f"{prefix}get_purchase_order"), _o("find_by_reference", f"{prefix}find_purchase_order_by_reference"),
            _o("create_po_draft", f"{prefix}create_purchase_order_draft", "draft", "find_by_reference"),
            _o("issue_po", f"{prefix}issue_purchase_order", "commit", "get_purchase_order", "issue_order"),
            _o("post_receipt", f"{prefix}post_goods_receipt", "commit", "find_receipt_by_reference"),
            _o("find_receipt_by_reference", f"{prefix}find_goods_receipt_by_reference"))


DEFAULT_MAPPINGS: dict[str, SystemMapping] = {
    "procore": SystemMapping("procore", (
        _o("list_submittals", "list_submittals"), _o("list_rfis", "list_rfis"), _o("list_commitments", "list_commitments"),
        _o("get_submittal", "get_submittal"),
        _o("update_submittal", "update_submittal", "commit", "get_submittal"),
        _o("find_rfi_by_reference", "find_rfi_by_reference"),
        _o("create_rfi", "create_rfi", "draft", "find_rfi_by_reference"))),
    "acc": SystemMapping("acc", (
        _o("list_submittals", "list_submittals"), _o("list_rfis", "list_rfis"), _o("find_rfi_by_reference", "find_rfi_by_reference"),
        _o("create_rfi", "create_rfi", "draft", "find_rfi_by_reference"))),
    "sap": SystemMapping("sap", _po_ops()),
    "netsuite": SystemMapping("netsuite", _po_ops()),
    "p6": SystemMapping("p6", (_o("get_activity_dates", "get_activities"),)),
}
STATUS_ISSUED = {"ISSUED", "RELEASED", "PENDING_RECEIPT"}


class ConstructionConnector(RemoteConnector):
    """One system of record behind a remote MCP endpoint (or, explicitly, a REST fallback)."""

    def __init__(self, system: str, scope: Scope, transport: Any, *, mapping: SystemMapping | None = None, via: str = "mcp", **kw: Any) -> None:
        if system not in SYSTEMS:
            raise ValueError(f"unknown system {system!r}")
        self.system, self.via = system, via
        self.mapping = mapping or DEFAULT_MAPPINGS[system]
        super().__init__(system, scope, transport, list(self.mapping.ops), **kw)

    # -- translation: logical args -> remote spelling; the idempotency key rides along as the external reference
    def translate(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any]:
        names = self.mapping.arg_names.get(op.name, {})
        out = {names.get(k, k): v for k, v in args.items()}
        if op.name in ("create_po_draft", "post_receipt", "create_rfi"):
            out[names.get("reference", "reference")] = key
        return out

    def reconcile_args(self, op: OpSpec, args: dict[str, Any], key: str) -> dict[str, Any]:
        if op.name == "issue_po":
            return {"po_number": args["po_number"]}
        if op.name == "update_submittal":
            return {"submittal_id": args["submittal_id"]}
        return {"reference": key}

    def parse_reconcile(self, op: OpSpec, payload: Any) -> dict[str, Any] | None:
        row = payload.get("result", payload) if isinstance(payload, dict) else None
        if isinstance(row, dict) and isinstance(row.get("items"), list):
            row = row["items"][0] if row["items"] else None
        if not isinstance(row, dict) or row.get("found") is False:
            return None
        if op.name == "issue_po":
            return {"external_ref": str(row.get("po_number") or row.get("id"))} if str(row.get("status", "")).upper() in STATUS_ISSUED else None
        if op.name == "update_submittal":
            return None  # only the caller knows the target status; resolved via act()'s pre-read below
        ref = row.get("external_ref") or row.get("po_number") or row.get("id") or row.get("number")
        return {"external_ref": str(ref), "raw": row} if ref else None

    async def _reconcile(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any] | None:
        if op.name == "update_submittal":
            if not args:
                return None
            try:
                cur = await self.read(op.reconcile or "get_submittal", {"submittal_id": args["submittal_id"]}, trace=trace)
            except Exception:  # noqa: BLE001 - cannot confirm -> caller keeps UNKNOWN
                return None
            row = cur.get("result", cur) if isinstance(cur, dict) else {}
            if str(row.get("status", "")).lower() == str(args.get("status", "")).lower() and row.get("status"):
                return {"external_ref": str(args["submittal_id"]), "raw": row}
            return None
        return await super()._reconcile(op, args, key, trace)

    # -- typed reads
    async def _rows(self, op: str, args: dict[str, Any], trace: TraceContext | None) -> list[dict[str, Any]]:
        p = await self.read(op, args, trace=trace)
        rows = p.get("items", p.get("result", p)) if isinstance(p, dict) else p
        if isinstance(rows, dict):
            rows = rows.get("items", [rows])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise MappingError(f"{self.system}/{op}: expected a list of records")
        return rows

    async def list_submittals(self, *, trace: TraceContext | None = None) -> list[Submittal]:
        return [to_submittal(r) for r in await self._rows("list_submittals", {"project_id": self.scope.project_id}, trace)]

    async def list_rfis(self, *, trace: TraceContext | None = None) -> list[Rfi]:
        return [to_rfi(r) for r in await self._rows("list_rfis", {"project_id": self.scope.project_id}, trace)]

    async def list_commitments(self, *, trace: TraceContext | None = None) -> list[Commitment]:
        return [to_commitment(r) for r in await self._rows("list_commitments", {"project_id": self.scope.project_id}, trace)]

    async def get_purchase_order(self, po_number: str, *, trace: TraceContext | None = None) -> PurchaseOrder:
        rows = await self._rows("get_purchase_order", {"po_number": po_number}, trace)
        if len(rows) != 1:
            raise MappingError(f"{self.system}: expected exactly one PO {po_number}, got {len(rows)}")
        return to_po(rows[0])

    async def get_activity_dates(self, activity_ids: list[str], *, trace: TraceContext | None = None) -> list[ActivityDates]:
        return [to_activity(r) for r in await self._rows("get_activity_dates", {"project_id": self.scope.project_id,
                                                                                 "activity_ids": activity_ids}, trace)]

    # -- effects (all go through act(): gate, idempotency, reconcile, UNKNOWN_OUTCOME)
    async def create_po_draft(self, *, idempotency_key: str, vendor_id: str, amount_usd: str, lines: list[dict[str, Any]],
                              trace: TraceContext | None = None) -> dict[str, Any]:
        parse_money(amount_usd, "amount_usd")
        return await self.act("create_po_draft", {"vendor_id": vendor_id, "amount_usd": amount_usd, "lines": lines,
                                                  "project_id": self.scope.project_id},
                              idempotency_key=idempotency_key, mode="DRAFT", trace=trace)

    async def issue_po(self, *, idempotency_key: str, po_number: str, amount_usd: str, trace: TraceContext | None = None) -> dict[str, Any]:
        parse_money(amount_usd, "amount_usd")
        return await self.act("issue_po", {"po_number": po_number, "amount_usd": amount_usd}, idempotency_key=idempotency_key,
                              mode="COMMIT", trace=trace)

    async def post_receipt(self, *, idempotency_key: str, po_number: str, lines: list[dict[str, Any]],
                           trace: TraceContext | None = None) -> dict[str, Any]:
        return await self.act("post_receipt", {"po_number": po_number, "lines": lines}, idempotency_key=idempotency_key,
                              mode="COMMIT", trace=trace)

    async def update_submittal(self, *, idempotency_key: str, submittal_id: str, status: str,
                               trace: TraceContext | None = None) -> dict[str, Any]:
        return await self.act("update_submittal", {"submittal_id": submittal_id, "status": status}, idempotency_key=idempotency_key,
                              mode="COMMIT", trace=trace)

    async def create_rfi(self, *, idempotency_key: str, subject: str, question: str, trace: TraceContext | None = None) -> dict[str, Any]:
        return await self.act("create_rfi", {"subject": subject, "question": question, "project_id": self.scope.project_id},
                              idempotency_key=idempotency_key, mode="DRAFT", trace=trace)


def amount_usd_of(args: dict[str, Any]) -> str | None:
    """``MandateGate(amount_of=...)``: the cents-exact USD amount an effect carries (None when it carries none)."""
    v = args.get("amount_usd")
    return None if v is None else str(parse_money(v, "amount_usd"))


def build_construction_connector(system: str, scope: Scope, *, mcp_client: Any | None = None, mcp_endpoint: str | None = None,
                                 rest_fallback: RestFallback | None = None, mapping: SystemMapping | None = None,
                                 allow_loopback: bool = False, credentials: Any = None, **kw: Any) -> ConstructionConnector:
    """MCP first. ``mcp_client`` (a configured ``RemoteMCPClient``) or ``mcp_endpoint`` (validated) selects the official/hosted
    MCP server; ``rest_fallback`` is accepted ONLY when no MCP endpoint is configured."""
    if mcp_client is not None or mcp_endpoint:
        if rest_fallback is not None:
            raise AdapterError("CONFIG", "configure an MCP endpoint OR a REST fallback, not both (no automatic failover for effects)")
        if mcp_client is None:
            from amber_connectors_sdk.remote_mcp import RemoteMCPClient
            mcp_client = RemoteMCPClient(system, [validate_endpoint(mcp_endpoint or "", allow_loopback=allow_loopback)],
                                         credentials=credentials)
        return ConstructionConnector(system, scope, McpTransport(mcp_client), mapping=mapping, via="mcp", **kw)
    if rest_fallback is None:
        raise AdapterError("CONFIG", f"{system}: no MCP endpoint and no REST fallback configured")
    m = mapping or DEFAULT_MAPPINGS[system]
    return ConstructionConnector(system, scope, RestTransport(rest_fallback, {o.remote_tool for o in m.ops}), mapping=m,
                                 via="rest_fallback", endpoints=[], **kw)
