"""One budget guard for every model call the harness side makes (#54).

Where it applies
  * harness-side planner calls (``parse_goal``, ``compose_plan``, ``plan_adaptive``, steering replans and anything else that
    calls a ``RoutedStructuredLLM``): the router is wrapped in ``GuardedLLM`` (``guard.begin(...)`` then ``.wrap``), which
    runs ``CallBudget.before`` ahead of the provider call and ``CallBudget.after`` with the usage that came back;
  * specialist nodes that use a model (``Engine._run_node`` -> ``check_node``): refused BEFORE dispatch once the budget is
    spent; a specialist's envelope usage is only known afterwards, so it counts toward spend from the next check on
    (``after_node`` also records it against the project exactly once per span).

What is checked
  * the JOB cap (``jobs.max_usd``) against spend rebuilt from persisted rows (``telemetry.job_spend``), so a restart cannot
    reset it;
  * the PROJECT cap (``amberd.identity.budgets.Budgets``) when identity is configured and the job's project is known;
  * PRICE: a model with no entry in the pricing table is never treated as $0. A provider whose model is known to be unpriced
    is refused before the call; usage that comes back unpriced is flagged (``cost_unavailable`` span) and refuses everything
    after it (reason ``PRICE_UNKNOWN``).

Stated limit: the pre-call check cannot know a call's size, so the cap can be overshot by at most the one call that was in
flight when it was crossed; after that nothing more is called (``BUDGET_EXCEEDED`` is then an event on the job).
"""
from __future__ import annotations
from amber_harness.brand import PRODUCT_NAME

import logging
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from amber_harness.context import NodeRejected
from amber_harness.events import DuplicateEvent, emit
from amber_harness.telemetry import Pricing, job_spend

log = logging.getLogger("amber.budget")

# Node types / specialist servers that call a model: the others (directory reads, timers, approvals) cost nothing to run.
MODEL_NODE_TYPES = frozenset({"procurement.quote"})
MODEL_SERVERS = frozenset({"mcp-bid-leveler", "mcp-spec-compliance"})
WARN_RATIO = Decimal("0.8")


class BudgetExceeded(NodeRejected):
    """A model call (or a node that makes one) was refused. ``reason``: JOB_BUDGET | PROJECT_BUDGET | PRICE_UNKNOWN."""

    def __init__(self, reason: str, detail: dict[str, Any]) -> None:
        super().__init__(f"BUDGET_EXCEEDED ({reason}): {detail}")
        self.reason, self.detail = reason, detail


def budget_ticket(exc: BudgetExceeded) -> dict[str, Any]:
    """The intake ticket a job opened while over budget carries (the job exists, parked, with nothing planned)."""
    why = {"JOB_BUDGET": "the job's max_usd is spent", "PROJECT_BUDGET": "the project's model budget is spent",
           "PRICE_UNKNOWN": "a model used has no price in the pricing table, so its cost cannot be bounded"}[exc.reason]
    return {"field": "budget_exceeded", "severity": "HIGH", "title": f"BUDGET_EXCEEDED: no model call was made ({exc.reason})",
            "question": (f"{PRODUCT_NAME} stopped before planning because {why} ({exc.detail}). No further model call is made for this "
                         "job. Nothing was sent, ordered or recorded. Reject to cancel the job; to continue, raise the budget "
                         "(or add the model's price) and create the job again."),
            "options": [{"option_id": "reject", "label": "Cancel job", "effect": "The job is cancelled"}],
            "detail": {"kind": "BUDGET_EXCEEDED", "reason": exc.reason, **exc.detail}}


def _usd(x: Any) -> Decimal:
    return Decimal(str(x))


