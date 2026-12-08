"""Adaptive planner for unfamiliar jobs (E7 features 37-39, 43-45): the DEFAULT route for a goal with no job template.

Routing (``adaptive_planner_routes``): ``AMBER_ADAPTIVE_PLANNER=0`` opts out (template-only intake; the #27 catalog
planner if ``AMBER_CATALOG_PLANNER=1``); ``=1`` forces it on; unset means ON whenever a planner model is configured
(``AMBER_LLM_PROVIDERS``) and the operator has not explicitly chosen the catalog planner. With no model configured the
job opens a capability-gap intake ticket that says so; nothing is planned or sent. Free-text plan changes through
steering stay explicit opt-in (``adaptive_planner_enabled``: ``=1`` only), so template jobs are never re-planned by
default.

Pipeline (the model only ever proposes; every step after the model call is deterministic):

  1. ``CapabilityCatalog`` (E3 side-effect classes, filtered by enabled servers and the actor's permissions) is rendered
     into the prompt; the request goes through the provider router, so calls are recorded / replayed
     (``AMBER_LLM_REPLAY_DIR``) exactly like #27.
  2. ``ir.expand_ir`` unrolls bounded fan-out / loops; ``plan_validator`` (V1-V8) and ``authority.check_plan_authority``
     (V9: current RBAC + project mandates; a model can never expand its own authority) decide. Nothing is repaired.
  3. The typed outcome is one of
       PLANNED         a valid plan (waits, bounded fan-out / loops, approval-dominated effects);
       MISSING_INFO    the plan is valid except it binds goal fields nobody has supplied: a ``MISSING_INFO`` intake ticket
                       per field carries the IR, and answering it (decision=edit + constraint_patch) re-validates and
                       submits that plan on the SAME job (``deferred_intake_planner``, run by ``Engine.resolve_hitl``);
       CAPABILITY_GAP  a required capability is missing or the actor may not use it: an explicit handoff ticket, never a
                       silent failure and never a fabricated step;
       REJECTED / PLANNER_UNAVAILABLE / INVALID_OUTPUT   the planner produced nothing usable; same handoff ticket.

Scope (stated limits): reads from the cataloged ERP / schedule / schedule-risk / email-read / vendor-intel tools, approval-
gated ``effect.email`` to directory recipients, durable timers and event waits with bounds. Nothing here supports a claim
of "any job".
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

from amber_harness.llm import LlmUnavailable
from amber_harness.brand import PRODUCT_NAME
from amber_harness.planner import ir as ir_mod
from amber_harness.planner.authority import AuthorityGate, check_plan_authority
from amber_harness.planner.capabilities import CapabilityCatalog
from amber_harness.planner.catalog_planner import _read_directory, catalog_planner_enabled
from amber_harness.planner.plan_validator import (
    ADAPTIVE_TYPES, CONSTRAINT_KEYS, DATE_CONSTRAINTS, MAX_NODES_ADAPTIVE, has_effects, validate_composed_plan,
    validate_recipients_in_directory)

FLAG = "AMBER_ADAPTIVE_PLANNER"
PLACEHOLDER = "<missing>"
# Replans are human-triggered (steering), never run inside a scheduler wake; this caps applied revisions per job so a
# replayed ($0) or subscription model cannot be driven into unbounded replanning. The planner is NOT called past it.
MAX_PLAN_REVISIONS = 8
_ON = frozenset({"1", "true", "on", "yes"})
_OFF = frozenset({"0", "false", "off", "no"})


def _flag() -> bool | None:
    """Explicit operator choice: True (on), False (opt-out) or None (unset / unrecognised: the default applies)."""
    v = os.environ.get(FLAG, "").strip().lower()
    return True if v in _ON else False if v in _OFF else None


def adaptive_planner_enabled() -> bool:
    """Explicit opt-in only (``AMBER_ADAPTIVE_PLANNER=1``): gates free-text steering replans of an existing job."""
    return _flag() is True


def adaptive_planner_opted_out() -> bool:
    return _flag() is False


def adaptive_planner_routes(router: Any) -> bool:
    """Whether a goal with NO job template goes to the adaptive planner. Default: yes when a planner model is configured
    (``router`` is not None) unless the operator explicitly chose the #27 catalog planner (``AMBER_CATALOG_PLANNER=1``)."""
    flag = _flag()
    if flag is not None:
        return flag
    return router is not None and not catalog_planner_enabled()


