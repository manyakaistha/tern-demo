"""Connector Protocols (FROZEN shared surface for Wave 2; change only via coordinator).

The harness ledger talks to every side-effecting system through ``LedgeredConnector``:

* ``act`` performs the action carrying the ledger's ``idempotency_key``; the provider MUST dedupe
  on that key (a second call with the same key returns the original result, never a 2nd effect);
* ``lookup`` answers "did an action with this key already happen?" and is called by the ledger
  **before any re-send** of a PREPARED entry after a crash (reconcile).

Each returns a JSON-able dict that includes ``external_ref`` (Message-ID, PO number, ...).
Domain-specific methods (``send_email``, ``create_po_draft``, ...) mirror the ``*_in``/``*_out``
defs of ``tools.schema.json`` so the MCP servers in ``servers/`` are thin wrappers.
"""
from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

Mode = Literal["DRAFT", "COMMIT"]


class ConnectorUnavailable(RuntimeError):
    """Transient provider failure (503/timeout). The ledger retries with the SAME key."""

    def __init__(self, message: str = "connector unavailable", retry_after_ms: int | None = None):
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


@runtime_checkable
class LedgeredConnector(Protocol):
    name: str

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: Mode) -> dict[str, Any]:
        """Perform ``action`` once per key. Returns a dict containing ``external_ref``."""
        ...

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        """Return the stored result for ``idempotency_key`` (with ``external_ref``) or ``None``."""
        ...


@runtime_checkable
class EmailConnector(LedgeredConnector, Protocol):
    """``mcp-email``: send_email / lookup_send / list_inbound (tools.schema.json)."""

    async def send_email(self, *, idempotency_key: str, to_addrs: list[str], subject: str, body_text: str,
                         mode: Mode, thread_id: str | None = None, in_reply_to: str | None = None,
                         attachment_artifact_ids: list[str] | None = None) -> dict[str, Any]: ...

    async def lookup_send(self, *, idempotency_key: str) -> dict[str, Any]: ...


# --------------------------------------------------------------------------------------------------
# amber.mcp.v1: versioned MCP interface + capability metadata (E3, features 56/57).
#
# The catalog below is a DECLARATION made by E3 for the tools in ``tools.schema.json``'s
# ``x-tool-registry``; it is not read from, and not enforced by, the individual server modules
# (tests assert catalog <-> contract parity so drift fails CI). Reconciliation = "a read-only lookup
# tool exists that answers 'did this idempotency_key already take effect?'".
# --------------------------------------------------------------------------------------------------
from dataclasses import dataclass  # noqa: E402

PROTOCOL_VERSION = "amber.mcp.v1"
PROTOCOL_HEADER = "amber-mcp-protocol"
SideEffect = Literal["read_only", "draft", "external_send", "commit"]
Idempotency = Literal["natural", "key_required", "none"]
SIDE_EFFECTS: tuple[str, ...] = ("read_only", "draft", "external_send", "commit")

PERMISSION_BY_SIDE_EFFECT: dict[str, str] = {
    "read_only": "amber.mcp.read", "draft": "amber.mcp.draft",
    "external_send": "amber.mcp.send", "commit": "amber.mcp.commit",
}

# Backward-compatibility rules for ``amber.mcp.v1`` (published verbatim in the manifest).
COMPATIBILITY_RULES: tuple[str, ...] = (
    "Within amber.mcp.v1 a tool's input schema may only gain OPTIONAL properties; removing/renaming a property, "
    "narrowing a type or adding a required property requires a new protocol version (amber.mcp.v2).",
    "Output (result) schemas may gain properties; consumers MUST ignore unknown properties; existing properties "
    "keep their meaning and type.",
    "A tool's side_effect class may only move toward LESS risk within v1 (commit > external_send > draft > read_only); "
    "increasing it is a breaking change.",
    "Tools are never silently removed: deprecate in one minor manifest revision before removal in the next major.",
    f"Clients send their expected protocol in the '{PROTOCOL_HEADER}' header; a server that does not speak it "
    "answers UNSUPPORTED_PROTOCOL rather than guessing.",
)