class CallBudget:
    """The budget view of ONE inbound request (create, steer, ...): its job (if it exists yet), its cap and project."""

    def __init__(self, guard: BudgetGuard, *, job_id: str | None, cap_usd: Decimal | None, scope: tuple[str, str] | None) -> None:
        self.guard, self.job_id, self.cap_usd, self.scope = guard, job_id, cap_usd, scope
        self.pending_usd = Decimal(0)      # billed in this request but not yet persisted as a span
        self.unpriced = False
        self.refused: BudgetExceeded | None = None

    def wrap(self, router: Any) -> Any:
        return None if router is None else GuardedLLM(router, self)

    def adopt(self, job_id: str) -> None:
        """The job now exists: later checks read its persisted spend; ``pending_usd`` was persisted by the caller."""
        self.job_id, self.pending_usd = job_id, Decimal(0)

    async def _refuse(self, reason: str, detail: dict[str, Any]) -> None:
        exc = BudgetExceeded(reason, detail)
        self.refused = exc
        if self.job_id is not None:
            await self.guard.emit_exceeded(self.job_id, exc)
        raise exc

    async def pricing(self) -> Pricing | None:
        base = self.guard.engine.pricing
        if base is None:
            return None
        scope = self.scope or (self.guard.scope_of_job(self.job_id) if self.job_id else None)
        tenant = scope[0] if scope else "default"
        return await self.guard.engine.store.read(lambda c: base.effective(c, tenant))

    async def before(self, models: list[str]) -> None:
        g = self.guard
        if models:
            pricing = await self.pricing()
            bad = sorted(m for m in models if pricing is None or pricing.rates(m) is None)
            if bad:
                await self._refuse("PRICE_UNKNOWN", {"models": bad, "pricing_version": getattr(pricing, "version", None)})
        if self.unpriced:
            await self._refuse("PRICE_UNKNOWN", {"note": "an earlier call in this request returned usage with no known price"})
        spent, cap = self.pending_usd, self.cap_usd
        if self.job_id is not None:
            snap = await g.snapshot(self.job_id)
            if snap["unpriced"]:
                await self._refuse("PRICE_UNKNOWN", {"unpriced_calls": snap["unpriced"], "note": "persisted calls of unknown cost"})
            spent, cap = spent + _usd(snap["spent_usd"]), _usd(snap["max_usd"])
        if cap is not None and spent >= cap:
            await self._refuse("JOB_BUDGET", {"spent_usd": str(spent), "max_usd": str(cap)})
        scope = self.scope or (g.scope_of_job(self.job_id) if self.job_id else None)
        if g.project is not None and scope is not None:
            if (detail := g.project.exhausted(*scope)) is not None:
                await self._refuse("PROJECT_BUDGET", {"project": scope[1], **detail})
            try:
                g.project.check_model_call(*scope)
            except Exception as e:  # BudgetExhausted (amberd); anything else is a real error
                if type(e).__name__ != "BudgetExhausted":
                    raise
                await self._refuse("PROJECT_BUDGET", {"project": scope[1], **getattr(e, "detail", {})})

    async def after(self, usage: Any) -> None:
        """Account for a completed call. Usage with no calls (a replayed answer) costs nothing and says so."""
        if (getattr(usage, "replay", False) or not getattr(usage, "calls", 0)
                or not (usage.models or getattr(usage, "by_model", {}))):
            return
        g, model = self.guard, usage.models[0] if usage.models else "unknown"
        tokens = usage.input_tokens + usage.output_tokens + usage.cache_read_tokens + usage.cache_write_tokens
        pricing = await self.pricing()
        cost: Decimal | None = None
        amount = pricing.usage_cost(usage, provider=getattr(usage, "provider", None)) if pricing is not None else None
        if amount is not None:
            cost = _usd(amount)
            self.pending_usd += cost
        else:
            self.unpriced = True  # never $0: everything after this is refused until the model is priced
        scope = self.scope or (g.scope_of_job(self.job_id) if self.job_id else None)
        if g.project is not None and scope is not None:
            # tokens are real even when the price is unknown; the job is flagged above, so this $0 is not a cost claim
            g.project.record_usage(*scope, model=model, tokens=tokens, usd=cost if cost is not None else Decimal(0))


class GuardedLLM:
    """``StructuredLLM`` that runs the budget guard around the wrapped router. A refusal raises ``BudgetExceeded`` BEFORE
    the provider is called; the wrapped router (and so any provider) is never reached."""

    def __init__(self, inner: Any, budget: CallBudget) -> None:
        self.inner, self.budget = inner, budget

    def models(self) -> list[str]:
        providers = getattr(self.inner, "providers", None) or [self.inner]
        return sorted({m for p in providers if isinstance(m := getattr(p, "model", None), str)})

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> Any:
        await self.budget.before(self.models())
        result = await self.inner.complete(system=system, messages=messages, schema=schema)
        await self.budget.after(result.usage)
        return result


