"""Deterministic validator for a catalog-composed plan (issue #27 part B; council R-01/R-05, §12 item 1).

The planner (an LLM) proposes; this module decides. It never repairs: ``validate_composed_plan`` returns the list of
rule violations and a plan is used only when that list is empty. Rules (all must hold):

V1 shape        <= MAX_NODES nodes; types in COMPOSED_TYPES; ids unique and well formed; acyclic; edges known.
V2 catalog      every ``mcp.call`` names a (server, tool) in the frozen catalog (allowlisted read, enabled server);
                args are Draft 2020-12 valid against that tool's input schema, with top-level bindings masked
                (a binding satisfies a required arg; its target must be an ANCESTOR node, or a grounded goal field).
V3 no invention an ``effect.email`` has no recipient literal at all: recipients are ``vendor_ids`` / ``party_roles``
                resolved from an ancestor ERP directory read at run time; literal ids/roles must appear in the goal text;
                any entity-shaped literal (email, ``V-A``-style id, ``$amount``, ISO date) anywhere in a plan must be
                quoted from the goal text.
V4 approval     every path from a source to an ``effect.email`` crosses a ``hitl.approval`` node; the directory the effect
                resolves from is an ancestor of that approval (so the rendered packet carries the real recipients); an
                approval that gates no effect is rejected.
V5 sink         exactly one ``complete.check``, the single node with no children, with every other node as an ancestor.
V6 non-trivial  at least one ``mcp.call`` read.
V8 waits        (adaptive vocabulary only) ``wait.timer`` has a purpose (deadline / reminder) and exactly one of a bounded
                ``after`` or an ``until`` date (literal quoted from the goal, or a grounded date constraint); ``wait.event``
                has a bounded ``timeout_after`` so no wait is unbounded, a small ``quorum``, and a ``reply_to`` that is an
                upstream ``effect.email``.
V11 evidence    (adaptive only) an approval that gates an effect and sits downstream of reads from two or more servers (other
                than the recipient directory) must be downstream of a ``check.evidence`` node covering all those reads, so
                contradictory specialists open an EVIDENCE_CONFLICT ticket instead of silently reaching a send.
V7 directory    (``validate_recipients_in_directory``, fed the live directory by ``compose_plan``) every vendor id / role an
                effect resolves, and every email address the goal quotes, must exist in the ERP / project directory, so a
                name absent from it is rejected here instead of rendering an empty approval packet and failing the send.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from jsonschema import Draft202012Validator

from amber_harness.graph import validate_plan

MAX_NODES = 30
COMPOSED_TYPES = frozenset({"mcp.call", "hitl.approval", "effect.email", "complete.check"})
# The adaptive planner (E7) adds typed waits. COMPOSED_TYPES stays frozen: it defines the #27 output schema, whose replay
# fixtures are keyed by it. Bounded loops / fan-out are IR constructs expanded to plain nodes before validation (ir.py).
WAIT_TYPES = frozenset({"wait.timer", "wait.event"})
ADAPTIVE_TYPES = COMPOSED_TYPES | WAIT_TYPES | {"check.evidence"}
MAX_NODES_ADAPTIVE = 60
MAX_WAIT_MINUTES = 90 * 24 * 60
WAIT_PURPOSES = ("deadline", "reminder")
DATE_CONSTRAINTS = frozenset({"order_by_date", "required_on_site_date"})
EFFECT_TYPES = frozenset({"effect.email"})
CONSTRAINT_KEYS = frozenset({"package_id", "spec_section", "budget_cap_usd", "order_by_date", "required_on_site_date",
                             "vendor_pool"})
_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_ENTITY = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\b[A-Z]{1,5}-[A-Z0-9][A-Z0-9-]*\b|\$\s?\d[\d,]*(?:\.\d+)?"
                     r"|\b\d{4}-\d{2}-\d{2}\b")
_PARAM_KEYS = {"mcp.call": {"server", "tool", "args"}, "hitl.approval": {"title", "question"},
               "effect.email": {"directory", "vendor_ids", "party_roles", "subject", "body_text", "mode"},
               "complete.check": set(), "wait.timer": {"purpose", "after", "until"},
               "wait.event": {"where", "timeout_after", "quorum", "distinct", "reply_to"},
               "check.evidence": {"nodes", "agree"}}
_DIRECTORY_FOR = {"vendor_ids": ("mcp-erp", "list_vendors"), "party_roles": ("mcp-erp", "list_project_parties")}


def _is_binding(v: Any) -> bool:
    return isinstance(v, dict) and any(isinstance(k, str) and k.startswith("$") for k in v)


def _has_binding(v: Any) -> bool:
    if _is_binding(v):
        return True
    if isinstance(v, dict):
        return any(_has_binding(x) for x in v.values())
    return isinstance(v, list) and any(_has_binding(x) for x in v)


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    return [s for x in v for s in _strings(x)] if isinstance(v, list) else []


def _in_text(needle: str, text: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(needle)}(?![\w-])", text, re.I) is not None


def _bounded_delay(v: Any) -> int | None:
    """Minutes of a ``{days,hours,minutes}`` delay, or None when malformed / zero / beyond MAX_WAIT_MINUTES."""
    if not isinstance(v, dict) or not v or set(v) - {"days", "hours", "minutes"}:
        return None
    if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in v.values()):
        return None
    total = v.get("days", 0) * 1440 + v.get("hours", 0) * 60 + v.get("minutes", 0)
    return total if 0 < total <= MAX_WAIT_MINUTES else None


def parse_deadline(v: str) -> datetime | None:
    """A deterministic instant for an ISO date (00:00Z that day) or datetime (naive = UTC); None when not ISO."""
    from datetime import timezone
    try:
        if len(v) == 10:
            return datetime.combine(date.fromisoformat(v), datetime.min.time(), tzinfo=timezone.utc)
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _check_wait(i: str, n: dict[str, Any], params: dict[str, Any], goal_spec: dict[str, Any], anc: set[str],
                byid: dict[str, dict[str, Any]], errs: list[str]) -> None:
    if n["type"] == "wait.timer":
        purpose = params.get("purpose", "deadline")
        if purpose not in WAIT_PURPOSES:
            errs.append(f"V8 {i}: purpose must be one of {list(WAIT_PURPOSES)}")
        if ("after" in params) == ("until" in params):
            errs.append(f"V8 {i}: a wait.timer needs exactly one of after / until")
        elif "after" in params and _bounded_delay(params["after"]) is None:
            errs.append(f"V8 {i}: after must be a non-zero {{days,hours,minutes}} delay of at most {MAX_WAIT_MINUTES // 1440} days")
        elif "until" in params:
            u = params["until"]
            if _is_binding(u):
                if (set(u) != {"$constraint"} or u["$constraint"] not in DATE_CONSTRAINTS
                        or not isinstance(goal_spec.get(u["$constraint"]), str)
                        or parse_deadline(goal_spec[u["$constraint"]]) is None):
                    errs.append(f"V8 {i}: until may only bind a grounded ISO date constraint {sorted(DATE_CONSTRAINTS)}")
            elif not isinstance(u, str) or parse_deadline(u) is None:
                errs.append(f"V8 {i}: until must be an ISO date/datetime literal or a date constraint binding")
    else:
        where = params.get("where")
        if not isinstance(where, dict) or not where or len(where) > 4 or not all(
                isinstance(k, str) and isinstance(v, (str, int)) and not isinstance(v, bool) for k, v in where.items()):
            errs.append(f"V8 {i}: where must be a small object of scalar match fields")
        if _bounded_delay(params.get("timeout_after")) is None:
            errs.append(f"V8 {i}: an event wait needs a bounded timeout_after (no unbounded waits)")
        q = params.get("quorum")
        if q is not None and not (isinstance(q, int) and not isinstance(q, bool) and 1 <= q <= 10):
            errs.append(f"V8 {i}: quorum must be an integer 1..10")
        if "reply_to" in params and not (params["reply_to"] in anc and byid.get(params["reply_to"], {}).get("type") in EFFECT_TYPES):
            errs.append(f"V8 {i}: reply_to must be an upstream effect.email node")


def _check_evidence_node(i: str, params: dict[str, Any], anc: set[str], byid: dict[str, dict[str, Any]], errs: list[str]) -> None:
    nodes = params.get("nodes")
    if not (isinstance(nodes, list) and nodes and all(isinstance(x, str) for x in nodes)):
        errs.append(f"V11 {i}: nodes must be a non-empty list of upstream mcp.call ids")
        return
    refs = list(nodes)
    for pair in params.get("agree", []) or []:
        ok = isinstance(pair, dict) and all(isinstance(pair.get(k), dict) and isinstance(pair[k].get("node"), str)
                                            and isinstance(pair[k].get("path", ""), str) for k in ("a", "b"))
        if not ok:
            errs.append(f"V11 {i}: each agree entry needs a and b of the form {{node, path}}")
        else:
            refs += [pair["a"]["node"], pair["b"]["node"]]
    for r in refs:
        if r not in anc or byid.get(r, {}).get("type") != "mcp.call":
            errs.append(f"V11 {i}: {r!r} must be an upstream mcp.call node")


def validate_composed_plan(plan: dict[str, Any], *, goal_text: str, goal_spec: dict[str, Any], catalog: Any,
                           allowed_types: frozenset[str] = COMPOSED_TYPES, max_nodes: int = MAX_NODES) -> list[str]:
    """Rule violations of ``plan`` ({"nodes": [{id,type,params}], "edges": [[a, b]]}); empty list = valid.
    ``allowed_types`` / ``max_nodes`` default to the #27 vocabulary; the adaptive planner passes ADAPTIVE_TYPES."""
    errs: list[str] = []
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    if not isinstance(nodes, list) or not nodes:
        return ["V1 plan has no nodes"]
    if len(nodes) > max_nodes:
        errs.append(f"V1 {len(nodes)} nodes exceeds the limit of {max_nodes}")
    byid: dict[str, dict[str, Any]] = {}
    for n in nodes:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str) or not _ID.match(n["id"]):
            errs.append(f"V1 malformed node id in {str(n)[:80]}")
            continue
        if n["id"] in byid:
            errs.append(f"V1 duplicate node id {n['id']}")
        if n.get("type") not in allowed_types:
            errs.append(f"V1 {n['id']}: node type {n.get('type')!r} is not in the composable vocabulary {sorted(allowed_types)}")
        if not isinstance(n.get("params", {}), dict):
            errs.append(f"V1 {n['id']}: params must be an object")
        byid[n["id"]] = n
    edges = [tuple(e) for e in plan.get("edges", []) if isinstance(e, (list, tuple)) and len(e) == 2]
    try:
        validate_plan(list(byid), edges)  # type: ignore[arg-type]
    except ValueError as e:
        errs.append(f"V1 {e}")
    if errs:
        return errs  # structure is unusable: the graph rules below assume a sound DAG
    parents: dict[str, set[str]] = {i: set() for i in byid}
    children: dict[str, set[str]] = {i: set() for i in byid}
    for a, b in edges:
        parents[b].add(a)
        children[a].add(b)

    def ancestors(i: str) -> set[str]:
        out: set[str] = set()
        stack = list(parents[i])
        while stack:
            p = stack.pop()
            if p not in out:
                out.add(p)
                stack.extend(parents[p])
        return out

    def check_binding(nid: str, b: Any, where: str) -> None:
        keys = set(b)
        if "$constraint" in keys and keys <= {"$constraint", "path"}:
            if b["$constraint"] not in CONSTRAINT_KEYS or goal_spec.get(b["$constraint"]) in (None, "", []):
                errs.append(f"V2 {where}: $constraint {b['$constraint']!r} is not a grounded goal field")
        elif keys in ({"$out"}, {"$out", "path"}, {"$ref"}):
            target = b.get("$out", b.get("$ref"))
            if target not in byid or byid[target]["type"] != "mcp.call" or target not in ancestors(nid):
                errs.append(f"V2 {where}: binding target {target!r} must be an upstream mcp.call node")
        else:
            errs.append(f"V2 {where}: unsupported binding {sorted(keys)}")

    approvals = {i for i, n in byid.items() if n["type"] == "hitl.approval"}
    effects = {i for i, n in byid.items() if n["type"] in EFFECT_TYPES}

    for i, n in sorted(byid.items()):
        params = n.get("params", {})
        extra = set(params) - _PARAM_KEYS.get(n["type"], set())
        if "_loop_until" in params and allowed_types == ADAPTIVE_TYPES:
            extra.discard("_loop_until")
            guards = params["_loop_until"]
            if not (isinstance(guards, list) and 1 <= len(guards) <= 5
                    and all(isinstance(g, str) and byid.get(g, {}).get("type") == "wait.event"
                            and byid[g].get("params", {}).get("_loop_until") == guards for g in guards)
                    and (guards[0] == i or guards[0] in ancestors(i))
                    and n["type"] != "complete.check"):
                errs.append(f"V8 {i}: _loop_until must reference a bounded loop's entry event waits")
        if extra:
            hint = " (recipients come from directory reads, never literals)" if {"to_addrs", "to", "recipients", "cc", "bcc"} & extra else ""
            errs.append(f"V3 {i}: parameters {sorted(extra)} are not allowed on {n['type']}{hint}")
        if n["type"] == "mcp.call":
            server, tool, args = params.get("server"), params.get("tool"), params.get("args", {})
            if not catalog.has(server, tool):
                errs.append(f"V2 {i}: {server}.{tool} is not an allowlisted read tool in the catalog")
                continue
            if not isinstance(args, dict):
                errs.append(f"V2 {i}: args must be an object")
                continue
            masked = set()
            for k, v in args.items():
                if _is_binding(v):
                    masked.add(k)
                    check_binding(i, v, f"{i}.args.{k}")
                elif _has_binding(v):
                    errs.append(f"V2 {i}.args.{k}: bindings are only supported as a whole top-level argument")
            schema = catalog.schema(server, tool)
            props = schema.get("properties", {})
            for k in masked - set(props):
                errs.append(f"V2 {i}: bound argument {k!r} is not an input of {server}.{tool}")
            relaxed = {**schema, "required": [r for r in schema.get("required", []) if r not in masked]}
            literal = {k: v for k, v in args.items() if k not in masked}
            for e in sorted(Draft202012Validator(relaxed, format_checker=Draft202012Validator.FORMAT_CHECKER)
                            .iter_errors(literal), key=lambda e: list(e.absolute_path)):
                errs.append(f"V2 {i}: args invalid for {server}.{tool}: {e.message}")
        elif n["type"] == "effect.email":
            _check_effect(i, params, byid, ancestors(i), goal_text, check_binding, errs)
        elif n["type"] == "check.evidence":
            _check_evidence_node(i, params, ancestors(i), byid, errs)
        elif n["type"] in WAIT_TYPES:
            _check_wait(i, n, params, goal_spec, ancestors(i), byid, errs)
        elif n["type"] == "hitl.approval":
            for key in ("title", "question"):
                if not isinstance(params.get(key, ""), str):
                    errs.append(f"V1 {i}.{key} must be a string")
        # V3: anything entity-shaped must be quoted from the goal, whichever node carries it.
        for s in _strings({k: v for k, v in params.items() if not _is_binding(v)}):
            for m in _ENTITY.finditer(s):
                if not _in_text(m.group(0), goal_text):
                    errs.append(f"V3 {i}: {m.group(0)!r} looks like an entity but is not in the goal text (never invented)")

    # V4 approval dominance + the directory the approval renders from.
    gated_by: dict[str, set[str]] = {}
    for e in sorted(effects):
        near: set[str] = set()
        open_path = False
        seen, stack = set(), [e]
        while stack:
            cur = stack.pop()
            for p in parents[cur]:
                if p in seen:
                    continue
                seen.add(p)
                if p in approvals:
                    near.add(p)
                else:
                    stack.append(p)
            if cur != e and not parents[cur]:
                open_path = True
        if not parents[e]:
            open_path = True
        if open_path or not near:
            errs.append(f"V4 {e}: not dominated by a hitl.approval node (some path reaches it without an approval)")
        gated_by[e] = near
        directory = byid[e].get("params", {}).get("directory")
        for a in sorted(near):
            if directory not in ancestors(a):
                errs.append(f"V4 {e}: its directory read {directory!r} must be upstream of approval {a} so the approver sees the recipients")
    for a in sorted(approvals):
        if not any(a in near for near in gated_by.values()):
            errs.append(f"V4 {a}: a hitl.approval that gates no effect")

    # V11 contradictory specialists cannot silently reach an effect (adaptive vocabulary only).
    if "check.evidence" in allowed_types:
        dirs = {byid[e].get("params", {}).get("directory") for e in effects}
        for a in sorted({a for near in gated_by.values() for a in near}):
            reads = {r for r in ancestors(a) if byid[r]["type"] == "mcp.call" and r not in dirs}
            if len({byid[r]["params"].get("server") for r in reads}) >= 2:
                covered: set[str] = set()
                for chk in (x for x in ancestors(a) if byid[x]["type"] == "check.evidence"):
                    covered |= set(byid[chk].get("params", {}).get("nodes") or [])
                if not reads <= covered:
                    errs.append(f"V11 {a}: reads from several servers {sorted(reads - covered)} feed this approval without a "
                                "check.evidence node covering them (contradictory specialists must open a ticket)")

    # V5 sink, V6 non-trivial.
    sinks = [i for i, n in byid.items() if n["type"] == "complete.check"]
    if len(sinks) != 1:
        errs.append(f"V5 exactly one complete.check sink is required (found {len(sinks)})")
    else:
        s = sinks[0]
        if children[s]:
            errs.append("V5 complete.check must be the final node (it has downstream nodes)")
        if (missing := set(byid) - ancestors(s) - {s}):
            errs.append(f"V5 complete.check must depend on every node; not upstream of it: {sorted(missing)}")
    if not any(n["type"] == "mcp.call" for n in byid.values()):
        errs.append("V6 a plan needs at least one allowlisted read")
    return errs


