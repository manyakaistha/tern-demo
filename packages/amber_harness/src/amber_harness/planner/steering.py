"""Parse steering conservatively and apply a core invalidation in one transaction."""
from __future__ import annotations

import json
import re
from datetime import date

from amber_connectors_sdk.tools import ToolFailure

from amber_harness import core
from amber_harness.brand import PRODUCT_NAME
from amber_harness.budget_guard import BudgetExceeded
from amber_harness.planner.adaptive import MAX_PLAN_REVISIONS, adaptive_planner_enabled, plan_adaptive

_DATE = re.compile(r"\b(?:need(?:-by)? date|required on[- ]site date)\b", re.I)
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
_HOLD = re.compile(r"\bhold\s+(?:vendor\s+)?([\w-]+)", re.I)
_NEGOTIATE = re.compile(r"\bnegotiat\w*\s+(?:with\s+)?(?:vendor\s+)?([\w-]+)", re.I)


def parse_instruction(text: str) -> dict:
    holds = {item.upper() for item in _HOLD.findall(text)}
    negotiate = {item.upper() for item in _NEGOTIATE.findall(text)}
    if shared := sorted(holds & negotiate):
        return {"parsed_actions": [{"action": "ADD_NOTE", "args": {
            "question": f"Should {PRODUCT_NAME} hold {shared[0]} or negotiate with that vendor?",
        }}], "applied": False}
    candidates = set(_ISO_DATE.findall(text))
    if _DATE.search(text) and len(candidates) == 1 and not holds and not negotiate:
        try:
            value = date.fromisoformat(next(iter(candidates))).isoformat()
        except ValueError as exc:
            raise ToolFailure("INVALID_INPUT", "The requested need date is invalid") from exc
        return {"parsed_actions": [{"action": "PATCH_CONSTRAINT", "args": {"required_on_site_date": value}}],
                "applied": False}
    return {"parsed_actions": [{"action": "ADD_NOTE", "args": {
        "question": "Specify one need date in YYYY-MM-DD form or clarify the requested action.",
    }}], "applied": False}


_PLAN_CHANGE_FALLBACK = "Specify one need date"  # parse_instruction's generic ADD_NOTE: nothing deterministic matched


def _is_plan_change(result: dict) -> bool:
    """With the adaptive planner on, free text the deterministic parser could not turn into a constraint patch (and that is not
    the hold-vs-negotiate question) is a request to CHANGE THE PLAN: it goes to the planner, then through ``revise_plan``."""
    a = result["parsed_actions"][0]
    return a["action"] == "ADD_NOTE" and str(a["args"].get("question", "")).startswith(_PLAN_CHANGE_FALLBACK)


async def steer(engine, job_id: str, instruction: str, confirm: bool, requested_by: str, *, router=None,
                endpoints=None, available_servers=None) -> dict:
    result = parse_instruction(instruction)
    if adaptive_planner_enabled() and _is_plan_change(result):
        return await _steer_revision(engine, job_id, instruction, confirm, requested_by, router, endpoints, available_servers)
    if result["parsed_actions"][0]["action"] != "PATCH_CONSTRAINT":
        return result
    patch = result["parsed_actions"][0]["args"]

    def transaction(connection):
        row = core.job_row(connection, job_id)
        if row["status"] in TERMINAL_STATUSES:
            raise ToolFailure("CONFLICT", f"Job is {row['status']}; steering cannot apply to a finished job",
                              job_id=job_id)
        current = json.loads(row["goal_spec"])
        if all(current.get(key) == value for key, value in patch.items()):
            return {"stale": [], "irreversible": [], "superseded_tickets": []}
        if confirm:
            invalidation = core.apply_constraint_patch(connection, job_id, patch, cause_seq=None, actor=requested_by)
            core.promote_ready(connection, job_id)
            core.refresh_job_status(connection, job_id)
            return invalidation
        connection.execute("SAVEPOINT steer_preview")
        try:
            return core.apply_constraint_patch(connection, job_id, patch, cause_seq=None, actor=requested_by)
        finally:
            connection.execute("ROLLBACK TO steer_preview")
            connection.execute("RELEASE steer_preview")

    state = await engine._tx(transaction)
    return {**result, "applied": confirm, "invalidated_nodes": state["stale"],
            "new_side_effects_requiring_approval": sorted(set(state["irreversible"]) | set(state["superseded_tickets"]))}