class BudgetGuard:
    def __init__(self, engine: Any, *, project: Any = None, scope_of_job: Callable[[str], tuple[str, str] | None] | None = None,
                 warn_ratio: Decimal = WARN_RATIO) -> None:
        self.engine, self.project, self.warn_ratio = engine, project, warn_ratio
        self._scope_of_job = scope_of_job

    def scope_of_job(self, job_id: str) -> tuple[str, str] | None:
        return self._scope_of_job(job_id) if self._scope_of_job else None

    async def snapshot(self, job_id: str) -> dict[str, Any]:
        return await self.engine.store.read(lambda c: job_spend(c, job_id))

    async def begin(self, *, client_request_id: str, max_usd: float, scope: tuple[str, str] | None = None,
                    tenant_id: str = "default") -> CallBudget:
        """Budget view for a create request. An idempotent retry carries the EXISTING job's spend and cap (a retry's model
        calls are billed to it), a first request starts from the requested cap with nothing spent."""
        jid = await self.engine.store.read(lambda c: (c.execute(
            "SELECT job_id FROM jobs WHERE tenant_id=? AND client_request_id=?", (tenant_id, client_request_id)).fetchone() or [None])[0])
        return CallBudget(self, job_id=jid, cap_usd=_usd(max_usd), scope=scope)

    def for_job(self, job_id: str) -> CallBudget:
        return CallBudget(self, job_id=job_id, cap_usd=None, scope=None)

    # ------------------------------------------------------------------ events
    async def _emit(self, job_id: str, event: str, payload: dict[str, Any], dedupe: str) -> bool:
        def tx(c: Any) -> bool:
            try:
                emit(c, job_id, event, payload=payload, dedupe_key=dedupe)
            except DuplicateEvent:
                return False
            return True
        return await self.engine.store.tx(tx)

    async def emit_exceeded(self, job_id: str, exc: BudgetExceeded) -> None:
        await self._emit(job_id, "BUDGET_EXCEEDED", {"reason": exc.reason, **exc.detail}, f"budget_exceeded:{job_id}:{exc.reason}")

    async def settle(self, job_id: str, scope: tuple[str, str] | None = None) -> None:
        """Emit BUDGET_WARNING at the warn ratio and BUDGET_EXCEEDED at the cap, from persisted spend (once per job)."""
        snap = await self.snapshot(job_id)
        spent, cap = _usd(snap["spent_usd"]), _usd(snap["max_usd"])
        if snap["unpriced"]:
            await self.emit_exceeded(job_id, BudgetExceeded("PRICE_UNKNOWN", {"unpriced_calls": snap["unpriced"]}))
        if cap <= 0 or spent >= cap:
            await self.emit_exceeded(job_id, BudgetExceeded("JOB_BUDGET", {"spent_usd": str(spent), "max_usd": str(cap)}))
        elif spent >= cap * self.warn_ratio:
            await self._emit(job_id, "BUDGET_WARNING", {"scope": "job", "spent_usd": str(spent), "max_usd": str(cap),
                                                         "ratio": str(self.warn_ratio)}, f"budget_warning:{job_id}:job")
        scope = scope or self.scope_of_job(job_id)
        if self.project is not None and scope is not None and (lim := self.project.limit(*scope)) is not None:
            used, used_tok = self.project.usage(*scope)
            if used >= lim["max_usd"] or used_tok >= lim["max_tokens"]:
                await self.emit_exceeded(job_id, BudgetExceeded("PROJECT_BUDGET", {
                    "project": scope[1], "used_usd": str(used), "max_usd": str(lim["max_usd"])}))
            elif used >= lim["max_usd"] * _usd(lim["warning_ratio"]) or used_tok >= lim["max_tokens"] * lim["warning_ratio"]:
                await self._emit(job_id, "BUDGET_WARNING", {"scope": "project", "project": scope[1], "used_usd": str(used),
                                                             "max_usd": str(lim["max_usd"])}, f"budget_warning:{job_id}:project")

    # ------------------------------------------------------------------ specialist nodes
    @staticmethod
    def node_uses_model(node_type: str, params: dict[str, Any]) -> bool:
        return node_type in MODEL_NODE_TYPES or (node_type == "mcp.call" and params.get("server") in MODEL_SERVERS)

    async def check_node(self, job_id: str, node_type: str, params: dict[str, Any]) -> None:
        """Refuse to dispatch a model-using specialist node when the budget is already spent (or a price is unknown)."""
        if not self.node_uses_model(node_type, params):
            return
        await CallBudget(self, job_id=job_id, cap_usd=None, scope=None).before([])

    async def after_node(self, job_id: str, node_id: str) -> None:
        """A node finished: count its specialists' reported usage against the project (once per span), then settle events."""
        scope = self.scope_of_job(job_id)
        if self.project is not None and scope is not None:
            rows = await self.engine.store.read(lambda c: c.execute(
                "SELECT span_id, json_extract(attrs,'$.specialist_usage.cost_usd'), json_extract(attrs,'$.specialist_usage.input_tokens'),"
                " json_extract(attrs,'$.specialist_usage.output_tokens'), json_extract(attrs,'$.specialist_usage.models')"
                " FROM telemetry_spans WHERE trace_id=? AND node_id=? AND span_kind='MCP_CALL'"
                " AND COALESCE(json_extract(attrs,'$.specialist_usage.llm_calls'),0)>0"
                " AND COALESCE(json_extract(attrs,'$.specialist_usage.replay'),0)=0", (job_id, node_id)).fetchall())
            for span_id, cost, tin, tout, models in rows:
                self.project.record_usage_once(span_id, *scope, model=f"specialist{models or ''}", tokens=int(tin or 0) + int(tout or 0),
                                               usd=_usd(cost) if cost is not None else Decimal(0))
        await self.settle(job_id)
