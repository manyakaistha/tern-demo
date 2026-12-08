"""Inbound ``amber-computer`` MCP server (blueprint 5.1): the 9 job-handle tools Amber calls.

Every tool is ``async``, backed by the single-owner engine store, and returns an ``AmberEnvelope``
validated against both contract files (via ``amber_connectors_sdk.tools.register_tool``). Long work is
never held inside a request: tools return immediately with a job handle (E-45).

"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

import yaml
from amber_connectors_sdk.blobs import BlobIntegrityError
from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome, register_tool
from amber_harness.actor_context import CURRENT_ACTOR, bind_from_request
from amber_harness.budget_guard import BudgetExceeded, budget_ticket
from amber_harness.brand import PRODUCT_NAME
from amber_harness.core import EngineError
from amber_harness.engine import Engine, cancel_record
from amber_harness.events import canonical, sha256_hex
from amber_harness.ids import hitl_id_for
from amber_harness.mcp_pool import ContractMismatch, McpEndpoint
from amber_harness.planner.adaptive import adaptive_planner_opted_out, adaptive_planner_routes, plan_adaptive
from amber_harness.planner.catalog_planner import catalog_planner_enabled, compose_plan
from amber_harness.planner.goals import INTENT_CATALOG_NEEDS, goal_validator, parse_goal
from amber_harness.planner.steering import steer
from amber_harness.reports import verified_report
from amber_harness.templates import Template, TemplateError, compile_template
from amber_schemas.validate import contract_hash, registry
from mcp.server import MCPServer
from mcp.shared.subscriptions import ResourceUpdated
from mcp_types import ToolAnnotations

from amberd.autonomy import planner_router
from amberd.kill import USER_KILL, kill_warnings

SERVER = "amber-computer"
VERSION = "0.1.0"
INSTRUCTIONS = ("Amber Computer runs long-horizon procurement jobs durably. Call create_procurement_job (idempotent on "
                "client_request_id), then get_job_state; answer tickets with resolve_hitl_approval using the ticket's "
                "decision_nonce; push vendor mail/uploads with submit_external_event (deduped by dedupe_key). Every "
                "response is an AmberEnvelope with citations, confidence, hitl and cost telemetry.")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
IDEMPOTENT = ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, idempotentHint=False, destructiveHint=True, openWorldHint=False)


# Job types that exist only as eval fixtures: their templates carry sandbox recipients and no engine-level send
# gate, so public admission refuses them (R-25/R-65). Evals opt in explicitly via ``amberd serve --eval-fixtures``.
EVAL_ONLY_JOB_TYPES = frozenset({"rfq_round"})


def _hitl_trigger(open_hitl: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not open_hitl:
        return None
    return {"required": True, "hitl_id": open_hitl[0]["hitl_id"], "blocking": True,
            "reasons": [{"trigger_type": t["trigger_type"], "severity": t["severity"], "message": t["title"][:400],
                         "citation_ids": t.get("citation_ids", [])} for t in open_hitl]}


def build_server(engine: Engine, *, templates: dict[str, Template], servers_cfg: list[dict[str, Any]],
                 endpoints: dict[str, McpEndpoint] | None = None, allow_eval_fixtures: bool = False,
                 router: Any = "env") -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)
    if isinstance(router, str) and router == "env":  # an explicit router (or None) is for tests / embedding; default = env
        # per call: the larger model while Unrestricted mode is on for the caller's tenant (budget.wrap still guards it)
        router = planner_router(engine.store) if os.environ.get("AMBER_LLM_PROVIDERS") else None
    goal_schema = goal_validator()

    async def goal_spec_of(job_id: str) -> dict[str, Any]:
        return await engine.store.read(lambda c: json.loads(c.execute(
            "SELECT goal_spec FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]))

    async def require_job(job_id: str) -> None:
        if not await engine.store.read(lambda c: c.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone()):
            raise ToolFailure("NOT_FOUND", f"job {job_id} not found", job_id=job_id)

    # ------------------------------------------------------------------ intake: plan or honest tickets
    def has_template(jt: str) -> bool:
        return jt in templates and (allow_eval_fixtures or jt not in EVAL_ONLY_JOB_TYPES)

    def intake_plan(gs: dict[str, Any], dry_run: bool, composed: dict[str, Any] | None = None,
                    planner_note: dict[str, Any] | None = None, *, no_model: bool = False
                    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Compile the goal, or say exactly why it cannot be compiled: one MISSING_DATA ticket per unresolved field,
        or one capability-gap ticket for a job type with no template. Never guesses a plan (R-01/R-02).
        ``composed`` is a plan the flagged catalog planner already composed AND the deterministic validator accepted
        (#27 B, ``AMBER_CATALOG_PLANNER=1``); it is used only on the no-template branch. ``planner_note`` says why the
        planner declined, and is appended to the gap ticket. Both are None when the flag is off (the resume path too).
        ``no_model``: the adaptive planner is the default for this goal but no planner model is configured; the gap ticket
        says so instead of failing silently."""
        if not goal_schema.is_valid(gs):
            raise EngineError("INVALID_INPUT", "Goal does not satisfy the GoalSpec contract")
        jt = gs["job_type"]
        t = templates.get(jt) if (allow_eval_fixtures or jt not in EVAL_ONLY_JOB_TYPES) else None
        if t is None:
            if composed is not None:
                return composed, []
            return None, [_capability_gap_ticket(gs, planner_note, no_model=no_model)]
        try:
            return compile_template(t, gs, dry_run=dry_run, side_effecting_types=engine.side_effecting_types()), []
        except TemplateError as e:
            if not e.missing:  # a template defect, not a user field: refuse loudly rather than strand the job
                raise EngineError("INTERNAL", f"template {jt} cannot compile: {e}") from e
            return None, [_missing_field_ticket(t, gs, f) for f in sorted(e.missing)]

    def _missing_field_ticket(t: Template, gs: dict[str, Any], field_name: str) -> dict[str, Any]:
        return {"field": field_name, "title": f"Missing {field_name} for {t.job_type}",
                "question": (f"The goal \"{gs['objective'][:200]}\" was understood as {t.job_type}, but {field_name} "
                             f"could not be grounded in it. Resolve with decision=edit and constraint_patch "
                             f"{{\"{field_name}\": <value>}}; the plan is compiled on this same job once every "
                             "open field is answered. Nothing has been sent or ordered."),
                "detail": {"job_type": t.job_type}}

    def _capability_gap_ticket(gs: dict[str, Any], planner_note: dict[str, Any] | None = None, *,
                               no_model: bool = False) -> dict[str, Any]:
        jt = gs["job_type"]
        have = {f"{srv}.{tool}" for srv, tools in registry().items() for tool in tools}
        needed = INTENT_CATALOG_NEEDS.get(jt, [])
        missing = [op for op in needed if op not in have] or ["a job template covering this goal"]
        types = sorted(x for x in templates if allow_eval_fixtures or x not in EVAL_ONLY_JOB_TYPES)
        ticket = {"field": "capability_gap", "title": f"Capability gap: no catalog plan for job type {jt!r}",
                  "question": (f"{PRODUCT_NAME} cannot plan \"{gs['objective'][:200]}\" safely: missing catalog operations "
                               f"{missing}. Supported job types: {types}. Nothing was sent, ordered or recorded. "
                               "To reroute, resolve with decision=edit and constraint_patch "
                               "{\"job_type\": \"<supported type>\"}; otherwise reject to cancel this job."),
                  "detail": {"job_type": jt, "missing_operations": missing, "supported_job_types": types}}
        if planner_note is not None:  # flag on, and the catalog planner declined: say why, still no guessed plan
            why = "".join(f"; {e}" for e in planner_note["errors"][:3])
            ticket["question"] += f" The catalog planner produced no plan ({planner_note['outcome']}: {planner_note['detail']}{why})."
            ticket["detail"]["catalog_planner"] = planner_note
        if no_model:  # default adaptive route, but nothing to plan with: say exactly that (never a silent failure)
            ticket["title"] = f"Capability gap: no template and no planner model configured for job type {jt!r}"
            ticket["question"] += (" No job template matches this goal and no planner model is configured "
                                   "(AMBER_LLM_PROVIDERS is unset), so no plan was composed.")
            ticket["detail"]["planner"] = {"outcome": "PLANNER_UNAVAILABLE",
                                           "reason": "no template and no planner model configured"}
        return ticket

    engine.intake_planner = intake_plan

    # ------------------------------------------------------------------ create_procurement_job
    async def create_procurement_job(a: dict[str, Any]) -> ToolOutcome:
        overrides = dict(a.get("goal_overrides") or {})
        # #54: every harness-side model call below goes through the budget guard (job max_usd, project budget, unknown
        # prices), including an idempotent retry's calls, which are billed to (and checked against) the existing job.
        actor = CURRENT_ACTOR.get()
        guard = engine.budget_guard
        budget = await guard.begin(client_request_id=a["client_request_id"], max_usd=float(a.get("max_usd", 5.0)),
                                   scope=(actor.tenant_id, actor.project_id) if actor and actor.project_id else None)
        llm = budget.wrap(router)
        parked: BudgetExceeded | None = None
        try:
            gs, usage = await parse_goal(a["goal_text"], overrides, templates, llm)
        except BudgetExceeded as e:  # refused before any call: classify offline (no model) and park the job below
            parked = e
            gs, usage = await parse_goal(a["goal_text"], overrides, templates, None)
        if not goal_schema.is_valid(gs):
            raise ToolFailure("INVALID_INPUT", "Parsed goal does not satisfy the GoalSpec contract")
        if gs["job_type"] in EVAL_ONLY_JOB_TYPES and not allow_eval_fixtures:
            raise ToolFailure("INVALID_INPUT", f"job_type {gs['job_type']!r} is an eval fixture and is not available "
                                               "through public admission")
        dry_run = bool(a.get("dry_run"))
        composed, planned, adaptive = None, None, None
        no_template = not has_template(gs["job_type"])
        # A goal with no template goes to the adaptive planner BY DEFAULT when a planner model is configured
        # (AMBER_ADAPTIVE_PLANNER=0 opts out); with no model it gets a gap ticket that says so (no_model below).
        no_model = no_template and llm is None and not adaptive_planner_opted_out() and not catalog_planner_enabled()
        try:
            if parked is not None:
                raise parked
            if no_template and adaptive_planner_routes(llm):  # E7 adaptive planner: budget-guarded router, validated plan
                adaptive = await plan_adaptive(a["goal_text"], gs, llm, gate=engine.authority_gate(actor=actor.actor if actor else None,
                                                                                                  scope=actor),
                                               endpoints=endpoints, dry_run=dry_run,
                                               available_servers=None if endpoints is None else set(endpoints))
            elif no_template and catalog_planner_enabled():  # #27 B: explicit AMBER_CATALOG_PLANNER=1
                planned = await compose_plan(a["goal_text"], gs, llm, dry_run=dry_run,
                                             available_servers=None if endpoints is None else set(endpoints), endpoints=endpoints)
                composed = planned.plan
        except BudgetExceeded as e:
            parked = e
        if parked is not None:
            plan, tickets = None, [budget_ticket(parked)]
        elif adaptive is not None:
            plan, tickets = adaptive.plan, adaptive.tickets
        else:
            plan, tickets = intake_plan(gs, dry_run, composed, planned.note if planned is not None else None,
                                        no_model=no_model)
        unresolved = set() if parked is not None else (
            set(gs.get("unresolved_fields", [])) | {"job_type" if tk["field"] == "capability_gap" else tk["field"] for tk in tickets})
        if unresolved:
            gs["unresolved_fields"] = sorted(unresolved)
        job_id, created = await engine.create_job(goal_text=a["goal_text"], client_request_id=a["client_request_id"],
                                                  goal_spec=gs, max_usd=float(a.get("max_usd", 5.0)),
                                                  intake_tickets=tickets, dry_run=dry_run)
        if usage is not None:  # every live planner call is billed, including an idempotent retry's
            await engine.spans.observe_llm(job_id, "planner.goal", *usage)
        if planned is not None and planned.usage is not None:
            await engine.spans.observe_llm(job_id, "planner.catalog", *planned.usage)
        if adaptive is not None and adaptive.usage is not None:
            await engine.spans.observe_llm(job_id, "planner.adaptive", *adaptive.usage)
        budget.adopt(job_id)
        if parked is not None:
            await guard.emit_exceeded(job_id, parked)
        await guard.settle(job_id, budget.scope)  # BUDGET_WARNING / BUDGET_EXCEEDED from persisted spend
        if plan is not None:
            await engine.submit_plan(job_id, plan, if_absent=True)  # crash between create and plan => re-submitted
        st = await engine.job_state(job_id)
        result: dict[str, Any] = {"job_id": job_id, "created": created, "status": st["status"],
                                  "goal_spec": await goal_spec_of(job_id), "state_uri": f"amber://jobs/{job_id}"}
        has_plan_gate = await engine.store.read(lambda c: c.execute(
            "SELECT 1 FROM dag_nodes WHERE job_id=? AND node_id='hitl_plan'", (job_id,)).fetchone())
        if has_plan_gate:
            result["plan_hitl_id"] = hitl_id_for(job_id, "hitl_plan", 0, "")
        warnings = None if parked is None else [{"code": "BUDGET_EXCEEDED", "message": f"No model call was made ({parked.reason}); "
                                                 f"the job is parked with a ticket: {parked.detail}"}]
        return ToolOutcome(result=result, job_id=job_id, warnings=warnings)

    # ------------------------------------------------------------------ get_job_state
    async def get_job_state(a: dict[str, Any]) -> ToolOutcome:
        await require_job(a["job_id"])
        st = await engine.job_state(a["job_id"], a.get("include"))
        trig = _hitl_trigger(st["open_hitl"])
        # A user kill: get_job_state_out is frozen (no field for it), so it is said in the summary and the warnings
        warnings = None
        if st["status"] == "CANCELLED":
            warnings = kill_warnings(await engine.store.read(lambda c: cancel_record(c, a["job_id"]))) or None
        return ToolOutcome(result=st, job_id=a["job_id"], hitl=trig, status="NEEDS_HUMAN" if trig else "OK",
                           warnings=warnings)

    # ------------------------------------------------------------------ submit_external_event
    async def submit_external_event(a: dict[str, Any]) -> ToolOutcome:
        payload = dict(a["payload"])
        artifacts = list(payload.pop("artifacts", []))
        if a.get("job_id"):
            await require_job(a["job_id"])
        refs = a.get("artifact_refs", [])
        if refs:
            vault = (endpoints or {}).get("mcp-vault")
            if vault is None:
                raise ToolFailure("INVALID_INPUT", "artifact_refs require a configured mcp-vault endpoint")
            for ref in dict.fromkeys(refs):
                try:
                    env = await vault.call("vault_get", {"artifact_id": ref})
                except (ConnectorUnavailable, ContractMismatch) as exc:
                    raise ToolFailure("UPSTREAM_ERROR", str(exc), retryable=True) from exc
                if env["status"] != "OK":
                    error = env.get("error", {})
                    raise ToolFailure(error.get("code", "UPSTREAM_ERROR"), error.get("message", "Vault read failed"),
                                      retryable=error.get("retryable", False))
                result = env["result"]
                if result["artifact_id"] != ref:
                    raise ToolFailure("SCHEMA_VALIDATION_FAILED", "Vault returned a different artifact ID")
                try:
                    # Read by verified content address in the shared BlobStore.
                    # Never open a path supplied by the remote endpoint.
                    data = engine.store.blobs.get(ref)
                except FileNotFoundError as exc:
                    raise ToolFailure("NOT_FOUND", f"Vault blob is absent from the shared store: {ref}") from exc
                except BlobIntegrityError as exc:
                    raise ToolFailure("SCHEMA_VALIDATION_FAILED", "Vault blob failed its content hash check") from exc
                if len(data) != result["byte_size"]:
                    raise ToolFailure("SCHEMA_VALIDATION_FAILED", "Vault blob length disagrees with metadata")
                mime = result["mime_type"]
                kind = {
                    "application/pdf": "SOURCE_PDF",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "SOURCE_XLSX",
                }.get(mime, "SOURCE_EMAIL")
                artifacts.append({
                    "logical_name": result["logical_name"], "revision": result["revision"], "mime_type": mime,
                    "kind": kind, "meta": result["meta"], "content_b64": base64.b64encode(data).decode(),
                })
        r = await engine.submit_external_event(event_kind=a["event_kind"], dedupe_key=a["dedupe_key"], payload=payload,
                                               job_id=a.get("job_id"), artifacts=artifacts,
                                               actor=f"external:{a['event_kind']}")
        r.pop("_invalidation", None)
        return ToolOutcome(result=r, job_id=r["job_id"])

    # ------------------------------------------------------------------ resolve_hitl_approval
    async def resolve_hitl_approval(a: dict[str, Any]) -> ToolOutcome:
        from amberd.assistant_actions import resolve_hitl

        r = await resolve_hitl(
            engine, hitl_id=a["hitl_id"], decision_nonce=a["decision_nonce"], decision=a["decision"],
            resolved_by=a["resolved_by"], option_id=a.get("option_id"),
            comment=a.get("comment"), constraint_patch=a.get("constraint_patch"),
        )
        job_id = r.pop("job_id")
        return ToolOutcome(result=r, job_id=job_id)

    # ------------------------------------------------------------------ steer_job
    async def steer_job(a: dict[str, Any]) -> ToolOutcome:
        await require_job(a["job_id"])
        out = await steer(engine, a["job_id"], a["instruction"], bool(a.get("confirm")), a["requested_by"], router=router,
                          endpoints=endpoints, available_servers=None if endpoints is None else set(endpoints))
        return ToolOutcome(result=out, job_id=a["job_id"])

    # ------------------------------------------------------------------ get_verified_report
    async def get_verified_report(a: dict[str, Any]) -> ToolOutcome:
        await require_job(a["job_id"])
        return await verified_report(engine, a)

    # ------------------------------------------------------------------ replay_audit_trace
    async def replay_audit_trace(a: dict[str, Any]) -> ToolOutcome:
        await require_job(a["job_id"])
        r = await engine.audit_trace(a["job_id"], from_seq=a.get("from_seq", 0), to_seq=a.get("to_seq"),
                                     as_of_seq=a.get("as_of_seq"), limit=a.get("limit", 100))
        return ToolOutcome(result=r, job_id=a["job_id"])

    # ------------------------------------------------------------------ cancel_job
    async def cancel_job(a: dict[str, Any]) -> ToolOutcome:
        await require_job(a["job_id"])
        killed = USER_KILL.get()  # True only inside the REST kill route; never settable by an MCP caller
        r = await engine.cancel_job(a["job_id"], reason=a["reason"], requested_by=a["requested_by"],
                                    killed_by="user" if killed else None, refuse_terminal=killed)
        rec = r.pop("cancel", None)
        left, local = r.pop("drafts_left_in_place"), r.pop("drafts_discarded_local")
        comp, standing = r.pop("compensation_status", None), r.pop("standing_effects", None)  # E7 #41, ledger-derived
        reversed_ = r.pop("reversed_effects", None)
        warnings = kill_warnings(rec)  # the frozen cancel_job_out has no field for this: say what really happened as warnings
        if comp is not None and comp != "NO_EXTERNAL_EFFECTS":
            warnings.append({"code": comp, "message": f"Cancel made no provider call; standing effects: "
                             f"{standing or []}; reversed per ledger: {reversed_ or []}"})
        if left:
            warnings.append({"code": "DRAFTS_LEFT_IN_PLACE", "message": "Provider drafts were NOT voided or retracted "
                             f"(nothing was dispatched on cancel); they remain as drafts: {left}"})
        if local:
            warnings.append({"code": "DISCARDED_LOCAL", "message": f"{len(local)} local draft(s) discarded; no provider "
                             "call was made"})
        return ToolOutcome(result=r, job_id=a["job_id"], warnings=warnings or None)

    # ------------------------------------------------------------------ list_capabilities
    async def list_capabilities(a: dict[str, Any]) -> ToolOutcome:
        reg = registry()
        outbound = endpoints or {}
        servers = []
        for sc in servers_cfg:
            tools = sorted(reg.get(sc["server"], {}))
            servers.append({"server": sc["server"], "kind": sc["kind"], "tools": tools,
                            "healthy": sc["server"] in outbound and outbound[sc["server"]].healthy,
                            "contract_hash": sha256_hex(canonical({t: contract_hash(sc["server"], t) for t in tools}))})
        jt = [{"job_type": t.job_type, "description": t.description, "params": t.params} for t in templates.values()
              if allow_eval_fixtures or t.job_type not in EVAL_ONLY_JOB_TYPES]
        warnings = None if any(s["healthy"] for s in servers) else [
            {"code": "SPECIALISTS_OFFLINE", "message": "No specialist or connector endpoint is pinned."}]
        return ToolOutcome(result={"job_templates": jt, "servers": servers}, warnings=warnings)

    for name, fn, ann, desc in [
        ("create_procurement_job", create_procurement_job, IDEMPOTENT,
         "Create (or return) a durable job from a natural-language goal. Idempotent on client_request_id."),
        ("get_job_state", get_job_state, RO, "Job status, node counts, open HITL tickets (with nonces) and economics."),
        ("submit_external_event", submit_external_event, IDEMPOTENT,
         "Vendor email, upload, schedule update or addendum for a job; deduped by dedupe_key; revisions "
         "invalidate exactly the dependent nodes."),
        ("resolve_hitl_approval", resolve_hitl_approval, DESTRUCTIVE,
         "Approve, reject or edit a HITL ticket. The decision_nonce must be current, else STALE_NONCE."),
        ("steer_job", steer_job, DESTRUCTIVE, "Natural-language mid-flight steering (Wave 3)."),
        ("get_verified_report", get_verified_report, RO, "Verified bid tab / compliance / risk / award reports (Wave 3)."),
        ("replay_audit_trace", replay_audit_trace, RO, "Paged event log, plus folded state as of any sequence number."),
        ("cancel_job", cancel_job, DESTRUCTIVE, "Cancel a job. Never dispatches: drafts are discarded locally or left in place at the provider, never voided."),
        ("list_capabilities", list_capabilities, RO, "Job templates, specialists and connectors this server offers."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=ann,
                      bind_request=bind_from_request)

    @s.resource("amber://jobs/{job_id}", mime_type="application/json")
    async def job_resource(job_id: str) -> str:
        return json.dumps(await engine.job_state(job_id))

    async def push_job_updated(job_id: str, _result: dict[str, Any]) -> None:
        """Every committed cancel (a user kill included) publishes notifications/resources/updated for
        ``amber://jobs/{job_id}`` to ``subscriptions/listen`` streams; the resource then reads CANCELLED with the kill
        notice in its summary. Fire-and-forget (the SDK keeps no replay)."""
        bus = getattr(s, "_subscriptions", None)  # MCPServer's bus (the SDK's own Context publishes to it the same way)
        if bus is not None:
            await bus.publish(ResourceUpdated(uri=f"amber://jobs/{job_id}"))

    engine.cancel_listeners.append(push_job_updated)
    return s


def load_servers_cfg(path: Any) -> list[dict[str, Any]]:
    try:
        return list(yaml.safe_load(open(path).read())["servers"])
    except FileNotFoundError:
        return []