@dataclass(frozen=True)
class ToolCapability:
    server: str
    tool: str
    side_effect: SideEffect
    idempotency: Idempotency
    reconcile_tool: str | None = None  # read-only lookup tool answering "did this key already take effect?"

    @property
    def required_permission(self) -> str:
        return PERMISSION_BY_SIDE_EFFECT[self.side_effect]

    @property
    def supports_reconciliation(self) -> bool:
        return self.reconcile_tool is not None

    def metadata(self) -> dict[str, Any]:
        return {"server": self.server, "tool": self.tool, "side_effect": self.side_effect,
                "required_permission": self.required_permission, "idempotency": self.idempotency,
                "supports_reconciliation": self.supports_reconciliation, "reconcile_tool": self.reconcile_tool}


def _caps(server: str, rows: dict[str, tuple]) -> dict[tuple[str, str], ToolCapability]:
    return {(server, t): ToolCapability(server, t, *spec) for t, spec in rows.items()}


_RO = ("read_only", "natural")
CAPABILITY_CATALOG: dict[tuple[str, str], ToolCapability] = {
    **_caps("amber-computer", {
        "create_procurement_job": ("draft", "key_required"), "get_job_state": _RO,
        "submit_external_event": ("draft", "key_required"),
        "resolve_hitl_approval": ("commit", "key_required"), "steer_job": ("draft", "key_required"),
        "get_verified_report": _RO, "replay_audit_trace": _RO, "cancel_job": ("draft", "key_required"),
        "list_capabilities": _RO}),
    **_caps("mcp-doc-parser", {t: _RO for t in ("parse_document", "parse_email", "parse_xlsx", "get_block")}),
    **_caps("mcp-bid-leveler", {t: _RO for t in ("extract_quote", "level_bids", "diff_revisions")}),
    **_caps("mcp-spec-compliance", {t: _RO for t in ("extract_requirements", "check_compliance")}),
    **_caps("mcp-schedule-risk", {t: _RO for t in ("forecast_delivery", "critical_path", "impact_on_successors")}),
    **_caps("mcp-email", {"send_email": ("external_send", "key_required", "lookup_send"), "lookup_send": _RO,
                          "list_inbound": _RO}),
    # E2 (#36): mailbox reads are read-only; assigning/dismissing a quarantined message changes Amber state only
    # (never sends), keyed by its quarantine_id, so it is classed like cancel_job.
    **_caps("mcp-gmail", {"gmail_sync_status": _RO, "gmail_list_messages": _RO, "gmail_get_message": _RO,
                          "gmail_list_quarantine": _RO, "gmail_project_history": _RO,
                          "gmail_assign_quarantine": ("draft", "key_required")}),
    **_caps("mcp-erp", {
        "list_vendors": _RO, "get_budget": _RO, "list_submittals": _RO, "list_project_parties": _RO,
        "lookup_effect": _RO, "create_rfq": ("draft", "key_required", "lookup_effect"),
        "record_quote": ("draft", "key_required", "lookup_effect"),
        "create_po_draft": ("draft", "key_required", "lookup_effect"),
        "void_po": ("commit", "key_required", "lookup_effect"),
        "update_submittal": ("commit", "key_required", "lookup_effect"),
        # E6 (#40) PO lifecycle, exposed only with --enable-lifecycle: issuing/amending a PO commits an order;
        # recording an ack/delivery/exception resolution changes ERP records only.
        "issue_po": ("commit", "key_required", "lookup_effect"), "amend_po": ("commit", "key_required", "lookup_effect"),
        "record_supplier_ack": ("draft", "key_required"), "record_delivery": ("draft", "key_required"),
        "resolve_po_exception": ("draft", "key_required"), "get_po": _RO}),
    **_caps("mcp-vault", {"vault_put": ("draft", "key_required"), "vault_get": _RO, "vault_versions": _RO,
                          "vault_supersede": ("commit", "key_required")}),
    **_caps("mcp-schedule", {"get_task": _RO, "need_date": _RO, "get_schedule": _RO, "lookup_proposal": _RO,
                             "propose_update": ("draft", "key_required", "lookup_proposal")}),
    **_caps("mcp-notify", {t: ("external_send", "key_required") for t in ("post_ticket", "update_ticket", "post_summary")}),
    **_caps("mcp-vendor-intel", {t: _RO for t in ("vendor_history", "registry_check", "financial_flags")}),
}
