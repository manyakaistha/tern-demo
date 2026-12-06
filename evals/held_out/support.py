"""Support for the E7 held-out suite: deterministic in-process specialists, a real engine over real SQLite / SandboxMail,
the E1 mandate gate adapter, and the replay router. No network, no model, no provider key.

The "specialists" here serve fixed JSON through the SAME ``McpCall`` handler and the SAME ``McpEndpoint.call`` shape the
real MCP endpoints use, so the harness code under test (planner, validator, engine, ledger, receipts) is the real thing;
only the read tools' data is a fixture.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.llm import structured_llm_from_env
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import McpCall
from amber_harness.planner.authority import AuthorityDenied
from amber_harness.store import HarnessStore

REPLAY_DIR = Path(__file__).resolve().parent / "replay"
SERVERS = {"mcp-erp", "mcp-vendor-intel", "mcp-schedule", "mcp-email"}

VENDORS = [
    {"vendor_id": "V-A", "name": "Apex Switchgear", "rfq_email": "bids@apex.example", "prequalified": True, "status": "ACTIVE"},
    {"vendor_id": "V-B", "name": "Bolt Electric", "rfq_email": "bids@bolt.example", "prequalified": True, "status": "ACTIVE"},
]
PARTIES = [
    {"role": "Project Manager", "name": "Pat", "email": "pat@owner.example"},
    {"role": "Superintendent", "name": "Sam", "email": "sam@gc.example"},
]


class FixtureEndpoint:
    """``McpEndpoint``-shaped: ``server``, ``breaker_open`` and ``async call(tool, args)`` returning an OK envelope."""

    breaker_open = False

    def __init__(self, server: str, data: dict[str, Any]) -> None:
        self.server, self.data, self.calls = server, data, []

    async def call(self, tool: str, args: dict[str, Any], *, parent_span_id: str | None = None) -> dict[str, Any]:
        self.calls.append((tool, dict(args)))
        result = self.data[tool](args) if callable(self.data.get(tool)) else self.data[tool]
        return {"status": "OK", "result": result, "citations": [], "warnings": []}


def default_data(*, vendor_need_date: str = "2027-01-15") -> dict[str, dict[str, Any]]:
    """Specialist data. ``vendor_need_date`` is what the vendor-intel history says the need date is (scenario C makes it
    disagree with the schedule)."""
    return {
        "mcp-erp": {"list_vendors": {"vendors": VENDORS}, "list_project_parties": {"parties": PARTIES}},
        "mcp-vendor-intel": {
            "vendor_history": lambda a: {"vendor_id": a["vendor_id"], "on_time_rate": 0.91, "stated_need_date": vendor_need_date},
            "financial_flags": lambda a: {"vendor_id": a["vendor_id"], "flags": []}},
        "mcp-schedule": {"need_date": lambda a: {"package_id": a["package_id"], "need_date": "2026-12-20"},
                         "get_schedule": {"tasks": []}},
    }


class World:
    def __init__(self, tmp: Path, *, data: dict[str, dict[str, Any]] | None = None, clock: SimClock | None = None,
                 mail: SandboxMail | None = None, connectors_extra: dict[str, Any] | None = None) -> None:
        self.tmp = tmp
        self.endpoints = {s: FixtureEndpoint(s, d) for s, d in (data or default_data()).items()}
        self.clock = clock or SimClock()
        self.mail = mail or SandboxMail(tmp / "mail.db")
        self.connectors = {"email": self.mail, **(connectors_extra or {})}
        self.engine = self._engine()

    def _engine(self) -> Engine:
        return Engine(HarnessStore(self.tmp / "harness.db"), handlers={**BUILTIN_HANDLERS, "mcp.call": McpCall(self.endpoints)},
                      connectors=self.connectors, clock=self.clock, retry_base_seconds=0.01)

    async def restart(self) -> Engine:
        """Simulate a process restart: drop the engine (releases the store lock), open a fresh one on the same files."""
        await self.engine.close()
        self.engine = self._engine()
        await self.engine.start()
        return self.engine

    def mail_count(self) -> int:
        c = sqlite3.connect(self.tmp / "mail.db")
        try:
            return c.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0]
        finally:
            c.close()

    def mail_rows(self) -> list[tuple]:
        c = sqlite3.connect(self.tmp / "mail.db")
        try:
            return c.execute("SELECT to_addrs, subject, body_text FROM mail_messages ORDER BY rowid").fetchall()
        finally:
            c.close()

    async def close(self) -> None:
        await self.engine.close()
        self.mail.close()


class MandateGate:
    """Adapter from the E1 server-side authorizer (``amberd.identity.mandates.Authorizer``) to the planner's
    ``AuthorityGate`` protocol: RBAC for ``permits``, ``authorize_action`` (mandates) for effects."""

    _PERM = {"read_only": "READ", "draft": "UPDATE_RECORD", "external_send": "SEND_MESSAGE", "commit": "ISSUE_ORDER"}

    def __init__(self, authorizer: Any, principal: Any, project_id: str) -> None:
        self.az, self.principal, self.project_id = authorizer, principal, project_id

    def permits(self, side_effect: str) -> bool:
        from amberd.identity.models import Permission
        roles = self.az.store.roles_for(self.principal.tenant_id, self.principal.user_id, self.project_id)
        return Permission[self._PERM[side_effect]] in self.az.rbac.permissions(roles)

    def authorize_effect(self, action: str, recipients: list[str], amount_usd: str | None = None) -> None:
        from amberd.identity.models import ActionSpec, AuthorizationError, Permission
        try:
            self.az.authorize_action(self.principal, self.project_id,
                                     ActionSpec(Permission(action), tuple(recipients), amount_usd))
        except AuthorizationError as e:
            raise AuthorityDenied(e.code, e.message) from e


def replay_router(monkeypatch: Any, replay_dir: Path = REPLAY_DIR) -> Any:
    """The planner router = the Anthropic provider reading ONLY the committed replay dir; no key can make it go live."""
    from amber_specialist_common.llm import MODEL
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AMBER_LLM_RECORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_LLM_PROVIDERS", "anthropic")
    monkeypatch.setenv("AMBER_ANTHROPIC_MODEL", MODEL)
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(replay_dir))
    return structured_llm_from_env()


def j(**kw: Any) -> str:
    return json.dumps(kw, sort_keys=True)


class Identity:
    """A real E1 identity world: one tenant/project, a project manager and an auditor, one mandate (default: Pat and Sam)."""

    NOW = 1_800_000_000.0

    def __init__(self, allowed: set[str] | None = None) -> None:
        from amberd.identity.mandates import Authorizer
        from amberd.identity.models import Permission, Role
        from amberd.identity.store import IdentityStore

        self.store = IdentityStore(clock=lambda: self.NOW)
        self.az = Authorizer(self.store)
        self.tenant = self.store.create_tenant("Acme", "tA")
        self.project = self.store.create_project("tA", "Alpha", "pAlpha")

        def user(name: str, role: Any) -> Any:
            uid = self.store.create_user("tA", name, f"{name}@x.example")
            self.store.grant("tA", uid, "pAlpha", role)
            return self.store.authenticate_api_key(self.store.issue_api_key("tA", uid))

        self.pm = user("pm", Role.PROJECT_MANAGER)
        self.auditor = user("aud", Role.AUDITOR)
        self.mandate = self.az.create_mandate(
            self.pm, "pAlpha", action_types={Permission.SEND_MESSAGE}, allowed_recipients=allowed or {"pat@owner.example", "sam@gc.example"},
            max_usd="0.00", expires_at=self.NOW + 86_400 * 365)

    def gate(self, who: str = "pm") -> MandateGate:
        return MandateGate(self.az, self.pm if who == "pm" else self.auditor, "pAlpha")