async def _steer_revision(engine, job_id: str, instruction: str, confirm: bool, requested_by: str, router, endpoints,
                          available_servers) -> dict:
    """Adaptive plan change: ask the planner for a plan that accounts for the steering text, then ``engine.revise_plan``
    (authority + mandates re-checked for everything not yet executed; changed approval packets invalidated; a sent effect
    refuses the revision). Without ``confirm`` nothing is written: the diff is previewed."""
    from amber_harness.planner import revision

    row = await engine.store.read(lambda c: dict(core.job_row(c, job_id)))
    if row["status"] in TERMINAL_STATUSES:
        raise ToolFailure("CONFLICT", f"Job is {row['status']}; steering cannot apply to a finished job", job_id=job_id)
    revisions = await engine.store.read(lambda c: c.execute(
        "SELECT COUNT(*) FROM event_log WHERE job_id=? AND event_type='PLAN_REVISED'", (job_id,)).fetchone()[0])
    if revisions >= MAX_PLAN_REVISIONS:  # bounded replanning: refused BEFORE any model call, the job is untouched
        raise ToolFailure("CONFLICT", f"this job has been re-planned {revisions} times (limit {MAX_PLAN_REVISIONS}); "
                          "no further model replans are made. Cancel and create a new job, or steer with a date patch.",
                          job_id=job_id)
    gate = engine.authority_gate(job_id=job_id, actor=requested_by)
    spec = json.loads(row["goal_spec"])
    cb = engine.budget_guard.for_job(job_id)
    try:
        res = await plan_adaptive(row["goal_text"], spec, cb.wrap(router), gate=gate, endpoints=endpoints, dry_run=False,
                                  available_servers=None if available_servers is None else set(available_servers),
                                  evidence_text=instruction)
    except BudgetExceeded as e:  # refused before the model was called; the job itself is untouched
        raise ToolFailure("BUDGET_EXCEEDED", f"steering needs a model call and was refused: {e.reason}: {e.detail}",
                          job_id=job_id) from e
    if res.usage is not None:
        await engine.spans.observe_llm(job_id, "planner.steer", *res.usage)
        await engine.budget_guard.settle(job_id)
    note = {"instruction": instruction[:300], "planner_outcome": res.outcome}
    if res.outcome != "PLANNED":
        note |= {"detail": res.detail[:300], "errors": res.errors[:6], "missing_capabilities": res.missing_capabilities,
                 "unauthorized_capabilities": res.unauthorized_capabilities, "missing_fields": res.missing_fields}
        return {"parsed_actions": [{"action": "ADD_NOTE", "args": {"plan_revision": note}}], "applied": False,
                "invalidated_nodes": [], "new_side_effects_requiring_approval": []}
    if not confirm:
        d = await engine.store.read(lambda c: revision.diff_plan(c, job_id, res.plan))
        added, sup = list(d["added"]), d["superseded"]
        effects = sorted(i for i in added if d["new_nodes"][i]["type"] in {"effect.email", "hitl.approval"})
        return {"parsed_actions": [*({"action": "CANCEL_NODE", "args": {"node_id": n, "reason": "superseded by plan revision"}}
                                     for n in sup),
                                   {"action": "ADD_NOTE", "args": {"plan_revision": {
                                       **note, "added": added, "preserved": sorted(d["matched"].values())}}}],
                "applied": False, "invalidated_nodes": sup, "new_side_effects_requiring_approval": effects}
    out = await engine.revise_plan(job_id, res.plan, reason=f"steering: {instruction[:200]}", requested_by=requested_by,
                                   evidence_text=instruction, gate=gate, endpoints=endpoints)
    return {"parsed_actions": [*({"action": "CANCEL_NODE", "args": {"node_id": n, "reason": "superseded by plan revision"}}
                                 for n in out["superseded"]),
                               {"action": "ADD_NOTE", "args": {"plan_revision": {
                                   **note, "changed": out["changed"], "plan_version": out["plan_version"], "added": out["added"],
                                   "preserved": out["preserved"], "invalidated_approvals": out["invalidated_approvals"]}}}],
            "applied": bool(out["changed"]), "invalidated_nodes": out["superseded"],
            "new_side_effects_requiring_approval": sorted(set(out["added"]) | set(out["regated"]))}
