"""Versioned structural replanning (E7 features 40/41): ``plan_version`` transitions that keep what is unaffected,
invalidate what changed, and never let a superseded node dispatch.

A revision is ONE transaction and ONE ``PLAN_REVISED`` event (so it survives a restart and replays: ``verify_resume``
folds it). The stored DAG is append-only for edges, so nothing is edited in place:

  * every node gets a content signature S = hash(type, params with node references replaced by the referent's S, sorted
    parent S). Ids play no part, so a model that renames or reorders nodes cannot make unchanged work look new;
  * an approval additionally has a packet signature P = hash(S, S of every effect it gates, up to the next approval): the
    approver bound exactly those effects, so a changed effect changes the approval;
  * new node matches old live node iff S (and, for an approval, P) are equal  ->  PRESERVED (status, output and any
    receipts untouched). Unmatched new nodes are ADDED (a fresh stored id when the planner's id is already taken);
    unmatched old live nodes are SUPERSEDED: status SKIPPED (a terminal "done" state that no scheduler path claims), their
    open waits are cancelled and their tickets (OPEN or APPROVED) become SUPERSEDED, which kills every unconsumed receipt
    (receipts require an APPROVED ticket) so the old packet can never authorize a send;
  * a revision that would supersede, or re-gate, an effect that already has a PREPARED/COMMITTED ledger row is REFUSED
    (``RevisionRefused``, nothing changes): a sent effect is never silently re-run or pretended undone; the caller
    cancels or compensates it explicitly.

Limits (stated): only plans in the planner vocabulary (composed + wait nodes) can be revised; a loop/fan-out is revised as
its expansion; an approval whose gated effect set changed is replaced even if its own text did not.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from amber_harness import core
from amber_harness.core import EngineError
from amber_harness.events import canonical, emit, refresh_job_status, sha256_hex
from amber_harness.graph import topo_order
from amber_harness.planner.plan_validator import ADAPTIVE_TYPES, EFFECT_TYPES

_REF_KEYS = frozenset({"directory", "reply_to", "$out", "$ref", "node"})
_REF_LIST_KEYS = frozenset({"nodes", "_loop_until"})
_FINISHED = ("CANCELLED", "SUCCEEDED")


class RevisionRefused(EngineError):
    def __init__(self, message: str) -> None:
        super().__init__("CONFLICT", message)


def _norm(v: Any, sig_of: dict[str, str]) -> Any:
    if isinstance(v, dict):
        return {k: (("@" + sig_of.get(x, x)) if k in _REF_KEYS and isinstance(x, str)
                    else sorted("@" + sig_of.get(y, y) for y in x) if k in _REF_LIST_KEYS and isinstance(x, list)
                    and all(isinstance(y, str) for y in x) else _norm(x, sig_of)) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x, sig_of) for x in v]
    return v


def node_signatures(nodes: dict[str, dict[str, Any]], edges: list[tuple[str, str]]) -> dict[str, str]:
    parents: dict[str, set[str]] = {i: set() for i in nodes}
    for a, b in edges:
        parents[b].add(a)
    order = topo_order(list(nodes), edges)

    def signatures(guard_sigs: dict[str, str] | None) -> dict[str, str]:
        sig: dict[str, str] = {}
        for i in order:
            n = nodes[i]
            params = dict(n.get("params", {}))
            guards = params.pop("_loop_until", None)
            normalized = _norm(params, sig)
            if guards is not None and guard_sigs is not None:
                normalized["_loop_until"] = sorted(guard_sigs[g] for g in guards)
            sig[i] = sha256_hex(canonical({"t": n["type"], "p": normalized,
                                           "after": sorted(sig[p] for p in parents[i])}))
        return sig

    # Loop stop lists reference themselves and future iterations. Use signatures without guards for those
    # references, then include the predicates in the final signatures. Renaming an equivalent plan stays a no-op.
    return signatures(signatures(None))


def packet_signatures(nodes: dict[str, dict[str, Any]], edges: list[tuple[str, str]], sig: dict[str, str]) -> dict[str, str]:
    children: dict[str, set[str]] = {i: set() for i in nodes}
    for a, b in edges:
        children[a].add(b)
    out: dict[str, str] = {}
    for i, n in nodes.items():
        if n["type"] != "hitl.approval":
            continue
        gated, seen, stack = [], {i}, list(children[i])
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            if nodes[x]["type"] == "hitl.approval":
                continue  # the next approval gates what lies beyond it
            if nodes[x]["type"] in EFFECT_TYPES:
                gated.append(sig[x])
            stack.extend(children[x])
        out[i] = sha256_hex(canonical({"s": sig[i], "gated": sorted(gated)}))
    return out


def gated_effect_ids(nodes: dict[str, dict[str, Any]], edges: list[tuple[str, str]], approval: str) -> set[str]:
    children: dict[str, set[str]] = {i: set() for i in nodes}
    for a, b in edges:
        children[a].add(b)
    out, seen, stack = set(), {approval}, list(children[approval])
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        if nodes[x]["type"] == "hitl.approval":
            continue
        if nodes[x]["type"] in EFFECT_TYPES:
            out.add(x)
        stack.extend(children[x])
    return out


# ---------------------------------------------------------------------------------------------- stored plan
def superseded_ids(c: sqlite3.Connection, job_id: str) -> set[str]:
    out: set[str] = set()
    for (payload,) in c.execute("SELECT payload FROM event_log WHERE job_id=? AND event_type='PLAN_REVISED' ORDER BY seq",
                                (job_id,)):
        out |= set(json.loads(payload).get("superseded", []))
    return out


def live_plan(c: sqlite3.Connection, job_id: str) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """The live (not superseded) stored nodes ``{id: {type, params, status}}`` and the edges among them."""
    dead = superseded_ids(c, job_id)
    nodes = {r["node_id"]: {"type": r["node_type"], "params": json.loads(r["params"]), "status": r["status"]}
             for r in c.execute("SELECT node_id, node_type, params, status FROM dag_nodes WHERE job_id=?", (job_id,))
             if r["node_id"] not in dead}
    edges = [(r[0], r[1]) for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (job_id,))
             if r[0] in nodes and r[1] in nodes]
    return nodes, edges


def plan_version(c: sqlite3.Connection, job_id: str) -> int:
    return int(core.job_row(c, job_id)["plan_version"])


def _sent(c: sqlite3.Connection, job_id: str, node_id: str) -> bool:
    """The node has any ledger row that is not a terminal refusal: it may already have reached a provider."""
    return c.execute("SELECT 1 FROM idempotency_ledger WHERE job_id=? AND node_id=? AND status!='FAILED' LIMIT 1",
                     (job_id, node_id)).fetchone() is not None


def _ref_rewrite(v: Any, ids: dict[str, str]) -> Any:
    if isinstance(v, dict):
        return {k: (ids.get(x, x) if k in _REF_KEYS and isinstance(x, str)
                    else [ids.get(y, y) for y in x] if k in _REF_LIST_KEYS and isinstance(x, list)
                    and all(isinstance(y, str) for y in x) else _ref_rewrite(x, ids)) for k, x in v.items()}
    if isinstance(v, list):
        return [_ref_rewrite(x, ids) for x in v]
    return v


# ---------------------------------------------------------------------------------------------- the diff
def diff_plan(c: sqlite3.Connection, job_id: str, new_plan: dict[str, Any]) -> dict[str, Any]:
    """Pure read: what a revision to ``new_plan`` would preserve, add and supersede (new ids are the planner's)."""
    old_nodes, old_edges = live_plan(c, job_id)
    new_nodes = {n["id"]: {"type": n["type"], "params": n.get("params", {})} for n in new_plan["nodes"]}
    new_edges = [tuple(e) for e in new_plan.get("edges", [])]
    s_old, s_new = node_signatures(old_nodes, old_edges), node_signatures(new_nodes, new_edges)
    p_old, p_new = packet_signatures(old_nodes, old_edges, s_old), packet_signatures(new_nodes, new_edges, s_new)

    def key(sig: dict[str, str], pk: dict[str, str], i: str) -> str:
        return sig[i] + ":" + pk.get(i, "")
    pool: dict[str, list[str]] = {}
    for i in sorted(old_nodes):
        pool.setdefault(key(s_old, p_old, i), []).append(i)
    matched: dict[str, str] = {}   # new logical id -> old stored id
    for i in sorted(new_nodes):
        bucket = pool.get(key(s_new, p_new, i))
        if bucket:
            matched[i] = bucket.pop(0)
    kept_old = set(matched.values())
    return {"old_nodes": old_nodes, "old_edges": old_edges, "new_nodes": new_nodes, "new_edges": new_edges,
            "matched": matched, "added": sorted(set(new_nodes) - set(matched)),
            "superseded": sorted(set(old_nodes) - kept_old)}


def apply_revision(c: sqlite3.Connection, job_id: str, new_plan: dict[str, Any], *, reason: str, requested_by: str,
                   known_types: set[str], side_effecting_types: set[str]) -> dict[str, Any]:
    """Apply ``new_plan`` as plan_version+1 in the caller's transaction (see the module docstring)."""
    job = core.job_row(c, job_id)
    if job["status"] in _FINISHED:
        raise RevisionRefused(f"job {job_id} is {job['status']}; a finished job is not revised")
    if not c.execute("SELECT 1 FROM dag_nodes WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
        raise RevisionRefused(f"job {job_id} has no plan yet; submit one instead")
    unknown = sorted({n["type"] for n in new_plan["nodes"]} - known_types)
    if unknown:
        raise EngineError("INVALID_INPUT", f"unknown node types: {unknown}")
    d = diff_plan(c, job_id, new_plan)
    old_nodes, old_edges = d["old_nodes"], d["old_edges"]
    foreign = sorted({n["type"] for n in old_nodes.values()} - ADAPTIVE_TYPES)
    if foreign:
        raise RevisionRefused(f"job {job_id} was not planned by the adaptive planner (node types {foreign}); "
                              "use steering / a new job instead")
    if not d["added"] and not d["superseded"]:
        return {"changed": False, "plan_version": job["plan_version"], "preserved": sorted(d["matched"].values()),
                "added": [], "superseded": [], "invalidated_approvals": [], "regated": [], "id_map": {}}
    sup = set(d["superseded"])
    # Re-gated effects: preserved effect nodes whose old approval is superseded must wait for the replacement approval.
    regated: set[str] = set()
    for a in sup:
        if old_nodes[a]["type"] == "hitl.approval":
            regated |= gated_effect_ids(old_nodes, old_edges, a) - sup
    for nid in sorted(sup | regated):
        if old_nodes[nid]["type"] in EFFECT_TYPES and _sent(c, job_id, nid):
            raise RevisionRefused(f"effect {nid} already has a PREPARED/COMMITTED ledger row; a sent effect is never "
                                  "silently superseded. Cancel the job or compensate it first")
    pv = int(job["plan_version"]) + 1
    taken = {r[0] for r in c.execute("SELECT node_id FROM dag_nodes WHERE job_id=?", (job_id,))}
    ids: dict[str, str] = dict(d["matched"])
    for i in d["added"]:
        sid, n = i, 1
        while sid in taken:
            n += 1
            sid = f"{i}.v{pv}" if n == 2 else f"{i}.v{pv}x{n}"
        ids[i] = sid
        taken.add(sid)
    import secrets
    proj: list[dict[str, Any]] = [{"t": "job", "plan_version": pv}]
    invalidated: list[str] = []
    for nid in sorted(sup):
        c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?", (job_id, nid))
        if old_nodes[nid]["status"] != "SKIPPED":
            proj.append({"t": "node", "id": nid, "status": "SKIPPED"})
        for (wid,) in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND node_id=? AND status='OPEN'", (job_id, nid)):
            proj.append({"t": "wait", "id": wid, "status": "CANCELLED"})
        for (hid, hstatus) in c.execute("SELECT hitl_id, status FROM hitl_requests WHERE job_id=? AND node_id=?"
                                        " AND status IN ('OPEN','APPROVED')", (job_id, nid)).fetchall():
            proj.append({"t": "hitl", "id": hid, "status": "SUPERSEDED", "nonce": secrets.token_hex(16),
                         "resolved_by": "system:revision"})
            invalidated.append(hid)
    for nid in sorted(regated):
        if old_nodes[nid]["status"] in ("READY", "RUNNING", "WAITING"):
            for (wid,) in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND node_id=? AND status='OPEN'", (job_id, nid)):
                proj.append({"t": "wait", "id": wid, "status": "CANCELLED"})
            c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?", (job_id, nid))
            proj.append({"t": "node", "id": nid, "status": "PENDING"})
    for i in d["added"]:
        n = d["new_nodes"][i]
        proj.append({"t": "node", "id": ids[i], "node_type": n["type"], "status": "PENDING",
                     "params": _ref_rewrite(n["params"], ids), "side_effecting": n["type"] in side_effecting_types,
                     "max_attempts": 3})
    have = {(r[0], r[1]) for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (job_id,))}
    for a, b in d["new_edges"]:
        e = (ids[a], ids[b])
        if e not in have:
            proj.append({"t": "edge", "from": e[0], "to": e[1]})
            have.add(e)
    id_map = {k: v for k, v in ids.items() if k != v}
    emit(c, job_id, "PLAN_REVISED", payload={
        "from_version": pv - 1, "to_version": pv, "reason": reason, "requested_by": requested_by,
        "preserved": sorted(d["matched"].values()), "added": sorted(ids[i] for i in d["added"]), "superseded": sorted(sup),
        "regated": sorted(regated), "invalidated_hitl": sorted(invalidated), "id_map": id_map,
        "plan_hash": sha256_hex(canonical(new_plan))}, proj=proj, actor=f"human:{requested_by}")
    core.promote_ready(c, job_id)
    refresh_job_status(c, job_id)
    core.maybe_checkpoint(c, job_id, force=True)
    return {"changed": True, "plan_version": pv, "preserved": sorted(d["matched"].values()),
            "added": sorted(ids[i] for i in d["added"]), "superseded": sorted(sup), "regated": sorted(regated),
            "invalidated_approvals": sorted(invalidated), "id_map": id_map}