_SYSTEM = """You compose a job plan for a construction-procurement agent from a FIXED catalog. A deterministic validator and
an authority gate reject anything outside these rules; if the job cannot be done with them, answer outcome CANNOT and list
the missing capabilities as server.tool names. Never guess, never invent a recipient, vendor, id, date or amount.

Catalog sha256: {sha}
Read tools (node type mcp.call, params {{"server","tool","args"}}); [class; permission] is the E3 side-effect class:
{tools}

Node types (output "params_json" is a JSON object encoded as a string):
- mcp.call: a read from the catalog. args are literals valid for the tool schema, or a whole-argument binding
  {{"$constraint": "<goal field>"}} (one of {constraints}), {{"$out": "<upstream mcp.call id>", "path": "a.b"}} or {{"$ref": "<id>"}}.
  A $constraint on a field that is not grounded yet is allowed: the job then asks the user for it (MISSING_INFO).
- hitl.approval: params {{"title","question"}}. Required before any effect; the approver sees the exact rendered email.
- effect.email: params {{"directory","subject","body_text"}} plus EXACTLY ONE of "vendor_ids" (ids quoted from the goal, or
  {{"$constraint":"vendor_pool"}}; directory = an upstream mcp-erp.list_vendors read) or "party_roles" (roles quoted from the
  goal; directory = an upstream mcp-erp.list_project_parties read). No literal recipients exist.
- wait.timer: params {{"purpose": "deadline"|"reminder"}} plus EXACTLY ONE of "after" ({{"days","hours","minutes"}}, at most
  90 days) or "until" (an ISO date/datetime quoted from the goal, or {{"$constraint": "order_by_date"|"required_on_site_date"}}).
- wait.event: params {{"where": {{<=4 scalar match fields, e.g. "kind"}}, "timeout_after": {{...}} (REQUIRED, at most 90 days),
  "quorum": 1..10 optional, "reply_to": <upstream effect.email id> optional}}. No wait is unbounded.
- fanout: params {{"over": [ids quoted from the goal] or {{"$constraint":"vendor_pool"}}, "max_width": <=8, "body": [nodes]}};
  one copy of body per item; write "$item" where the item belongs. Body nodes may be any node type above (no nesting).
- loop: params {{"max_iterations": <=5, "body": [nodes], "until_event": <local wait.event id> optional}}; sequential,
  bounded ({{iter}} = 1..n). With until_event, a matching event STOPS the loop: remaining nodes and future iterations
  are skipped, including open reminder approvals. A timeout continues to the reminder. The named wait.event must be
  a body entry and all other body nodes must follow it. Without until_event, every iteration runs even after an event.
  For "remind until confirmed, at most 2 times", use loop max_iterations=2, until_event="confirmation", body:
  confirmation (wait.event, where={{"kind":"confirmation"}}, reply_to=<original email id>, timeout_after={{"days":3}})
  -> hitl.approval -> effect.email. Do not use wait.timer for this conditional pattern. Every effect inside a body still
  needs its own approval. A send already dispatched before confirmation cannot be recalled.
- check.evidence: params {{"nodes": [upstream mcp.call ids], "agree": [{{"a": {{"node","path"}}, "b": {{"node","path"}}, "label"}}]
  optional}}. Compares what specialists returned; a non-OK read or a disagreement opens an EVIDENCE_CONFLICT ticket for a person.
  REQUIRED upstream of any approval whose effect depends on reads from two or more different servers (directory reads excluded).
- complete.check: params {{}}. REQUIRED, exactly once, the single final node, with every other node upstream of it.

Rules: "after" lists the ids a node waits for (body nodes use local ids; the fanout/loop node's own "after" feeds its first
nodes, and a later node that lists the fanout/loop id waits for all of its copies). Every effect.email must be downstream
of a hitl.approval that is itself downstream of the effect's directory read. Ids are lowercase snake_case. At most 60 nodes
after expansion. Prefer the smallest plan that answers the goal; a read-only goal needs no effect or approval."""

_NODE_TYPES = sorted(ADAPTIVE_TYPES | ir_mod.COMPOSITES)
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["outcome", "reason", "missing_capabilities", "nodes"],
    "properties": {
        "outcome": {"enum": ["PLAN", "CANNOT"]},
        "reason": {"type": "string"},
        "missing_capabilities": {"type": "array", "items": {"type": "string"}},
        "nodes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["id", "type", "params_json", "after"],
            "properties": {"id": {"type": "string"}, "type": {"enum": _NODE_TYPES}, "params_json": {"type": "string"},
                           "after": {"type": "array", "items": {"type": "string"}}}}}}}


