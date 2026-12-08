"""Planner IR for unfamiliar jobs (E7 features 38/39): typed waits (plain nodes), bounded fan-out and bounded loops.

The engine executes a static DAG, so ``fanout`` and ``loop`` are IR constructs that ``expand_ir`` unrolls into ordinary
nodes BEFORE validation; the validator and the engine only ever see the expanded plan. Every cap is enforced here:

``fanout``  params ``{"over": [<id quoted from the goal>, ...] | {"$constraint": "vendor_pool"}, "max_width": n,
            "body": [<node>, ...]}``. One instance of ``body`` per item (``"$item"`` / ``{item}`` substituted), at most
            ``MAX_FANOUT`` (8) instances; items are quoted from the goal text or come from the grounded ``vendor_pool``.
``loop``    params ``{"max_iterations": n <= MAX_LOOP (5), "body": [<node>, ...]}``. Iteration i+1 starts after iteration i
            finishes (``{iter}`` substituted). Optional ``until_event`` names an entry ``wait.event`` in the body:
            a matching event skips the remaining body nodes, including later iterations and pending approvals.
            Timeouts continue. Without it the loop runs exactly ``max_iterations`` times. Every effect still needs
            its own approval (V4 runs on the expanded plan).

No nesting (a body holds only plain nodes) and the expanded plan is capped by the validator's node limit.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_FANOUT = 8
MAX_LOOP = 5
COMPOSITES = frozenset({"fanout", "loop"})
_REF_KEYS = frozenset({"directory", "reply_to", "$out", "$ref", "node"})
_REF_LIST_KEYS = frozenset({"nodes"})


def normalize_ir(data: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Model output (``params_json`` strings) -> IR dict ``{"nodes": [{id, type, params, after}]}``."""
    nodes = []
    for n in data["nodes"]:
        try:
            params = json.loads(n["params_json"])
        except ValueError:
            return None, f"node {n['id']}: params_json is not valid JSON"
        if not isinstance(params, dict):
            return None, f"node {n['id']}: params_json must encode an object"
        nodes.append({"id": n["id"], "type": n["type"], "params": params, "after": list(n["after"])})
    return {"nodes": nodes}, ""


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _rewrite(v: Any, ids: dict[str, str], subs: dict[str, Any]) -> Any:
    """Rename node references (only in reference positions) and substitute ``$item`` / ``{item}`` / ``{iter}``."""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k in _REF_KEYS and isinstance(x, str):
                out[k] = ids.get(x, x)
            elif k in _REF_LIST_KEYS and isinstance(x, list) and all(isinstance(y, str) for y in x):
                out[k] = [ids.get(y, y) for y in x]
            else:
                out[k] = _rewrite(x, ids, subs)
        return out
    if isinstance(v, list):
        return [_rewrite(x, ids, subs) for x in v]
    if isinstance(v, str):
        if v == "$item" and "item" in subs:
            return subs["item"]
        for key, val in subs.items():
            v = v.replace("{" + key + "}", str(val))
        return v
    return v


def _body(c: dict[str, Any], errs: list[str]) -> list[dict[str, Any]]:
    body = c["params"].get("body")
    if not isinstance(body, list) or not body:
        errs.append(f"V1 {c['id']}: {c['type']} needs a non-empty body")
        return []
    ok = []
    for b in body:
        if not isinstance(b, dict) or not isinstance(b.get("id"), str) or not isinstance(b.get("type"), str) \
                or not isinstance(b.get("params", {}), dict) or not isinstance(b.get("after", []), list):
            errs.append(f"V1 {c['id']}: malformed body node {str(b)[:80]}")
        elif b["type"] in COMPOSITES:
            errs.append(f"V1 {c['id']}: {b['type']} cannot be nested inside a {c['type']} body")
        else:
            ok.append({"id": b["id"], "type": b["type"], "params": b.get("params", {}), "after": list(b.get("after", []))})
    if len({b["id"] for b in ok}) != len(ok):
        errs.append(f"V1 {c['id']}: duplicate ids in the body")
    return ok