def _check_effect(i: str, params: dict[str, Any], byid: dict[str, dict[str, Any]], anc: set[str], goal_text: str,
                  check_binding: Any, errs: list[str]) -> None:
    kinds = [k for k in ("vendor_ids", "party_roles") if k in params]
    if len(kinds) != 1:
        errs.append(f"V3 {i}: exactly one of vendor_ids / party_roles selects the recipients (recipients are never literal)")
        return
    kind = kinds[0]
    directory = params.get("directory")
    node = byid.get(directory)
    if node is None or node["type"] != "mcp.call" or (node["params"].get("server"), node["params"].get("tool")) != _DIRECTORY_FOR[kind]:
        errs.append(f"V3 {i}: {kind} must resolve from an upstream {'.'.join(_DIRECTORY_FOR[kind])} read (directory={directory!r})")
    elif directory not in anc:
        errs.append(f"V3 {i}: directory read {directory!r} must be an ancestor of the effect")
    sel = params[kind]
    if _is_binding(sel):
        if kind != "vendor_ids":
            errs.append(f"V3 {i}: party_roles must be a literal list quoted from the goal")
        else:
            check_binding(i, sel, f"{i}.{kind}")
    elif not (isinstance(sel, list) and sel and all(isinstance(x, str) and x for x in sel)):
        errs.append(f"V3 {i}: {kind} must be a non-empty list of strings or a binding")
    else:
        for x in sel:
            if not _in_text(x, goal_text):
                errs.append(f"V3 {i}: {kind} entry {x!r} is not in the goal text; recipients are never invented")
    for key in ("subject", "body_text"):
        v = params.get(key)
        if key == "subject" and not (isinstance(v, str) and v.strip()):
            errs.append(f"V3 {i}: subject is required")
        if v is not None and (not isinstance(v, str) or len(v) > 4000):
            errs.append(f"V3 {i}: {key} must be a string of at most 4000 characters")
    if params.get("mode", "COMMIT") not in ("COMMIT", "DRAFT"):
        errs.append(f"V3 {i}: mode must be COMMIT or DRAFT")


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def has_effects(plan: dict[str, Any]) -> bool:
    return any(n.get("type") in EFFECT_TYPES for n in plan.get("nodes", []))