def build_request(goal_text: str, goal_spec: dict[str, Any], catalog: CapabilityCatalog, evidence_text: str = ""
                  ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """(system, messages, schema) exactly as sent to the provider: the replay key is derived from these."""
    import json
    system = _SYSTEM.format(sha=catalog.sha256, tools="\n".join(f"- {t}" for t in catalog.listing()),
                            constraints=", ".join(sorted(CONSTRAINT_KEYS)))
    grounded = {k: goal_spec[k] for k in sorted(CONSTRAINT_KEYS) if goal_spec.get(k) not in (None, "", [])}
    payload: dict[str, Any] = {"goal_text": goal_text, "grounded_goal_fields": grounded}
    if evidence_text:  # replanning: new evidence / steering the plan must account for (and may quote literals from)
        payload["new_evidence"] = evidence_text
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return system, [{"role": "user", "content": body}], OUTPUT_SCHEMA


@dataclass
class AdaptiveResult:
    outcome: str  # PLANNED | MISSING_INFO | CAPABILITY_GAP | REJECTED | PLANNER_UNAVAILABLE | INVALID_OUTPUT
    plan: dict[str, Any] | None = None
    tickets: list[dict[str, Any]] = field(default_factory=list)  # intake ticket specs for ``Engine.create_job``
    detail: str = ""
    errors: list[str] = field(default_factory=list)
    missing_capabilities: list[str] = field(default_factory=list)
    unauthorized_capabilities: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)
    ir: dict[str, Any] | None = None
    usage: tuple[Any, int] | None = None

    @property
    def unresolved_fields(self) -> list[str]:
        """Value for ``goal_spec["unresolved_fields"]`` (as admission sets it) so answering resumes this job."""
        return sorted(self.missing_fields) if self.outcome == "MISSING_INFO" else (
            ["capability_gap"] if self.tickets and self.outcome != "PLANNED" else [])

    @property
    def note(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "detail": self.detail[:300], "errors": self.errors[:8],
                "missing": self.missing_capabilities[:8], "unauthorized": self.unauthorized_capabilities[:8]}


# ---------------------------------------------------------------------------------------------- tickets
def capability_gap_ticket(goal_spec: dict[str, Any], *, reason: str, missing: list[str], unauthorized: list[str],
                          errors: list[str], catalog_sha: str) -> dict[str, Any]:
    parts = []
    if missing:
        parts.append(f"missing capabilities {missing}")
    if unauthorized:
        parts.append(f"capabilities you are not authorized to use {unauthorized}")
    why = "; ".join(parts) or reason
    return {"field": "capability_gap", "severity": "HIGH", "title": f"CAPABILITY_GAP: {PRODUCT_NAME} cannot plan this job safely",
            "question": (f"{PRODUCT_NAME} cannot plan \"{str(goal_spec.get('objective', ''))[:200]}\": {why}. "
                         + (" ".join(errors[:3]) + " " if errors else "")
                         + "Nothing was sent, ordered or recorded. To reroute, resolve with decision=edit and constraint_patch "
                           "{\"job_type\": \"<supported type>\"}; otherwise reject to cancel this job."),
            "detail": {"kind": "CAPABILITY_GAP", "reason": reason, "missing_capabilities": missing,
                       "unauthorized_capabilities": unauthorized, "errors": errors[:8], "catalog_sha256": catalog_sha}}


def missing_info_tickets(fields: list[str], *, ir: dict[str, Any], goal_text: str, available_servers: list[str] | None,
                         dry_run: bool) -> list[dict[str, Any]]:
    deferred = {"kind": "MISSING_INFO", "ir": ir, "goal_text": goal_text, "available_servers": available_servers,
                "dry_run": dry_run}
    return [{"field": f, "severity": "MEDIUM", "title": f"MISSING_INFO: {f} is needed to finish planning",
             "question": (f"The plan for this job is ready but needs {f}, which is not in the goal. Resolve with decision=edit "
                          f"and constraint_patch {{\"{f}\": <value>}}; the same job then re-validates and starts the plan. "
                          "Nothing has been sent, ordered or recorded."),
             "detail": {"kind": "MISSING_INFO", "field": f, "deferred_plan": deferred}} for f in fields]


