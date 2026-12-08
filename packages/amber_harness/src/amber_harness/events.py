"""Event log = source of truth; tables are projections applied from the SAME event payload.

Every state change is ``emit(...)``-ed with a list of projection mutations (``proj``). ``emit``
inserts the event and then applies ``proj`` to the tables with ``apply_proj`` inside the caller's
transaction. ``fold`` applies the identical ``proj`` records to an in-memory state, so
``fold(events) == projection_snapshot(tables)`` holds by construction and is asserted by tests
(``state_hash``). Timestamps, leases, attempts and nonces are deliberately NOT part of the state.

proj record shapes (``t`` = target):
  {"t":"node","id":..,"status":..,["node_type","params","side_effecting","max_attempts"] on create, ["output_ref"]}
  {"t":"edge","from":..,"to":..,"kind":..}
  {"t":"hitl","id":..,"status":.., [full ticket fields on create], ["nonce","resolution","resolved_by"]}
  {"t":"wait","id":..,"status":.., [node_id, wait_kind, match_spec, quorum_n, wake_at on create], ["satisfied_by"]}
  {"t":"job","plan_version":..} | {"t":"job","cancelled":true}
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

EVENT_TYPES = frozenset({
    "JOB_CREATED", "PLAN_COMPILED", "PLAN_REVISED", "NODE_READY", "NODE_STARTED", "NODE_SUCCEEDED",
    "NODE_FAILED", "NODE_RETRY_SCHEDULED", "NODE_INVALIDATED", "NODE_WAITING", "NODE_WOKEN",
    "SIDE_EFFECT_PREPARED", "SIDE_EFFECT_COMMITTED", "SIDE_EFFECT_COMPENSATED", "ARTIFACT_INGESTED",
    "ARTIFACT_SUPERSEDED", "EXTERNAL_EVENT_RECEIVED", "HITL_OPENED", "HITL_RESOLVED", "CONSTRAINT_CHANGED",
    "BUDGET_WARNING", "BUDGET_EXCEEDED", "MCP_CALL_STARTED", "MCP_CALL_INTERRUPTED", "JOB_SUCCEEDED", "JOB_FAILED", "JOB_CANCELLED",
})
NODE_STATUSES = ("PENDING", "READY", "RUNNING", "WAITING", "SUCCEEDED", "FAILED", "STALE", "SATISFIED",
                 "SKIPPED", "CANCELLED")
DONE = frozenset({"SUCCEEDED", "SATISFIED", "SKIPPED"})
NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_hex(s: str | bytes) -> str:
    return hashlib.sha256(s.encode() if isinstance(s, str) else s).hexdigest()


class DuplicateEvent(Exception):
    def __init__(self, seq: int):
        self.seq = seq


def existing_dedupe(c: sqlite3.Connection, job_id: str, dedupe_key: str) -> int | None:
    r = c.execute("SELECT seq FROM event_log WHERE job_id=? AND dedupe_key=?", (job_id, dedupe_key)).fetchone()
    return r[0] if r else None


def emit(c: sqlite3.Connection, job_id: str, event_type: str, *, node_id: str | None = None,
         payload: dict[str, Any] | None = None, proj: list[dict[str, Any]] | None = None,
         dedupe_key: str | None = None, actor: str = "system", causation_seq: int | None = None) -> int:
    """Append one event and apply its projections. Raises DuplicateEvent on a known dedupe_key."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type!r}")
    if dedupe_key is not None:
        dup = existing_dedupe(c, job_id, dedupe_key)
        if dup is not None:
            raise DuplicateEvent(dup)
    pv = c.execute("SELECT plan_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
    body = dict(payload or {})
    if proj:
        body["_proj"] = proj
    cur = c.execute(
        "INSERT INTO event_log(job_id,event_type,node_id,payload,dedupe_key,causation_seq,actor,plan_version)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (job_id, event_type, node_id, canonical(body), dedupe_key, causation_seq, actor, pv))
    seq = int(cur.lastrowid)
    for p in proj or []:
        apply_proj(c, job_id, p, seq)
    c.execute(f"UPDATE jobs SET last_event_seq=?, updated_at={NOW_SQL} WHERE job_id=?", (seq, job_id))
    return seq


def apply_proj(c: sqlite3.Connection, job_id: str, p: dict[str, Any], seq: int) -> None:
    t = p["t"]
    if t == "node":
        exists = c.execute("SELECT 1 FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, p["id"])).fetchone()
        if not exists:
            pv = c.execute("SELECT plan_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
            c.execute("INSERT INTO dag_nodes(job_id,node_id,node_type,status,params,side_effecting,max_attempts,"
                      "plan_version) VALUES (?,?,?,?,?,?,?,?)",
                      (job_id, p["id"], p["node_type"], p["status"], canonical(p.get("params", {})),
                       1 if p.get("side_effecting") else 0, int(p.get("max_attempts", 3)), pv))
        else:
            sets, args = [f"status=?", f"updated_at={NOW_SQL}"], [p["status"]]
            if "output_ref" in p:
                sets.append("output_ref=?")
                args.append(p["output_ref"])
            c.execute(f"UPDATE dag_nodes SET {', '.join(sets)} WHERE job_id=? AND node_id=?", (*args, job_id, p["id"]))
    elif t == "edge":
        c.execute("INSERT INTO dag_edges(job_id,from_node,to_node,edge_kind) VALUES (?,?,?,?)",
                  (job_id, p["from"], p["to"], p.get("kind", "data")))
    elif t == "hitl":
        if "title" in p:  # create
            c.execute("INSERT INTO hitl_requests(hitl_id,job_id,node_id,trigger_type,severity,status,title,question,"
                      "options,proposed_diff,citation_ids,decision_nonce,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (p["id"], job_id, p["node_id"], p["trigger_type"], p["severity"], p["status"], p["title"],
                       p["question"], canonical(p["options"]),
                       canonical(p["proposed_diff"]) if p.get("proposed_diff") is not None else None,
                       canonical(p.get("citation_ids", [])), p["nonce"], p.get("expires_at")))
        else:
            sets, args = ["status=?"], [p["status"]]
            for col, key in (("decision_nonce", "nonce"), ("resolved_by", "resolved_by")):
                if key in p:
                    sets.append(f"{col}=?")
                    args.append(p[key])
            if "resolution" in p:
                sets += ["resolution=?", f"resolved_at={NOW_SQL}"]
                args.append(canonical(p["resolution"]))
            c.execute(f"UPDATE hitl_requests SET {', '.join(sets)} WHERE hitl_id=?", (*args, p["id"]))
    elif t == "wait":
        if "wait_kind" in p:
            c.execute("INSERT INTO waits(wait_id,job_id,node_id,wait_kind,match_spec,quorum_n,wake_at,status)"
                      " VALUES (?,?,?,?,?,?,?,?)",
                      (p["id"], job_id, p["node_id"], p["wait_kind"], canonical(p["match_spec"]), p.get("quorum_n"),
                       p.get("wake_at"), p["status"]))
        else:
            c.execute("UPDATE waits SET status=?, satisfied_by=COALESCE(?, satisfied_by) WHERE wait_id=?",
                      (p["status"], p.get("satisfied_by"), p["id"]))
    elif t == "job":
        if "plan_version" in p:
            c.execute("UPDATE jobs SET plan_version=? WHERE job_id=?", (p["plan_version"], job_id))
        if p.get("cancelled"):
            c.execute("UPDATE jobs SET status='CANCELLED' WHERE job_id=?", (job_id,))
    else:
        raise ValueError(f"unknown proj target {t!r}")


# ---------------------------------------------------------------- fold / snapshot / hash
def empty_state() -> dict[str, Any]:
    return {"job": {"plan_version": 0, "cancelled": False}, "nodes": {}, "edges": [], "hitl": {}, "waits": {}}


def fold_apply(state: dict[str, Any], p: dict[str, Any]) -> None:
    t = p["t"]
    if t == "node":
        n = state["nodes"].setdefault(p["id"], {"node_type": p.get("node_type"), "status": None, "output_ref": None})
        n["status"] = p["status"]
        if "output_ref" in p:
            n["output_ref"] = p["output_ref"]
    elif t == "edge":
        state["edges"].append([p["from"], p["to"]])
    elif t == "hitl":
        h = state["hitl"].setdefault(p["id"], {"node_id": p.get("node_id"), "status": None})
        h["status"] = p["status"]
    elif t == "wait":
        w = state["waits"].setdefault(p["id"], {"node_id": p.get("node_id"), "status": None})
        w["status"] = p["status"]
    elif t == "job":
        if "plan_version" in p:
            state["job"]["plan_version"] = p["plan_version"]
        if p.get("cancelled"):
            state["job"]["cancelled"] = True


def fold(events: list[tuple[int, str]], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """events: [(seq, payload_json)] in seq order. Returns the folded state (normalized)."""
    state = json.loads(canonical(base)) if base else empty_state()
    for _seq, payload in events:
        for p in json.loads(payload).get("_proj", []):
            fold_apply(state, p)
    return normalize(state)


def normalize(state: dict[str, Any]) -> dict[str, Any]:
    state["edges"] = sorted(state["edges"])
    for n in state["nodes"].values():  # no nulls in the canonical state (it is served over MCP)
        if n.get("output_ref") is None:
            n.pop("output_ref", None)
    state["job"]["status"] = derive_job_status(state)
    return state


def derive_job_status(state: dict[str, Any]) -> str:
    if state["job"].get("cancelled"):
        return "CANCELLED"
    sts = [n["status"] for n in state["nodes"].values()]
    if not sts:
        return "PLANNING"
    parents: dict[str, list[str]] = {}
    for src, dst in state["edges"]:
        parents.setdefault(dst, []).append(src)
    # STALE nodes must meet the same dependency gate as promote_ready. A stale descendant
    # blocked behind a waiting approval is not active work; ready/running recovery still is.
    if any(n["status"] in ("READY", "RUNNING") or
           (n["status"] == "STALE" and all(state["nodes"][p]["status"] in DONE for p in parents.get(nid, [])))
           for nid, n in state["nodes"].items()):
        return "RUNNING"
    if any(s == "WAITING" for s in sts):
        return "WAITING_HUMAN" if any(h["status"] == "OPEN" for h in state["hitl"].values()) else "WAITING_EXTERNAL"
    if all(s in DONE for s in sts):
        return "SUCCEEDED"
    if any(s == "FAILED" for s in sts):
        return "FAILED"
    return "RUNNING"


def projection_snapshot(c: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    j = c.execute("SELECT plan_version, status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    state = empty_state()
    state["job"]["plan_version"] = j[0]
    state["job"]["cancelled"] = j[1] == "CANCELLED"
    for r in c.execute("SELECT node_id, node_type, status, output_ref FROM dag_nodes WHERE job_id=?", (job_id,)):
        state["nodes"][r[0]] = {"node_type": r[1], "status": r[2], "output_ref": r[3]}
    state["edges"] = [[r[0], r[1]] for r in c.execute("SELECT from_node,to_node FROM dag_edges WHERE job_id=?", (job_id,))]
    for r in c.execute("SELECT hitl_id, node_id, status FROM hitl_requests WHERE job_id=?", (job_id,)):
        state["hitl"][r[0]] = {"node_id": r[1], "status": r[2]}
    for r in c.execute("SELECT wait_id, node_id, status FROM waits WHERE job_id=?", (job_id,)):
        state["waits"][r[0]] = {"node_id": r[1], "status": r[2]}
    return normalize(state)


def state_hash(state: dict[str, Any]) -> str:
    return sha256_hex(canonical(state))


def refresh_job_status(c: sqlite3.Connection, job_id: str) -> str:
    """Recompute the derived job status into ``jobs.status`` (a cache of derive_job_status)."""
    st = projection_snapshot(c, job_id)["job"]["status"]
    c.execute("UPDATE jobs SET status=? WHERE job_id=?", (st, job_id))
    return st