def validate_recipients_in_directory(plan: dict[str, Any], *, goal_text: str, goal_spec: dict[str, Any],
                                     vendors: list[dict[str, Any]], parties: list[dict[str, Any]]) -> list[str]:
    """V7: recipients named (or addresses quoted) in the goal must exist in the directory. Same eligibility the run
    uses (``ComposedEmail._resolve``): an ACTIVE prequalified vendor, or a party with an address."""
    errs: list[str] = []
    by_id = {v.get("vendor_id"): v for v in vendors}
    roles = {str(p.get("role", "")).casefold() for p in parties if p.get("email")}
    known = {str(v.get("rfq_email", "")).casefold() for v in vendors} | {str(p.get("email", "")).casefold() for p in parties}
    for n in plan.get("nodes", []):
        if n.get("type") not in EFFECT_TYPES:
            continue
        params = n.get("params", {})
        sel = params.get("vendor_ids")
        if _is_binding(sel) and sel.get("$constraint") == "vendor_pool":
            sel = goal_spec.get("vendor_pool") or []
        for vid in sel if isinstance(sel, list) else []:
            v = by_id.get(vid)
            if v is None:
                errs.append(f"V7 {n['id']}: vendor {vid!r} is not in the ERP vendor directory (MISSING_DATA: nothing can be sent to it)")
            elif not v.get("prequalified") or v.get("status") != "ACTIVE":
                errs.append(f"V7 {n['id']}: vendor {vid!r} is not an ACTIVE prequalified vendor in the directory")
        for role in params.get("party_roles") or []:
            if str(role).casefold() not in roles:
                errs.append(f"V7 {n['id']}: role {role!r} has no address in the project directory (MISSING_DATA)")
    if has_effects(plan):
        for addr in dict.fromkeys(_EMAIL.findall(goal_text)):
            if addr.casefold() not in known:
                errs.append(f"V7 the goal quotes {addr!r}, which is not an address in the ERP / project directory (MISSING_DATA)")
    return errs