# ---------------------------------------------------------------------------------------------- validation
def _constraint_refs(v: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(v, dict):
        if isinstance(v.get("$constraint"), str):
            out.add(v["$constraint"])
        for x in v.values():
            out |= _constraint_refs(x)
    elif isinstance(v, list):
        for x in v:
            out |= _constraint_refs(x)
    return out


def _referenced(ir: dict[str, Any]) -> set[str]:
    return _constraint_refs([n["params"] for n in ir["nodes"]])


def finalize(ir: dict[str, Any], *, goal_text: str, goal_spec: dict[str, Any], catalog: CapabilityCatalog,
             gate: AuthorityGate | None = None, directory: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
             dry_run: bool = False, skip_directory_check: bool = False,
             directory_problem: str = "") -> tuple[dict[str, Any] | None, list[str]]:
    """Deterministic acceptance of an IR: expand, validate (V1-V8), check authority (V9) and directory (V7)."""
    plan, errs = ir_mod.expand_ir(ir, goal_text=goal_text, goal_spec=goal_spec)
    if plan is None:
        return None, errs
    errs = validate_composed_plan(plan, goal_text=goal_text, goal_spec=goal_spec, catalog=catalog,
                                  allowed_types=ADAPTIVE_TYPES, max_nodes=MAX_NODES_ADAPTIVE)
    if not errs and directory_problem and has_effects(plan):
        errs = [f"V7 {directory_problem}"]  # fail closed: never plan a send to an unverified recipient
    if not errs and directory is not None and has_effects(plan) and not skip_directory_check:
        errs += validate_recipients_in_directory(plan, goal_text=goal_text, goal_spec=goal_spec,
                                                 vendors=directory[0], parties=directory[1])
    if not errs and gate is not None:
        vendors, parties = (directory if directory is not None else (None, None))
        errs += check_plan_authority(plan, gate=gate, goal_spec=goal_spec, vendors=vendors, parties=parties, catalog=catalog,
                                     skip_nodes=set())
    if errs:
        return None, errs
    if dry_run:  # a dry run only drafts: every effect is rendered but never sent
        for n in plan["nodes"]:
            if n["type"] == "effect.email":
                n["params"]["mode"] = "DRAFT"
    return plan, []


def _capability_problems(ir: dict[str, Any], catalog: CapabilityCatalog) -> tuple[list[str], list[str]]:
    """(missing, unauthorized) among the mcp.call tools the plan references (body nodes included)."""
    missing: list[str] = []
    unauth: list[str] = []

    def visit(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if n.get("type") == "mcp.call":
                p = n.get("params", {})
                st = catalog.status(str(p.get("server")), str(p.get("tool")))
                name = f"{p.get('server')}.{p.get('tool')}"
                if st == "unauthorized":
                    unauth.append(name)
                elif st != "available":
                    missing.append(name)
            if n.get("type") == "effect.email" and not catalog.effect_permitted:
                unauth.append("mcp-email.send_email")  # the E3 capability behind effect.email
            body = n.get("params", {}).get("body") if n.get("type") in ir_mod.COMPOSITES else None
            if isinstance(body, list):
                visit([b for b in body if isinstance(b, dict)])
    visit(ir["nodes"])
    return sorted(set(missing)), sorted(set(unauth))


async def plan_adaptive(goal_text: str, goal_spec: dict[str, Any], router: Any, *, catalog: CapabilityCatalog | None = None,
                        gate: AuthorityGate | None = None, endpoints: dict[str, Any] | None = None, dry_run: bool = False,
                        available_servers: set[str] | None = None, evidence_text: str = "") -> AdaptiveResult:
    """Ask the planner, then accept deterministically. Never raises for an unusable model; always returns a typed outcome
    whose ``tickets`` the caller opens on the new job (nothing is guessed)."""
    from time import perf_counter

    from jsonschema import Draft202012Validator

    catalog = catalog or CapabilityCatalog(available_servers, gate=gate)
    servers = None if available_servers is None else sorted(available_servers)

    def gap(outcome: str, reason: str, *, missing: list[str] | None = None, unauth: list[str] | None = None,
            errors: list[str] | None = None, usage: Any = None, ir: Any = None) -> AdaptiveResult:
        t = capability_gap_ticket(goal_spec, reason=reason, missing=missing or [], unauthorized=unauth or [],
                                  errors=errors or [], catalog_sha=catalog.sha256)
        return AdaptiveResult(outcome, None, [t], reason, errors or [], missing or [], unauth or [], [], ir, usage)

    if router is None:
        return gap("PLANNER_UNAVAILABLE", "no LLM provider is configured (AMBER_LLM_PROVIDERS)")
    system, messages, schema = build_request(goal_text, goal_spec, catalog, evidence_text)
    grounding = goal_text + ("\n" + evidence_text if evidence_text else "")  # literals the plan may quote
    started = perf_counter()
    try:
        result = await router.complete(system=system, messages=messages, schema=schema)
    except LlmUnavailable as e:
        return gap("PLANNER_UNAVAILABLE", str(e))
    usage = (result.usage, int((perf_counter() - started) * 1000))
    data = result.data
    if not Draft202012Validator(OUTPUT_SCHEMA).is_valid(data):
        return gap("INVALID_OUTPUT", "planner output does not match the output schema", usage=usage)
    if data["outcome"] == "CANNOT":
        g = catalog.gaps(list(data["missing_capabilities"]))
        return gap("CAPABILITY_GAP", data["reason"], missing=g["missing"] or ([] if g["unauthorized"] else list(data["missing_capabilities"])),
                   unauth=g["unauthorized"], usage=usage)
    ir, why = ir_mod.normalize_ir(data)
    if ir is None:
        return gap("INVALID_OUTPUT", why, usage=usage)
    # Fields the plan binds that nobody supplied yet: validate against placeholders, then ask (MISSING_INFO).
    absent = sorted(k for k in _referenced(ir) & CONSTRAINT_KEYS if goal_spec.get(k) in (None, "", []))
    probe = {**goal_spec, **{k: (["V-PLACEHOLDER"] if k == "vendor_pool" else "1970-01-01" if k in DATE_CONSTRAINTS
                                 else PLACEHOLDER) for k in absent}}
    directory, problem = None, ""
    if endpoints is not None:
        vendors, parties, problem = await _read_directory(endpoints)
        directory = None if problem else (vendors, parties)
    plan, errs = finalize(ir, goal_text=grounding, goal_spec=probe, catalog=catalog, gate=gate, directory=directory,
                          dry_run=dry_run, skip_directory_check="vendor_pool" in absent,
                          directory_problem=problem)
    if plan is None:
        missing, unauth = _capability_problems(ir, catalog)
        authority_only = errs and all(e.startswith("V9") for e in errs)
        if missing or unauth or authority_only:
            return gap("CAPABILITY_GAP", "a required capability is unavailable or not authorized", missing=missing,
                       unauth=unauth, errors=errs, usage=usage, ir=ir)
        return gap("REJECTED", "the deterministic validator rejected the plan", errors=errs, usage=usage, ir=ir)
    if absent:
        return AdaptiveResult("MISSING_INFO", None, missing_info_tickets(absent, ir=ir, goal_text=grounding,
                              available_servers=servers, dry_run=dry_run), data["reason"], [], [], [], absent, ir, usage)
    return AdaptiveResult("PLANNED", plan, [], data["reason"], [], [], [], [], ir, usage)


# ---------------------------------------------------------------------------------------------- resume
def deferred_intake_planner(detail: dict[str, Any], authority: AuthorityGate | None) -> Callable[[dict[str, Any], bool], Any]:
    """The synchronous ``(goal_spec, dry_run) -> (plan | None, tickets)`` ``core.resolve_hitl`` calls when a MISSING_INFO
    ticket is answered. It re-runs the whole deterministic pipeline on the stored IR with the now-complete goal, so the
    plan that starts is validated against the answered values (and still gap-ticketed, never guessed, if it fails)."""
    def planner(goal_spec: dict[str, Any], dry_run: bool) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        servers = detail.get("available_servers")
        catalog = CapabilityCatalog(None if servers is None else set(servers), gate=authority)
        # Recipients cannot be resolved in this transaction (no directory read); the dispatch gate re-checks the mandate.
        plan, errs = finalize(detail["ir"], goal_text=detail["goal_text"], goal_spec=goal_spec, catalog=catalog, gate=None,
                              directory=None, dry_run=dry_run or bool(detail.get("dry_run")))
        if plan is not None and authority is not None:
            errs = check_plan_authority(plan, gate=authority, goal_spec=goal_spec, vendors=None, parties=None, catalog=catalog,
                                        skip_nodes={n["id"] for n in plan["nodes"] if n["type"] == "effect.email"})
            plan = None if errs else plan
        if plan is None:
            return None, [capability_gap_ticket(goal_spec, reason="the stored plan no longer validates with the answered "
                                                "values", missing=[], unauthorized=[], errors=errs, catalog_sha=catalog.sha256)]
        return plan, []
    return planner
