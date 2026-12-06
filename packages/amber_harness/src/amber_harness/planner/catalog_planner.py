"""Bounded catalog planner (issue #27 part B), OFF unless ``AMBER_CATALOG_PLANNER=1``.

For a job type with no template an LLM may compose a DAG from CATALOGED read tools plus approval-gated email effects.
Nothing it says is trusted: ``plan_validator.validate_composed_plan`` must accept the plan, and the engine's own gates
(R-28 dispatch receipts, the ``mcp.call`` read allowlist) still apply at run time. Whenever the flag is off, the LLM is
unavailable, it answers CANNOT, or validation fails, ``compose_plan`` returns no plan and intake opens the capability-gap
ticket as before: it never guesses. The LLM sits behind the existing provider router, so calls are recorded and replayed
through ``AMBER_LLM_REPLAY_DIR`` / ``AMBER_LLM_RECORD`` and billed through the usual planner span.

Scope (stated limits): reads from the cataloged ERP / schedule / schedule-risk / email-read / vendor-intel tools, email
effects to ERP-directory recipients, no waits, no fan-out, no plan revision. Nothing here supports a claim of "any job".
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from amber_schemas.validate import _ref_closure, registry

from amber_harness.events import canonical, sha256_hex
from amber_harness.llm import LlmUnavailable
from amber_harness.outbound import READ_TOOLS
from amber_harness.planner.plan_validator import (
    COMPOSED_TYPES, CONSTRAINT_KEYS, has_effects, validate_composed_plan, validate_recipients_in_directory)

FLAG = "AMBER_CATALOG_PLANNER"
# Servers whose reads need uploaded artifacts / opaque ids the planner cannot ground: not offered.
PLANNER_SERVERS = ("mcp-erp", "mcp-schedule", "mcp-schedule-risk", "mcp-email", "mcp-vendor-intel")


def catalog_planner_enabled() -> bool:
    return os.environ.get(FLAG) == "1"


class Catalog:
    """Frozen view of the tools the planner may use: allowlisted reads (``READ_TOOLS``) that are in the contract registry
    and, when ``available_servers`` is given, served by an enabled endpoint."""

    def __init__(self, available_servers: set[str] | None = None) -> None:
        reg = registry()
        self._tools: dict[tuple[str, str], dict[str, Any]] = {}
        for server in PLANNER_SERVERS:
            if available_servers is not None and server not in available_servers:
                continue
            for tool in sorted(READ_TOOLS.get(server, ())):
                if tool.startswith("lookup_") or tool not in reg.get(server, {}):
                    continue
                in_def = reg[server][tool]["in"].rsplit("/", 1)[-1]
                defs = _ref_closure(in_def)
                self._tools[(server, tool)] = {**defs[in_def], "$defs": defs}
        self.sha256 = sha256_hex(canonical({"tools": {f"{s}.{t}": v for (s, t), v in self._tools.items()},
                                            "effects": ["effect.email"], "grammar": 1}))

    def has(self, server: Any, tool: Any) -> bool:
        return (server, tool) in self._tools

    def schema(self, server: str, tool: str) -> dict[str, Any]:
        return self._tools[(server, tool)]

    def listing(self) -> list[str]:
        return [f"{s}.{t} input={json.dumps({k: v for k, v in sch.items() if k != '$defs'}, sort_keys=True, separators=(',', ':'))}"
                for (s, t), sch in self._tools.items()]


_SYSTEM = """You compose a job plan for a construction-procurement agent from a FIXED catalog. A deterministic validator
rejects anything outside these rules; if the job cannot be done with them, answer outcome CANNOT and list what is missing.
Never guess, never invent a recipient, vendor, id, date or amount.

Catalog sha256: {sha}
Read tools (node type mcp.call, params {{"server","tool","args"}}), with their input JSON schemas:
{tools}

Node types (output "params_json" is a JSON object encoded as a string):
- mcp.call: a read from the catalog above. args are literals valid for the tool schema, or a whole-argument binding:
  {{"$constraint": "<goal field>"}} (one of {constraints}), {{"$out": "<upstream mcp.call id>", "path": "a.b"}} or {{"$ref": "<id>"}}.
- hitl.approval: params {{"title","question"}}. Required before any effect; the approver sees the exact rendered email.
- effect.email: params {{"directory","subject","body_text"}} plus EXACTLY ONE of "vendor_ids" (a list of vendor ids quoted
  from the goal, or {{"$constraint":"vendor_pool"}}; directory must be an upstream mcp-erp.list_vendors read) or
  "party_roles" (roles quoted from the goal; directory must be an upstream mcp-erp.list_project_parties read). There is no
  literal recipient parameter: addresses are resolved from the directory at run time.
- complete.check: params {{}}. REQUIRED, exactly once, the single final node, with every other node upstream of it.

