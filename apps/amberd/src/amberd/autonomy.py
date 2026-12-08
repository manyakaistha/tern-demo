"""Unrestricted mode: the workspace flag, the larger model it selects, and the auto-resolver for approval tickets.

One flag per tenant (``""`` in local mode) in the assistant store's ``assistant_settings``; every change is logged in
``assistant_settings_log`` and, with an identity store, in its ``audit_actors``. Automatic decisions are attributed to
``script:unrestricted-mode`` (``core.actor_label`` keeps the ``script:`` prefix, so events and dispatch receipts say
``script:unrestricted-mode``, never ``human:...``).

Identity mode (``AMBER_IDENTITY_DB``): the dispatch mandate gates (``outbound.IdentityMandateGate``,
``construction.check_issue_order``) refuse every approver that is not a provisioned ``user:`` principal
(``APPROVER_NOT_A_USER``), so a script-approved send or PO issue would be approved and then refused at dispatch. There the
sanctioned approver is the user who turned the mode on: the auto-resolver re-checks that user's APPROVE_ACTION on the
job's project for every ticket, resolves as that user with the comment naming the automation, and writes an
``assistant.auto_approve`` audit row by ``script:unrestricted-mode``.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any
from weakref import WeakKeyDictionary

from amber_harness import core
from amber_harness.actor_context import CURRENT_ACTOR
from amber_harness.clock import iso

from amberd import assistant_actions as workflow, assistant_store as db
from amberd.assistant_providers import router_model

log = logging.getLogger(__name__)

KEY = "unrestricted"
ACTOR = "script:unrestricted-mode"
AUTO_TRIGGERS = ("IRREVERSIBLE_ACTION", "EVIDENCE_CONFLICT", "SCHEDULE_RISK")
INTERVAL = 2.0
_DECLINE = frozenset({"reject", "stop", "cancel"})
# A reconciliation ticket asks a person for a fact (was the uncertain send delivered?), like MISSING_DATA.
_NEEDS_A_FACT = frozenset({"confirm_delivered", "confirm_not_delivered"})
_FLAGS: WeakKeyDictionary[Any, dict[str, bool]] = WeakKeyDictionary()  # store -> {tenant: on}, refreshed on every read


def remember(store: Any, tenant: str, on: bool) -> None:
    _FLAGS.setdefault(store, {})[tenant] = on


def cached(store: Any, tenant: str = "") -> bool:
    """Last known flag for ``tenant`` (the planner router decides synchronously, before its budget check)."""
    return _FLAGS.get(store, {}).get(tenant, False)


def view(row: Any) -> dict[str, Any]:
    return {"unrestricted": bool(row and row["value"] == "1"),
            "updated_by": row["updated_by"] if row else None, "updated_at": row["updated_at"] if row else None}


def comment(enabled_by: str | None) -> str:
    return f"Approved automatically: Unrestricted mode (enabled by {enabled_by or 'unknown'})"


def change(c: Any, tenant: str, on: bool, by: str, *, acknowledged: bool) -> dict[str, Any]:
    """Write the flag and its log row in one transaction; returns the previous view."""
    before = view(db.setting(c, tenant, KEY))
    now = time.time()
    db.put_setting(c, tenant, KEY, "1" if on else "0", by, now)
    c.execute("INSERT INTO assistant_settings_log VALUES (?, ?, ?, ?, ?, ?)",
              (tenant, KEY, "1" if on else "0", by, now, json.dumps({"acknowledged": acknowledged,
                                                                    "previous": before["unrestricted"]})))
    return before


def pick_option(options: Any) -> str | None:
    """The recommended option when one is marked, else the first that does not decline, else the first."""
    if not isinstance(options, list) or not options:
        return None
    ids = [o for o in options if isinstance(o, dict) and isinstance(o.get("option_id"), str)]
    marked = next((o for o in ids if o.get("recommended") is True), None)
    chosen = marked or next((o for o in ids if o["option_id"] not in _DECLINE), ids[0] if ids else None)
    return chosen["option_id"] if chosen else None


# ------------------------------------------------------------------------------------------------ planner model
def structured_llm(unrestricted: bool) -> Any:
    """``structured_llm_from_env()``, with the unrestricted model names when ``unrestricted`` (CLI providers unchanged)."""
    from amber_harness.llm import (AnthropicStructuredLLM, OpenAICompatibleStructuredLLM, RoutedStructuredLLM,
                                   structured_llm_from_env)

    router = structured_llm_from_env()
    if not unrestricted:
        return router
    swapped = []
    for p in router.providers:
        if isinstance(p, AnthropicStructuredLLM):
            p = AnthropicStructuredLLM(model=router_model("anthropic", True))
        elif isinstance(p, OpenAICompatibleStructuredLLM):
            p = OpenAICompatibleStructuredLLM(model=router_model("openai", True), base_url=p.base_url, api_key=p.api_key)
        swapped.append(p)
    return RoutedStructuredLLM(swapped)


class PlannerRouter:
    """The planner's router, choosing the standard or the unrestricted router per call from the caller's tenant flag.
    ``GuardedLLM`` reads ``providers`` to price the call before ``complete``, so the budget guard prices the model that
    will actually be called."""

    def __init__(self, store: Any, standard: Any, unrestricted: Any) -> None:
        self.store, self.standard, self.unrestricted = store, standard, unrestricted

    def current(self) -> Any:
        actor = CURRENT_ACTOR.get()
        return self.unrestricted if cached(self.store, actor.tenant_id if actor else "") else self.standard

    @property
    def providers(self) -> list[Any]:
        return self.current().providers

    def models(self) -> list[str]:
        return self.current().models()

    def with_budget(self, budget: Any) -> Any:
        from amber_harness.budget_guard import GuardedLLM
        return GuardedLLM(self, budget)

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> Any:
        return await self.current().complete(system=system, messages=messages, schema=schema)


def planner_router(store: Any) -> PlannerRouter:
    return PlannerRouter(store, structured_llm(False), structured_llm(True))


# ------------------------------------------------------------------------------------------------ auto-resolver
def _flags(c: Any) -> dict[str, Any]:
    return {row["tenant"]: row for row in db.settings(c, KEY)}


async def resolve_tick(engine: Any, *, identity_store: Any = None, authorizer: Any = None) -> list[dict[str, Any]]:
    """One pass: approve every OPEN ticket of an auto-approvable trigger type whose tenant has the flag on. Re-checks the
    ticket (OPEN, job not CANCELLED, node not STALE/CANCELLED, evidence current) and the flag inside the resolving
    transaction, so a kill or a switch-off that commits first always wins. Never raises for one ticket."""
    flags = await engine.store.read(_flags)
    for tenant, row in flags.items():
        remember(engine.store, tenant, row["value"] == "1")
    if not any(row["value"] == "1" for row in flags.values()):
        return []
    marks = ",".join("?" * len(AUTO_TRIGGERS))
    tickets = await engine.store.read(lambda c: [dict(r) for r in c.execute(
        f"SELECT hitl_id, job_id, options FROM hitl_requests WHERE status='OPEN' AND trigger_type IN ({marks})"
        " ORDER BY created_at, hitl_id", AUTO_TRIGGERS)])
    done = []
    for ticket in tickets:
        try:
            result = await _resolve_one(engine, ticket, identity_store, authorizer)
        except Exception:
            log.exception("Unrestricted mode could not resolve %s; retrying next tick", ticket["hitl_id"])
            continue
        if result is not None:
            done.append(result)
    return done


async def _resolve_one(engine: Any, ticket: dict[str, Any], identity_store: Any, authorizer: Any) -> dict[str, Any] | None:
    options = json.loads(ticket["options"] or "null")
    if any(isinstance(o, dict) and o.get("option_id") in _NEEDS_A_FACT for o in options or []):
        return None
    tenant, project = "", None
    if identity_store is not None:
        scope = identity_store.resource_scope("job", ticket["job_id"])
        if scope is None:
            return None
        tenant, project = scope["tenant_id"], scope["project_id"]
    flag = await engine.store.read(lambda c: db.setting(c, tenant, KEY))
    if not flag or flag["value"] != "1":
        return None
    enabled_by = flag["updated_by"]
    resolved_by = ACTOR
    if identity_store is not None:
        if not _may_approve(identity_store, authorizer, enabled_by, tenant, project):
            return None
        resolved_by = enabled_by
    option = pick_option(options)

    def resolve(c: Any) -> dict[str, Any] | None:
        row = c.execute("SELECT * FROM hitl_requests WHERE hitl_id=?", (ticket["hitl_id"],)).fetchone()
        current = db.setting(c, tenant, KEY)
        if (row is None or row["trigger_type"] not in AUTO_TRIGGERS or not current or current["value"] != "1"
                or workflow.ticket_binding(c, row) is None):
            return None
        return core.resolve_hitl(
            c, hitl_id=row["hitl_id"], decision_nonce=row["decision_nonce"], decision="approve", resolved_by=resolved_by,
            option_id=option, comment=comment(current["updated_by"]), now=iso(engine.clock.now()),
            intake_planner=engine.intake_planner, known_types=set(engine.handlers),
            side_effecting_types=engine.side_effecting_types(),
        )

    result = await engine._tx(resolve)  # _tx wakes the scheduler: the released step runs next
    if result is not None:
        log.warning("Unrestricted mode approved %s (job %s) as %s", ticket["hitl_id"], ticket["job_id"], resolved_by)
        if identity_store is not None:
            identity_store.audit(ACTOR, "assistant.auto_approve", result["status"], tenant_id=tenant, project_id=project,
                                 detail={"hitl_id": ticket["hitl_id"], "job_id": ticket["job_id"], "on_behalf_of": enabled_by})
    return result


def _may_approve(identity_store: Any, authorizer: Any, actor: str | None, tenant: str, project: str | None) -> bool:
    from amberd.identity.mandates import Authorizer
    from amberd.identity.models import ActionSpec, AuthorizationError, Permission, Principal

    if not actor or not actor.startswith("user:") or not project:
        return False
    principal = Principal(actor=actor, tenant_id=tenant, user_id=actor.removeprefix("user:"), auth_method="unrestricted-mode")
    try:
        (authorizer or Authorizer(identity_store)).authorize_action(principal, project, ActionSpec(Permission.APPROVE_ACTION))
    except AuthorizationError:
        return False
    return True