def _instance(c: dict[str, Any], body: list[dict[str, Any]], suffix: str, subs: dict[str, Any]
              ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """(nodes with RAW outer refs left in ``after``, entry ids, exit ids) for one unrolled copy of ``body``."""
    local = {b["id"]: f"{b['id']}__{suffix}" for b in body}
    nodes, has_local_parent, has_child = [], set(), set()
    for b in body:
        after_local = [a for a in b["after"] if a in local]
        after_outer = [a for a in b["after"] if a not in local]
        has_local_parent |= {local[b["id"]]} if after_local else set()
        has_child |= {local[a] for a in after_local}
        nodes.append({"id": local[b["id"]], "type": b["type"], "params": _rewrite(b["params"], local, subs),
                      "after": [local[a] for a in after_local] + after_outer, "_outer": after_outer})
    entries = [n["id"] for n in nodes if n["id"] not in has_local_parent]
    exits = [n["id"] for n in nodes if n["id"] not in has_child]
    return nodes, entries, exits


def expand_ir(ir: dict[str, Any], *, goal_text: str, goal_spec: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """IR -> ``({"nodes": [{id,type,params}], "edges": [[a,b]]}, [])`` or ``(None, errors)``."""
    errs: list[str] = []
    flat: list[dict[str, Any]] = []          # nodes with an ``after`` list that may name composite ids
    exits: dict[str, list[str]] = {}
    entry_after: dict[str, list[str]] = {}   # entry node id -> the composite's own ``after``
    seen: set[str] = set()
    for n in ir.get("nodes", []):
        if n["id"] in seen:
            errs.append(f"V1 duplicate node id {n['id']}")
        seen.add(n["id"])
        if n["type"] not in COMPOSITES:
            flat.append(dict(n))
            continue
        body = _body(n, errs)
        if not body:
            continue
        if n["type"] == "fanout":
            over = n["params"].get("over")
            if isinstance(over, dict) and set(over) == {"$constraint"} and over["$constraint"] == "vendor_pool":
                items = goal_spec.get("vendor_pool") or []
                if not items:
                    errs.append(f"V2 {n['id']}: vendor_pool is not a grounded goal field")
            else:
                items = over if isinstance(over, list) else []
                for it in items:
                    if not (isinstance(it, str) and it and re.search(rf"(?<![\w-]){re.escape(it)}(?![\w-])", goal_text, re.I)):
                        errs.append(f"V3 {n['id']}: fan-out item {it!r} is not quoted from the goal text")
            cap = n["params"].get("max_width", MAX_FANOUT)
            if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= MAX_FANOUT:
                errs.append(f"V1 {n['id']}: max_width must be an integer 1..{MAX_FANOUT}")
                continue
            if not items or not all(isinstance(i, str) and i for i in items):
                errs.append(f"V1 {n['id']}: fan-out needs a non-empty list of string items")
                continue
            if len(items) > cap:
                errs.append(f"V1 {n['id']}: fan-out over {len(items)} items exceeds max_width {cap}")
                continue
            slugs = [_slug(i) for i in items]
            if len(set(slugs)) != len(slugs):
                errs.append(f"V1 {n['id']}: fan-out items collide after id normalization")
                continue
            copies = [(slug, {"item": item}) for slug, item in zip(slugs, items)]
            chain = False
        else:
            k = n["params"].get("max_iterations")
            if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= MAX_LOOP:
                errs.append(f"V1 {n['id']}: max_iterations must be an integer 1..{MAX_LOOP} (loops are bounded)")
                continue
            until = n["params"].get("until_event")
            if until is not None:
                wait = next((b for b in body if b["id"] == until and b["type"] == "wait.event"), None)
                if wait is None or any(a in {b["id"] for b in body} for a in wait["after"]):
                    errs.append(f"V8 {n['id']}: until_event must name an entry wait.event in the loop body")
                    continue
                # All body work must follow the wait, so no reminder can precede the event/timeout decision.
                reached = {until}
                for _ in body:
                    reached |= {b["id"] for b in body if any(a in reached for a in b["after"])}
                if reached != {b["id"] for b in body}:
                    errs.append(f"V8 {n['id']}: every body node must follow until_event")
                    continue
            copies = [(f"i{i}", {"iter": i}) for i in range(1, k + 1)]
            chain = True
        prev_exits: list[str] | None = None
        all_exits: list[str] = []
        for suffix, subs in copies:
            nodes, entries, ex = _instance(n, body, suffix, subs)
            if chain and n["params"].get("until_event"):
                for node in nodes:
                    node["params"]["_loop_until"] = [f"{n['params']['until_event']}__{s}" for s, _ in copies]
            for e in entries:
                entry_after[e] = list(n["after"]) if not chain or prev_exits is None else list(prev_exits)
            flat += nodes
            prev_exits = ex
            all_exits = ex if chain else all_exits + ex
        exits[n["id"]] = all_exits
    if errs:
        return None, errs
    ids = [n["id"] for n in flat]
    if len(set(ids)) != len(ids):
        return None, ["V1 duplicate node id after expansion: " + ", ".join(sorted({i for i in ids if ids.count(i) > 1}))]
    edges: list[list[str]] = []
    for n in flat:
        parents = list(n.get("after", []))
        if n["id"] in entry_after:       # a body entry: the composite's own predecessors (or the previous iteration)
            parents = [p for p in parents if p not in n.get("_outer", [])] + entry_after[n["id"]] + list(n.get("_outer", []))
        for p in parents:
            for src in exits.get(p, [p]):
                if [src, n["id"]] not in edges:
                    edges.append([src, n["id"]])
    return {"nodes": [{"id": n["id"], "type": n["type"], "params": n["params"]} for n in flat], "edges": edges}, []