Rules: "after" lists the ids a node waits for. Every effect.email must be downstream of a hitl.approval that is itself
downstream of the effect's directory read. Ids are lowercase snake_case. At most 30 nodes. Prefer the smallest plan that
answers the goal; a read-only goal needs no effect or approval."""

_NODE_TYPES = sorted(COMPOSED_TYPES)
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


def build_request(goal_text: str, goal_spec: dict[str, Any], catalog: Catalog) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """(system, messages, schema) exactly as sent to the provider: the replay key is derived from these."""
    system = _SYSTEM.format(sha=catalog.sha256, tools="\n".join(f"- {t}" for t in catalog.listing()),
                            constraints=", ".join(sorted(CONSTRAINT_KEYS)))
    grounded = {k: goal_spec[k] for k in sorted(CONSTRAINT_KEYS) if goal_spec.get(k) not in (None, "", [])}
    body = json.dumps({"goal_text": goal_text, "grounded_goal_fields": grounded}, sort_keys=True, ensure_ascii=False)
    return system, [{"role": "user", "content": body}], OUTPUT_SCHEMA


@dataclass
class ComposeResult:
    plan: dict[str, Any] | None
    outcome: str  # planned | planner_unavailable | cannot | invalid_output | rejected
    detail: str = ""
    errors: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    usage: tuple[Any, int] | None = None  # (LlmUsage, latency_ms) for the planner span, like parse_goal

    @property
    def note(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "detail": self.detail[:300], "errors": self.errors[:8], "missing": self.missing[:8]}


def _normalize(data: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    nodes, edges = [], []
    for n in data["nodes"]:
        try:
            params = json.loads(n["params_json"])
        except ValueError:
            return None, f"node {n['id']}: params_json is not valid JSON"
        nodes.append({"id": n["id"], "type": n["type"], "params": params})
        edges += [[a, n["id"]] for a in n["after"]]
    return {"nodes": nodes, "edges": edges}, ""


async def _read_directory(endpoints: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """(vendors, parties, problem): the live ERP directory an effect resolves recipients from. Fail closed."""
    erp = endpoints.get("mcp-erp")
    if erp is None:
        return [], [], "no mcp-erp endpoint is configured to read the recipient directory"
    try:
        v = await erp.call("list_vendors", {})
        p = await erp.call("list_project_parties", {})
    except Exception as e:  # unreachable ERP / contract error: never send to an unverified recipient
        return [], [], f"the recipient directory could not be read: {e}"
    if v.get("status") != "OK" or p.get("status") != "OK":
        return [], [], "the recipient directory read did not return OK"
    return list(v["result"].get("vendors", [])), list(p["result"].get("parties", [])), ""


async def compose_plan(goal_text: str, goal_spec: dict[str, Any], router: Any, *, available_servers: set[str] | None = None,
                       dry_run: bool = False, endpoints: dict[str, Any] | None = None) -> ComposeResult:
    """Ask the planner for a plan and validate it. Never raises for an unusable model: the caller opens the gap ticket.
    When ``endpoints`` is given and the plan sends email, V7 also checks every recipient against the live directory."""
    from time import perf_counter

    catalog = Catalog(available_servers)
    if router is None:
        return ComposeResult(None, "planner_unavailable", "no LLM provider is configured (AMBER_LLM_PROVIDERS)")
    system, messages, schema = build_request(goal_text, goal_spec, catalog)
    started = perf_counter()
    try:
        result = await router.complete(system=system, messages=messages, schema=schema)
    except LlmUnavailable as e:
        return ComposeResult(None, "planner_unavailable", str(e))
    usage = (result.usage, int((perf_counter() - started) * 1000))
    data = result.data
    from jsonschema import Draft202012Validator
    if not Draft202012Validator(OUTPUT_SCHEMA).is_valid(data):
        return ComposeResult(None, "invalid_output", "planner output does not match the output schema", usage=usage)
    if data["outcome"] == "CANNOT":
        return ComposeResult(None, "cannot", data["reason"], missing=list(data["missing_capabilities"]), usage=usage)
    plan, why = _normalize(data)
    if plan is None:
        return ComposeResult(None, "invalid_output", why, usage=usage)
    errors = validate_composed_plan(plan, goal_text=goal_text, goal_spec=goal_spec, catalog=catalog)
    if not errors and endpoints is not None and has_effects(plan):
        vendors, parties, problem = await _read_directory(endpoints)
        errors = [f"V7 {problem}"] if problem else validate_recipients_in_directory(
            plan, goal_text=goal_text, goal_spec=goal_spec, vendors=vendors, parties=parties)
    if errors:
        return ComposeResult(None, "rejected", "the deterministic validator rejected the plan", errors=errors, usage=usage)
    if dry_run:  # a dry run only drafts: every effect is rendered but never sent
        for n in plan["nodes"]:
            if n["type"] == "effect.email":
                n["params"]["mode"] = "DRAFT"
    return ComposeResult(plan, "planned", data["reason"], usage=usage)
