"""Synchronous transactional operations over one ``sqlite3.Connection``.

Every function here runs INSIDE a ``HarnessStore.tx`` on the store's owner thread, so each public
operation (an inbound event, a HITL decision, a node completion) is ONE atomic transaction:
event append + projection changes + invalidation + ticket supersede commit together or not at all.
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from amber_harness.events import (
    DONE, DuplicateEvent, canonical, emit, fold, projection_snapshot, refresh_job_status, sha256_hex, state_hash,
)
from amber_harness import receipts
from amber_harness.clock import parse_iso
from amber_harness.graph import Dag, load_dag, validate_plan
from amber_harness.ids import hitl_id_for, wait_id_for
from amber_harness.quote_versions import stale_reasons

CHECKPOINT_EVERY = 50
HITL_DECISIONS = {"approve": "APPROVED", "reject": "REJECTED", "edit": "EDITED"}


class EngineError(Exception):
    """Typed failure mapped 1:1 onto envelope error codes."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.retryable = code, message, retryable


def _node(c: sqlite3.Connection, job_id: str, node_id: str) -> sqlite3.Row:
    r = c.execute("SELECT * FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, node_id)).fetchone()
    if r is None:
        raise EngineError("NOT_FOUND", f"node {node_id} not in job {job_id}")
    return r


def node_generation(c: sqlite3.Connection, job_id: str, node_id: str) -> int:
    """How many times the node was invalidated: scopes ticket and wait ids to one 'run lineage'."""
    return c.execute("SELECT COUNT(*) FROM event_log WHERE job_id=? AND node_id=? AND event_type='NODE_INVALIDATED'"
                     " AND json_extract(payload,'$.node_status')='STALE'", (job_id, node_id)).fetchone()[0]


def job_row(c: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    r = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if r is None:
        raise EngineError("NOT_FOUND", f"job {job_id} not found")
    return r


# ------------------------------------------------------------------------------------ jobs / plans
INTAKE_PREFIX = "intake:"  # node_id of an intake ticket: the goal could not be planned yet, so no DAG node exists
INTAKE_OPTIONS = [
    {"option_id": "provide", "label": "Provide the value", "effect": "Compile the plan on this same job"},
    {"option_id": "reject", "label": "Cancel the job", "effect": "Cancel this job; nothing was sent or ordered"},
]


def open_intake_tickets(c: sqlite3.Connection, job_id: str, specs: list[dict[str, Any]], *, dry_run: bool = False) -> list[str]:
    """One MISSING_DATA ticket per spec (field), on a job that has no plan yet. Ids are per (job, field, generation)."""
    out = []
    for sp in specs:
        node = INTAKE_PREFIX + sp["field"]
        gen = c.execute("SELECT COUNT(*) FROM hitl_requests WHERE job_id=? AND node_id=?", (job_id, node)).fetchone()[0]
        t = new_ticket(job_id, node, gen, trigger_type="MISSING_DATA", severity=sp.get("severity", "HIGH"),
                       title=sp["title"], question=sp["question"], options=sp.get("options") or INTAKE_OPTIONS,
                       proposed_diff={"intake": {"field": sp["field"], "dry_run": dry_run, **sp.get("detail", {})}})
        emit(c, job_id, "HITL_OPENED", node_id=node,
             payload={"hitl_id": t["id"], "trigger_type": "MISSING_DATA", "severity": t["severity"], "title": t["title"]},
             proj=[{"t": "hitl", "status": "OPEN", **t}])
        out.append(t["id"])
    refresh_job_status(c, job_id)
    return out


def create_job(c: sqlite3.Connection, *, job_id: str, goal_text: str, goal_spec: dict[str, Any],
               client_request_id: str, tenant_id: str = "default", max_usd: float = 5.0,
               intake_tickets: list[dict[str, Any]] | None = None, dry_run: bool = False) -> tuple[str, bool]:
    r = c.execute("SELECT job_id FROM jobs WHERE tenant_id=? AND client_request_id=?",
                  (tenant_id, client_request_id)).fetchone()
    if r:
        return r[0], False
    c.execute("INSERT INTO jobs(job_id, tenant_id, client_request_id, goal_text, goal_spec, max_usd) VALUES (?,?,?,?,?,?)",
              (job_id, tenant_id, client_request_id, goal_text, canonical(goal_spec), max_usd))
    emit(c, job_id, "JOB_CREATED", payload={"goal_text": goal_text, "goal_spec": goal_spec},
         dedupe_key=f"create:{client_request_id}", actor="caller")
    if intake_tickets:  # same tx as the job: a job never exists unplanned without a ticket explaining why (R-02)
        open_intake_tickets(c, job_id, intake_tickets, dry_run=dry_run)
    return job_id, True


def submit_plan(c: sqlite3.Connection, job_id: str, plan: dict[str, Any], known_types: set[str],
                side_effecting_types: set[str], if_absent: bool = False) -> list[str]:
    job_row(c, job_id)
    if c.execute("SELECT 1 FROM dag_nodes WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
        if if_absent:  # checked inside the same tx: concurrent duplicate creates cannot double-plan
            return []
        raise EngineError("CONFLICT", f"job {job_id} already has a plan")
    nodes = plan["nodes"]
    edges = [tuple(e) for e in plan.get("edges", [])]
    validate_plan([n["id"] for n in nodes], edges)
    unknown = sorted({n["type"] for n in nodes} - known_types)
    if unknown:
        raise EngineError("INVALID_INPUT", f"unknown node types: {unknown}")
    proj: list[dict[str, Any]] = [{"t": "job", "plan_version": 1}]
    for n in nodes:
        proj.append({"t": "node", "id": n["id"], "node_type": n["type"], "status": "PENDING",
                     "params": n.get("params", {}), "side_effecting": n["type"] in side_effecting_types,
                     "max_attempts": int(n.get("max_attempts", 3))})
    for a, b in edges:
        proj.append({"t": "edge", "from": a, "to": b})
    emit(c, job_id, "PLAN_COMPILED", payload={"node_count": len(nodes), "edge_count": len(edges)}, proj=proj)
    ready = promote_ready(c, job_id)
    refresh_job_status(c, job_id)
    return ready


def promote_ready(c: sqlite3.Connection, job_id: str, dag: Dag | None = None) -> list[str]:
    """PENDING/STALE nodes whose parents are all DONE become READY. SATISFIED is never re-readied."""
    if job_row(c, job_id)["status"] == "CANCELLED":
        return []
    dag = dag or load_dag(c, job_id)
    stop_confirmed_loops(c, job_id, dag)
    out = []
    for nid in dag.topo(set(dag.nodes)):
        row = c.execute("SELECT status FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, nid)).fetchone()
        if row[0] not in ("PENDING", "STALE"):
            continue
        pst = [c.execute("SELECT status FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, p)).fetchone()[0]
               for p in dag.parents[nid]]
        if all(s in DONE for s in pst):
            emit(c, job_id, "NODE_READY", node_id=nid, payload={"from": row[0]},
                 proj=[{"t": "node", "id": nid, "status": "READY"}])
            out.append(nid)
    return out


def claim_ready(c: sqlite3.Connection, *, now: str, limit: int, owner: str, lease_until: str,
                job_id: str | None = None, exclude: set[tuple[str, str]] | None = None,
                exclude_jobs: set[str] | None = None) -> list[dict[str, Any]]:
    q = ("SELECT job_id, node_id, node_type, params, attempt, max_attempts FROM dag_nodes WHERE status='READY'"
         " AND (next_attempt_at IS NULL OR next_attempt_at<=?)"
         " AND job_id NOT IN (SELECT job_id FROM jobs WHERE status='CANCELLED')")
    args: list[Any] = [now]
    if job_id:
        q += " AND job_id=?"
        args.append(job_id)
    q += " ORDER BY job_id, updated_at, node_id"
    claimed: list[dict[str, Any]] = []
    for r in c.execute(q, args).fetchall():
        if len(claimed) >= limit:
            break
        if exclude and (r["job_id"], r["node_id"]) in exclude:  # old task still finishing: claim it later
            continue
        if exclude_jobs and r["job_id"] in exclude_jobs:  # a cancel of this job is in progress
            continue
        attempt = r["attempt"] + 1
        c.execute("UPDATE dag_nodes SET attempt=?, lease_owner=?, lease_expires_at=?, next_attempt_at=NULL"
                  " WHERE job_id=? AND node_id=?", (attempt, owner, lease_until, r["job_id"], r["node_id"]))
        emit(c, r["job_id"], "NODE_STARTED", node_id=r["node_id"], payload={"attempt": attempt},
             proj=[{"t": "node", "id": r["node_id"], "status": "RUNNING"}])
        refresh_job_status(c, r["job_id"])
        claimed.append({"job_id": r["job_id"], "node_id": r["node_id"], "node_type": r["node_type"],
                        "params": json.loads(r["params"]), "attempt": attempt, "max_attempts": r["max_attempts"]})
    return claimed


def reclaim_running(c: sqlite3.Connection) -> list[tuple[str, str]]:
    """Boot: the previous owner is dead (we hold the flock), so every RUNNING lease is void."""
    out = []
    for r in c.execute("SELECT job_id, node_id, lease_owner FROM dag_nodes WHERE status='RUNNING'").fetchall():
        c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?",
                  (r[0], r[1]))
        emit(c, r[0], "NODE_READY", node_id=r[1], payload={"reclaimed_from": r[2]},
             proj=[{"t": "node", "id": r[1], "status": "READY"}])
        refresh_job_status(c, r[0])
        out.append((r[0], r[1]))
    return out


# ------------------------------------------------------------------------------------ node_reads
def write_reads(c: sqlite3.Connection, job_id: str, node_id: str, reads: list[dict[str, str]]) -> str:
    c.execute("DELETE FROM node_reads WHERE job_id=? AND node_id=?", (job_id, node_id))
    for r in reads:
        c.execute("INSERT OR REPLACE INTO node_reads(job_id,node_id,read_kind,read_key,version_ref) VALUES (?,?,?,?,?)",
                  (job_id, node_id, r["kind"], r["key"], r["version"]))
    params = c.execute("SELECT params FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, node_id)).fetchone()[0]
    fp = sha256_hex(canonical({"reads": sorted((r["kind"], r["key"], r["version"]) for r in reads), "params": params}))
    c.execute("UPDATE dag_nodes SET input_fingerprint=? WHERE job_id=? AND node_id=?", (fp, job_id, node_id))
    return fp


def current_version(c: sqlite3.Connection, job_id: str, kind: str, key: str) -> str | None:
    if kind == "ARTIFACT":
        a = latest_artifact(c, job_id, key)
        return a["artifact_id"] if a else None
    if kind == "CONSTRAINT":
        gs = json.loads(job_row(c, job_id)["goal_spec"])
        return sha256_hex(canonical(gs.get(key)))
    r = c.execute("SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, key)).fetchone()
    return r[0] if r else None


def reads_current(c: sqlite3.Connection, job_id: str, node_id: str) -> bool:
    rows = c.execute("SELECT read_kind, read_key, version_ref FROM node_reads WHERE job_id=? AND node_id=?",
                     (job_id, node_id)).fetchall()
    return all(current_version(c, job_id, k, key) == v for k, key, v in rows)


# ------------------------------------------------------------------------------------ completion
def _claim_current(row: sqlite3.Row, attempt: int | None) -> bool:
    """The result belongs to the live claim: still RUNNING and the same attempt that was claimed."""
    return row["status"] == "RUNNING" and (attempt is None or row["attempt"] == attempt)


def stale_reads(c: sqlite3.Connection, job_id: str, reads: list[dict[str, str]]) -> list[dict[str, str]]:
    return [r for r in reads if current_version(c, job_id, r["kind"], r["key"]) != r["version"]]


def _requeue_stale_run(c: sqlite3.Connection, job_id: str, node_id: str, stale: list[dict[str, str]]) -> None:
    """Optimistic validation failed: an input this run read changed while it was running (in-flight reads
    are not in node_reads yet, so invalidation could not see them). Discard and re-run on fresh inputs."""
    supersede_node_tickets(c, job_id, node_id, None)
    c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?",
              (job_id, node_id))
    emit(c, job_id, "NODE_INVALIDATED", node_id=node_id,
         payload={"node_status": "STALE", "prev_status": "RUNNING", "reason": "stale_read_at_commit",
                  "stale_reads": stale}, proj=[{"t": "node", "id": node_id, "status": "STALE"}])


def complete_node(c: sqlite3.Connection, job_id: str, node_id: str, *, output_ref: str,
                  reads: list[dict[str, str]], attempt: int | None = None) -> dict[str, Any]:
    row = _node(c, job_id, node_id)
    if not _claim_current(row, attempt):  # invalidated/cancelled/re-claimed while running: discard
        promote_ready(c, job_id)
        refresh_job_status(c, job_id)
        return {"discarded": True, "status": row["status"]}
    stale = stale_reads(c, job_id, reads)
    if stale:
        _requeue_stale_run(c, job_id, node_id, stale)
        promote_ready(c, job_id)
        refresh_job_status(c, job_id)
        return {"discarded": True, "status": "STALE", "reason": "stale_read_at_commit"}
    prev = row["output_ref"]
    write_reads(c, job_id, node_id, reads)
    c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL, last_error=NULL WHERE job_id=? AND node_id=?",
              (job_id, node_id))
    unchanged = prev is not None and prev == output_ref
    emit(c, job_id, "NODE_SUCCEEDED", node_id=node_id,
         payload={"output_ref": output_ref, "prev_output_ref": prev, "output_unchanged": unchanged},
         proj=[{"t": "node", "id": node_id, "status": "SUCCEEDED", "output_ref": output_ref}])
    dag = load_dag(c, job_id)
    cut = early_cutoff(c, job_id, node_id, dag) if unchanged else []
    ready = promote_ready(c, job_id, dag)
    st = refresh_job_status(c, job_id)
    if st == "SUCCEEDED":
        emit(c, job_id, "JOB_SUCCEEDED", payload={})
    maybe_checkpoint(c, job_id)
    return {"discarded": False, "ready": ready, "early_cutoff": cut, "job_status": st}


def early_cutoff(c: sqlite3.Connection, job_id: str, node_id: str, dag: Dag) -> list[str]:
    """Re-run produced an identical output: STALE children whose every read is still current and
    which had SUCCEEDED before invalidation revert to SUCCEEDED without running (blueprint 4.1)."""
    out: list[str] = []
    stack = [node_id]
    while stack:
        n = stack.pop()
        for ch in sorted(dag.children[n]):
            row = _node(c, job_id, ch)
            if row["status"] != "STALE":
                continue
            prev = c.execute("SELECT json_extract(payload,'$.prev_status') FROM event_log WHERE job_id=? AND node_id=?"
                             " AND event_type='NODE_INVALIDATED' ORDER BY seq DESC LIMIT 1", (job_id, ch)).fetchone()
            if not prev or prev[0] != "SUCCEEDED" or row["output_ref"] is None:
                continue
            parents_done = all(_node(c, job_id, p)["status"] in DONE for p in dag.parents[ch])
            if parents_done and reads_current(c, job_id, ch):
                emit(c, job_id, "NODE_SUCCEEDED", node_id=ch, payload={"early_cutoff": True, "via": n},
                     proj=[{"t": "node", "id": ch, "status": "SUCCEEDED", "output_ref": row["output_ref"]}])
                out.append(ch)
                stack.append(ch)
    return out


def fail_node(c: sqlite3.Connection, job_id: str, node_id: str, *, error: str, retry_at: str | None,
              reads: list[dict[str, str]], attempt: int | None = None, rate_limited: bool = False) -> str:
    row = _node(c, job_id, node_id)
    if not _claim_current(row, attempt):
        return row["status"]
    write_reads(c, job_id, node_id, reads)
    c.execute("UPDATE dag_nodes SET last_error=?, lease_owner=NULL, lease_expires_at=NULL, next_attempt_at=?"
              " WHERE job_id=? AND node_id=?", (error[:2000], retry_at, job_id, node_id))
    if rate_limited and retry_at is not None:  # a provider usage limit is not the node's fault: refund the attempt
        c.execute("UPDATE dag_nodes SET attempt=MAX(0, attempt-1) WHERE job_id=? AND node_id=?", (job_id, node_id))
    if retry_at is not None:
        emit(c, job_id, "NODE_RETRY_SCHEDULED", node_id=node_id,
             payload={"error": error[:500], "retry_at": retry_at, **({"rate_limited": True} if rate_limited else {})},
             proj=[{"t": "node", "id": node_id, "status": "READY"}])
        status = "READY"
    else:
        emit(c, job_id, "NODE_FAILED", node_id=node_id, payload={"error": error[:500]},
             proj=[{"t": "node", "id": node_id, "status": "FAILED"}])
        status = "FAILED"
    st = refresh_job_status(c, job_id)
    if st == "FAILED":
        emit(c, job_id, "JOB_FAILED", payload={"node_id": node_id})
    return status


# ------------------------------------------------------------------------------------ waits
def loop_confirmation(c: sqlite3.Connection, job_id: str, params: dict[str, Any]) -> int | None:
    """Match the persisted event-wait specs, including reply correlation, even after a timeout. Job scoped."""
    for nid in params.get("_loop_until", []):
        for w in c.execute("SELECT * FROM waits WHERE job_id=? AND node_id=? AND wait_kind IN ('EVENT','QUORUM')",
                           (job_id, nid)):
            spec = json.loads(w["match_spec"])
            evs = _matching_events(c, job_id, spec)
            if evs and (w["wait_kind"] != "QUORUM" or _quorum_met(evs, w["quorum_n"] or 1, spec.get("distinct"))):
                return evs[-1][0]
    return None


def stop_confirmed_loops(c: sqlite3.Connection, job_id: str, dag: Dag | None = None) -> list[str]:
    """Durably skip undispatched loop work. Never relabel an in-flight external effect as skipped."""
    stopped = []
    dag = dag or load_dag(c, job_id)
    for nid in dag.topo(set(dag.nodes)):
        n = _node(c, job_id, nid)
        if n["status"] not in ("PENDING", "STALE", "READY", "WAITING", "RUNNING"):
            continue
        if not (seq := loop_confirmation(c, job_id, json.loads(n["params"]))):
            continue
        # Keep causal ordering while a preceding external effect finishes or reconciles. Skipping all future
        # iterations at once would let complete.check run before that effect has an observable outcome.
        if any(_node(c, job_id, p)["status"] not in DONE for p in dag.parents[nid]):
            continue
        # A prepared effect may already have left the process; preserve reconciliation and its actual outcome.
        if n["side_effecting"] and c.execute("SELECT 1 FROM idempotency_ledger WHERE job_id=? AND node_id=?",
                                             (job_id, n["node_id"])).fetchone():
            continue
        supersede_node_tickets(c, job_id, n["node_id"], seq)
        proj = [{"t": "node", "id": n["node_id"], "status": "SKIPPED"}]
        for w in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND node_id=? AND status='OPEN'",
                           (job_id, n["node_id"])):
            proj.append({"t": "wait", "id": w[0], "status": "CANCELLED"})
        emit(c, job_id, "NODE_INVALIDATED", node_id=n["node_id"],
             payload={"node_status": "SKIPPED", "prev_status": n["status"], "reason": "loop_event_received"},
             proj=proj, causation_seq=seq)
        stopped.append(n["node_id"])
    return stopped


def _flat(event_payload: dict[str, Any]) -> dict[str, Any]:
    return {"event_kind": event_payload.get("event_kind"), **(event_payload.get("payload") or {})}


def _matches(where: dict[str, Any], flat: dict[str, Any]) -> bool:
    return all(flat.get(k) == v for k, v in where.items())


def _matching_events(c: sqlite3.Connection, job_id: str, spec: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    out = []
    for seq, payload in c.execute("SELECT seq, payload FROM event_log WHERE job_id=? AND event_type=? ORDER BY seq",
                                  (job_id, spec["event_type"])):
        body = json.loads(payload)
        if spec["event_type"] == "HITL_RESOLVED":
            if body.get("hitl_id") == spec["hitl_id"] and body.get("status") != "SUPERSEDED":
                out.append((seq, body))
        elif _matches(spec.get("where", {}), _flat(body)):
            out.append((seq, body))
    return out


def _quorum_met(events: list[tuple[int, dict[str, Any]]], n: int, distinct: str | None) -> bool:
    if distinct:
        return len({_flat(b).get(distinct) for _, b in events}) >= n
    return len(events) >= n


def wait_result(c: sqlite3.Connection, job_id: str, wait_id: str) -> dict[str, Any] | None:
    w = c.execute("SELECT * FROM waits WHERE wait_id=?", (wait_id,)).fetchone()
    if w is None or w["status"] == "OPEN" or w["status"] == "CANCELLED":
        return None
    spec = json.loads(w["match_spec"])
    evs = _matching_events(c, job_id, spec)
    if w["status"] == "SATISFIED" and w["satisfied_by"] is not None and spec.get("kind") != "QUORUM":
        evs = [e for e in evs if e[0] <= w["satisfied_by"]] or evs
    return {"wait_id": wait_id, "status": w["status"], "events": [_flat(b) if spec["event_type"] != "HITL_RESOLVED"
                                                                 else b for _, b in evs]}


def suspend_on_wait(c: sqlite3.Connection, job_id: str, node_id: str, *, wait_id: str, kind: str,
                    spec: dict[str, Any], quorum_n: int | None, wake_at: str | None,
                    reads: list[dict[str, str]], hitl: dict[str, Any] | None = None,
                    attempt: int | None = None) -> str:
    """Persist the wait (and ticket) and park the node. Re-checks the log atomically, so an event that
    arrived while the node was running is never lost: then the node goes straight back to READY.
    A ticket is never opened on inputs that changed mid-run (same optimistic validation as completion)."""
    row = _node(c, job_id, node_id)
    if not _claim_current(row, attempt):
        promote_ready(c, job_id)
        return row["status"]
    stale = stale_reads(c, job_id, reads)
    if stale:
        _requeue_stale_run(c, job_id, node_id, stale)
        promote_ready(c, job_id)
        refresh_job_status(c, job_id)
        return "STALE"
    write_reads(c, job_id, node_id, reads)
    c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?",
              (job_id, node_id))
    proj: list[dict[str, Any]] = []
    if hitl is not None and not c.execute("SELECT 1 FROM hitl_requests WHERE hitl_id=?", (hitl["id"],)).fetchone():
        if (d := hitl.get("delegates")) is not None and not _expire_for_delegation(c, job_id, node_id, d):
            # The primary ticket was decided before its deadline closed: no delegate. Re-run to read that decision.
            emit(c, job_id, "NODE_WOKEN", node_id=node_id, payload={"wait_id": wait_id, "reason": "primary_decided"},
                 proj=[{"t": "node", "id": node_id, "status": "READY"}])
            refresh_job_status(c, job_id)
            return "READY"
        emit(c, job_id, "HITL_OPENED", node_id=node_id,
             payload={"hitl_id": hitl["id"], "trigger_type": hitl["trigger_type"], "severity": hitl["severity"],
                      "title": hitl["title"], **({"expires_at": hitl["expires_at"]} if hitl.get("expires_at") else {}),
                      **({"delegated_from": hitl["delegates"]["hitl_id"], "assigned_to": hitl["delegates"]["to"]}
                         if hitl.get("delegates") else {})},
             proj=[{"t": "hitl", "status": "OPEN", **hitl}])
    existing = c.execute("SELECT status FROM waits WHERE wait_id=?", (wait_id,)).fetchone()
    evs = _matching_events(c, job_id, spec)
    already = bool(evs) if kind in ("EVENT", "HITL") else (kind == "QUORUM" and _quorum_met(evs, quorum_n or 1, spec.get("distinct")))
    if existing is None:
        proj.append({"t": "wait", "id": wait_id, "node_id": node_id, "wait_kind": kind, "match_spec": spec,
                     "quorum_n": quorum_n, "wake_at": wake_at, "status": "OPEN"})
    if already:
        proj.append({"t": "wait", "id": wait_id, "status": "SATISFIED", "satisfied_by": evs[-1][0]})
        proj.append({"t": "node", "id": node_id, "status": "READY"})
        emit(c, job_id, "NODE_WOKEN", node_id=node_id, payload={"wait_id": wait_id, "reason": "already_satisfied"}, proj=proj)
        refresh_job_status(c, job_id)
        return "READY"
    proj.append({"t": "node", "id": node_id, "status": "WAITING"})
    emit(c, job_id, "NODE_WAITING", node_id=node_id,
         payload={"wait_id": wait_id, "wait_kind": kind, "wake_at": wake_at}, proj=proj)
    refresh_job_status(c, job_id)
    maybe_checkpoint(c, job_id, force=True)
    return "WAITING"


DELEGATION_ACTOR = "system:approval-delegation"


def _expire_for_delegation(c: sqlite3.Connection, job_id: str, node_id: str, d: dict[str, Any]) -> bool:
    """Absent approver (approval_policy): mark the primary ticket EXPIRED, naming the delegate and the delegated ticket.
    Runs in the transaction that opens the delegated ticket. False when the primary is no longer OPEN."""
    t = c.execute("SELECT status, expires_at FROM hitl_requests WHERE hitl_id=?", (d["hitl_id"],)).fetchone()
    if t is None or t["status"] != "OPEN":
        return False
    resolution = {"decision": None, "expired": True, "deadline": t["expires_at"], "delegated_to": d["to"],
                  "delegated_ticket": d["ticket"], "resolved_by": DELEGATION_ACTOR}
    emit(c, job_id, "HITL_RESOLVED", node_id=node_id,
         payload={"hitl_id": d["hitl_id"], "status": "EXPIRED", "resolution": resolution},
         proj=[{"t": "hitl", "id": d["hitl_id"], "status": "EXPIRED", "resolution": resolution,
                "resolved_by": DELEGATION_ACTOR}], actor=DELEGATION_ACTOR)
    return True


def wake_matching_waits(c: sqlite3.Connection, job_id: str, seq: int) -> list[str]:
    woken = []
    for w in c.execute("SELECT * FROM waits WHERE job_id=? AND status='OPEN'", (job_id,)).fetchall():
        if w["wait_kind"] == "TIMER":
            continue
        spec = json.loads(w["match_spec"])
        evs = _matching_events(c, job_id, spec)
        if not any(s == seq for s, _ in evs):  # only the event just appended can wake a wait
            continue
        if w["wait_kind"] == "QUORUM" and not _quorum_met(evs, w["quorum_n"] or 1, spec.get("distinct")):
            continue
        proj = [{"t": "wait", "id": w["wait_id"], "status": "SATISFIED", "satisfied_by": seq}]
        if _node(c, job_id, w["node_id"])["status"] == "WAITING":
            proj.append({"t": "node", "id": w["node_id"], "status": "READY"})
            woken.append(w["node_id"])
        emit(c, job_id, "NODE_WOKEN", node_id=w["node_id"], payload={"wait_id": w["wait_id"], "by_seq": seq},
             proj=proj, causation_seq=seq)
    return woken


def expire_timers(c: sqlite3.Connection, now: str) -> list[tuple[str, str]]:
    out = []
    for w in c.execute("SELECT * FROM waits WHERE status='OPEN' AND wake_at IS NOT NULL AND wake_at<=?", (now,)).fetchall():
        proj = [{"t": "wait", "id": w["wait_id"], "status": "TIMED_OUT"}]
        if _node(c, w["job_id"], w["node_id"])["status"] == "WAITING":
            proj.append({"t": "node", "id": w["node_id"], "status": "READY"})
        emit(c, w["job_id"], "NODE_WOKEN", node_id=w["node_id"], payload={"wait_id": w["wait_id"], "reason": "timeout", "at": now, "wake_at": w["wake_at"]},
             proj=proj)
        refresh_job_status(c, w["job_id"])
        out.append((w["job_id"], w["node_id"]))
    return out


def next_wake_at(c: sqlite3.Connection) -> str | None:
    a = c.execute("SELECT MIN(wake_at) FROM waits WHERE status='OPEN' AND wake_at IS NOT NULL").fetchone()[0]
    b = c.execute("SELECT MIN(next_attempt_at) FROM dag_nodes WHERE status='READY' AND next_attempt_at IS NOT NULL").fetchone()[0]
    return min([x for x in (a, b) if x], default=None)


# ------------------------------------------------------------------------------------ HITL
def new_ticket(job_id: str, node_id: str, generation: int, *, trigger_type: str, severity: str, title: str,
               question: str, options: list[dict[str, Any]], citation_ids: list[str] | None = None,
               proposed_diff: Any = None, key: str = "") -> dict[str, Any]:
    return {"id": hitl_id_for(job_id, node_id, generation, key), "node_id": node_id, "trigger_type": trigger_type,
            "severity": severity, "title": title, "question": question, "options": options,
            "citation_ids": citation_ids or [], "proposed_diff": proposed_diff, "nonce": secrets.token_hex(16)}


def ticket_wait_id(job_id: str, node_id: str, generation: int, hitl_id: str) -> str:
    return wait_id_for(job_id, node_id, generation, f"hitl:{hitl_id}")


def supersede_node_tickets(c: sqlite3.Connection, job_id: str, node_id: str, cause_seq: int | None) -> list[str]:
    out = []
    for t in c.execute("SELECT hitl_id FROM hitl_requests WHERE job_id=? AND node_id=? AND status='OPEN'",
                       (job_id, node_id)).fetchall():
        emit(c, job_id, "HITL_RESOLVED", node_id=node_id,
             payload={"hitl_id": t[0], "status": "SUPERSEDED", "cause_seq": cause_seq},
             proj=[{"t": "hitl", "id": t[0], "status": "SUPERSEDED", "nonce": secrets.token_hex(16),
                    "resolved_by": "system:invalidator"}], causation_seq=cause_seq)
        out.append(t[0])
    return out


def reopen_approval(c: sqlite3.Connection, job_id: str, approval_node_id: str, effect_node_id: str, *,
                    reason: str) -> dict[str, Any]:
    """An approval's receipt expired before its effect was dispatched. Send the approval node back through its handler
    (a new generation, so a NEW ticket re-rendering the CURRENT effects) and park the effect node behind it. Nothing
    fails and nothing is sent: the effect dispatches once, under a receipt minted from the fresh approval."""
    out: dict[str, Any] = {"approval_node": approval_node_id, "effect_node": effect_node_id, "reopened": False}
    ap = _node(c, job_id, approval_node_id)
    if ap["status"] in ("SUCCEEDED", "SATISFIED"):
        supersede_node_tickets(c, job_id, approval_node_id, None)
        emit(c, job_id, "NODE_INVALIDATED", node_id=approval_node_id,
             payload={"node_status": "STALE", "prev_status": ap["status"], "reason": "receipt_expired", "detail": reason[:300]},
             proj=[{"t": "node", "id": approval_node_id, "status": "STALE"}])
        out["reopened"] = True
    eff = _node(c, job_id, effect_node_id)
    if eff["status"] in ("RUNNING", "READY", "SUCCEEDED", "PENDING"):
        c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?",
                  (job_id, effect_node_id))
        emit(c, job_id, "NODE_INVALIDATED", node_id=effect_node_id,
             payload={"node_status": "STALE", "prev_status": eff["status"], "reason": "receipt_expired"},
             proj=[{"t": "node", "id": effect_node_id, "status": "STALE"}])
    promote_ready(c, job_id)
    refresh_job_status(c, job_id)
    return out


def actor_label(resolved_by: str) -> str:
    """Event actor for an approval: a caller that identifies itself as ``script:<name>`` stays a script (R-61);
    everything else is a person."""
    return resolved_by if resolved_by.startswith("script:") else f"human:{resolved_by}"


def _check_delegation(t: sqlite3.Row, resolved_by: str, now: str | None) -> None:
    """Absent-approver rules (approval_policy): a primary ticket whose decision deadline has passed, or that was
    already delegated (EXPIRED), refuses every decision; a delegated ticket accepts only its assignee."""
    if t["status"] == "EXPIRED":
        r = json.loads(t["resolution"]) if t["resolution"] else {}
        raise EngineError("CONFLICT", f"ticket {t['hitl_id']} EXPIRED: no decision by {r.get('deadline') or t['expires_at']}; "
                                      f"it was delegated to {r.get('delegated_to')} as {r.get('delegated_ticket')}, "
                                      "so this late decision is refused")
    if t["status"] == "OPEN" and t["expires_at"] and now and parse_iso(now) >= parse_iso(t["expires_at"]):
        raise EngineError("CONFLICT", f"ticket {t['hitl_id']}: the decision window closed at {t['expires_at']}; it is being "
                                      "delegated to the backup approver, so this late decision is refused")
    diff = json.loads(t["proposed_diff"]) if t["proposed_diff"] else None
    assigned = (diff.get("approval_delegation") or {}).get("assigned_to") if isinstance(diff, dict) else None
    if t["status"] == "OPEN" and assigned and resolved_by != assigned:
        raise EngineError("CONFLICT", f"ticket {t['hitl_id']} was delegated to {assigned}; a decision by {resolved_by} "
                                      "is refused")


def resolve_hitl(c: sqlite3.Connection, *, hitl_id: str, decision_nonce: str, decision: str, resolved_by: str,
                 option_id: str | None = None, comment: str | None = None,
                 constraint_patch: dict[str, Any] | None = None, now: str | None = None,
                 intake_planner: Any = None, known_types: set[str] | None = None,
                 side_effecting_types: set[str] | None = None) -> dict[str, Any]:
    t = c.execute("SELECT * FROM hitl_requests WHERE hitl_id=?", (hitl_id,)).fetchone()
    if t is None:
        raise EngineError("NOT_FOUND", f"ticket {hitl_id} not found")
    if t["status"] == "SUPERSEDED" or not secrets.compare_digest(t["decision_nonce"], decision_nonce):
        raise EngineError("STALE_NONCE", f"ticket {hitl_id} is {t['status']}; the decision nonce is no longer valid")
    _check_delegation(t, resolved_by, now)
    if t["status"] != "OPEN":
        raise EngineError("CONFLICT", f"ticket {hitl_id} already {t['status']}")
    if decision not in HITL_DECISIONS:
        raise EngineError("INVALID_INPUT", f"decision must be one of {sorted(HITL_DECISIONS)}")
    if decision == "edit" and not constraint_patch:
        raise EngineError("INVALID_INPUT", "decision=edit requires constraint_patch")
    job_id, node_id = t["job_id"], t["node_id"]
    intake = node_id.startswith(INTAKE_PREFIX)
    if intake and decision == "approve" and not constraint_patch:
        raise EngineError("INVALID_INPUT", "an intake ticket is answered with decision=edit and a constraint_patch "
                                           "carrying the missing value, or decision=reject to cancel the job")
    if decision == "approve" and constraint_patch:
        decision = "edit"  # R-59: an approval that patches the evidence is not an approval of the packet the PM saw
    status = HITL_DECISIONS[decision]
    resolution = {"decision": decision, "option_id": option_id, "comment": comment,
                  "constraint_patch": constraint_patch, "resolved_by": resolved_by}
    seq = emit(c, job_id, "HITL_RESOLVED", node_id=node_id,
               payload={"hitl_id": hitl_id, "status": status, "resolution": resolution},
               proj=[{"t": "hitl", "id": hitl_id, "status": status, "resolution": resolution, "resolved_by": resolved_by}],
               dedupe_key=f"hitl:{hitl_id}:{decision_nonce}", actor=actor_label(resolved_by))
    if status == "APPROVED":  # only APPROVED releases effects; EDITED re-opens a re-rendered ticket (R-59)
        receipts.mint(c, hitl_id=hitl_id, job_id=job_id, node_id=node_id,
                      proposed_diff=json.loads(t["proposed_diff"]) if t["proposed_diff"] else None,
                      approver=actor_label(resolved_by), now=now)
    resumed = wake_matching_waits(c, job_id, seq)
    invalidated: list[str] = []
    if intake:
        _resume_intake(c, t, status, constraint_patch, seq, intake_planner, known_types or set(),
                       side_effecting_types or set(), resolved_by)
        st = refresh_job_status(c, job_id)
        return {"hitl_id": hitl_id, "status": status, "job_status": st, "resumed_nodes": resumed,
                "invalidated_nodes": invalidated, "job_id": job_id}
    if constraint_patch:
        invalidated = apply_constraint_patch(c, job_id, constraint_patch, cause_seq=seq)["stale"]
    promote_ready(c, job_id)
    st = refresh_job_status(c, job_id)
    return {"hitl_id": hitl_id, "status": status, "job_status": st, "resumed_nodes": resumed,
            "invalidated_nodes": invalidated, "job_id": job_id}


def _resume_intake(c: sqlite3.Connection, t: sqlite3.Row, status: str, patch: dict[str, Any] | None, seq: int,
                   planner: Any, known_types: set[str], side_effecting_types: set[str], resolved_by: str) -> None:
    """An intake ticket was answered. Reject cancels the job; an edit merges the patch into the goal and, once no
    intake ticket is left open, compiles the plan on the SAME job in this same transaction. Whatever is still
    missing opens fresh tickets, so the job is never left PLANNING with 0 nodes and 0 open tickets."""
    job_id = t["job_id"]
    open_other = c.execute("SELECT hitl_id, node_id FROM hitl_requests WHERE job_id=? AND status='OPEN'"
                           " AND node_id LIKE 'intake:%'", (job_id,)).fetchall()
    if status == "REJECTED":
        proj: list[dict[str, Any]] = [{"t": "job", "cancelled": True}]
        proj += [{"t": "hitl", "id": r[0], "status": "CANCELLED"} for r in open_other]
        emit(c, job_id, "JOB_CANCELLED", payload={"reason": f"intake ticket {t['hitl_id']} rejected",
                                                  "requested_by": resolved_by}, proj=proj, causation_seq=seq)
        return
    gs = json.loads(job_row(c, job_id)["goal_spec"])
    patch = dict(patch or {})
    remaining = [f for f in gs.get("unresolved_fields", []) if f not in patch]
    apply_constraint_patch(c, job_id, {**patch, "unresolved_fields": remaining or None}, cause_seq=seq)
    gs = json.loads(job_row(c, job_id)["goal_spec"])
    dry_run = bool(((json.loads(t["proposed_diff"]) if t["proposed_diff"] else {}) or {}).get("intake", {}).get("dry_run"))
    plan, tickets = planner(gs, dry_run)  # also validates the merged goal: a malformed answer rolls the whole resolve back
    for r in open_other:  # sibling tickets whose field this patch supplied are answered too
        field_name = r["node_id"][len(INTAKE_PREFIX):]
        if field_name in patch and gs.get(field_name) not in (None, "", []):
            emit(c, job_id, "HITL_RESOLVED", node_id=r["node_id"],
                 payload={"hitl_id": r["hitl_id"], "status": "SUPERSEDED", "cause_seq": seq},
                 proj=[{"t": "hitl", "id": r["hitl_id"], "status": "SUPERSEDED", "nonce": secrets.token_hex(16),
                        "resolved_by": "system:intake"}], causation_seq=seq)
    if c.execute("SELECT 1 FROM hitl_requests WHERE job_id=? AND status='OPEN' AND node_id LIKE 'intake:%'",
                 (job_id,)).fetchone():
        return  # other fields are still being asked for
    if c.execute("SELECT 1 FROM dag_nodes WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
        return
    if plan is not None:
        submit_plan(c, job_id, plan, known_types, side_effecting_types, if_absent=True)
    else:
        open_intake_tickets(c, job_id, tickets, dry_run=dry_run)


def _merge_patch(target: Any, patch: Any) -> Any:
    if not isinstance(patch, dict):
        return patch
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = _merge_patch(out.get(k), v)
    return out


def apply_constraint_patch(c: sqlite3.Connection, job_id: str, patch: dict[str, Any], cause_seq: int | None,
                           *, actor: str = "system") -> dict[str, Any]:
    gs = json.loads(job_row(c, job_id)["goal_spec"])
    new = _merge_patch(gs, patch)
    c.execute("UPDATE jobs SET goal_spec=? WHERE job_id=?", (canonical(new), job_id))
    seq = emit(c, job_id, "CONSTRAINT_CHANGED", payload={"patch": patch, "goal_spec": new}, causation_seq=cause_seq, actor=actor)
    return invalidate(c, job_id, {("CONSTRAINT", k) for k in patch}, in_reply_to=None, cause_seq=seq)


# ------------------------------------------------------------------------------------ artifacts
def _latest_row(c: sqlite3.Connection, job_id: str | None, logical_name: str) -> sqlite3.Row | None:
    return c.execute(
        "SELECT * FROM artifacts a WHERE logical_name=? AND (job_id=? OR job_id IS NULL)"
        " AND NOT EXISTS (SELECT 1 FROM artifacts b WHERE b.supersedes=a.artifact_id)"
        " ORDER BY (job_id IS NULL), rowid DESC LIMIT 1", (logical_name, job_id)).fetchone()


def latest_artifact(c: sqlite3.Connection, job_id: str | None, logical_name: str) -> dict[str, Any] | None:
    """Latest visible revision. ``artifact_id`` is always the CONTENT id (``sha256:<hex>``, the blob key);
    the physical row id (``row_id``) differs only for a per-job copy of bytes another job already holds."""
    r = _latest_row(c, job_id, logical_name)
    if r is None:
        return None
    d = dict(r)
    d["row_id"] = d["artifact_id"]
    d["artifact_id"] = d["artifact_id"].split("@", 1)[0]
    return d


def ingest_artifact(c: sqlite3.Connection, *, job_id: str | None, artifact_id: str, logical_name: str, kind: str,
                    mime_type: str, byte_size: int, uri: str, revision: str = "A", source_ref: str | None = None,
                    meta: dict[str, Any] | None = None, cause_seq: int | None = None) -> dict[str, Any]:
    # S2 (#31): blobs are content-addressed but ROWS are per job. ``artifacts.artifact_id`` is the primary key, so a
    # second job holding byte-identical content gets its own row id ``<content id>@<job_id>``; replays within one job
    # still dedupe, and readers resolve the content id (blob key) via latest_artifact.
    row_id = artifact_id
    hit = c.execute("SELECT job_id FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
    if hit:
        if job_id is None or hit[0] is None or hit[0] == job_id:
            return {"artifact_id": artifact_id, "new": False, "superseded": None}
        row_id = f"{artifact_id}@{job_id}"
        if c.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (row_id,)).fetchone():
            return {"artifact_id": artifact_id, "new": False, "superseded": None}
    prev = _latest_row(c, job_id, logical_name)
    if prev and logical_name.startswith("quote:"):
        reasons = stale_reasons(revision, meta or {}, prev["revision"], json.loads(prev["meta"]))
        if reasons:
            # Keep the source blob and an audit record, without adding an arrival-ordered revision or
            # invalidating readers/approvals. The existing artifact's predecessor remains immutable.
            if job_id is not None:
                emit(c, job_id, "ARTIFACT_INGESTED",
                     payload={"artifact_id": artifact_id, "logical_name": logical_name, "revision": revision,
                              "status": "STALE", "reasons": reasons, "current_artifact_id": prev["artifact_id"],
                              "mime_type": mime_type, "source_ref": source_ref, "meta": meta or {}},
                     causation_seq=cause_seq)
            return {"artifact_id": artifact_id, "new": False, "superseded": None, "stale": True}
    c.execute("INSERT INTO artifacts(artifact_id,job_id,kind,logical_name,revision,supersedes,mime_type,byte_size,uri,"
              "source_ref,meta) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (row_id, job_id, kind, logical_name, revision, prev["artifact_id"] if prev else None, mime_type,
               byte_size, uri, source_ref, canonical(meta or {})))
    if job_id is not None and kind not in ("NODE_OUTPUT",):
        emit(c, job_id, "ARTIFACT_SUPERSEDED" if prev else "ARTIFACT_INGESTED",
             payload={"artifact_id": artifact_id, "logical_name": logical_name, "revision": revision,
                      "supersedes": prev["artifact_id"] if prev else None}, causation_seq=cause_seq)
    return {"artifact_id": artifact_id, "new": True, "superseded": prev["artifact_id"] if prev else None}


# ------------------------------------------------------------------------------------ invalidation
@dataclass
class Invalidation:
    seeds: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    satisfied: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    irreversible: list[str] = field(default_factory=list)
    superseded_tickets: list[str] = field(default_factory=list)
    request_node: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def invalidate(c: sqlite3.Connection, job_id: str, changed: set[tuple[str, str]], *, in_reply_to: str | None,
               cause_seq: int | None) -> dict[str, Any]:
    """Graph-derived selective invalidation (blueprint 4.1), entirely from DB state:

    seeds  = nodes whose recorded ``node_reads`` include a changed (kind, key)
    req    = the node whose COMMITTED ledger entry sent the message the change replies to (In-Reply-To)
    causal = {req} + descendants(req) + req's parents of node type ``hitl.*``  -> SATISFIED (kept as history)
    affected = (seeds + descendants) - causal: SUCCEEDED/WAITING/RUNNING/FAILED -> STALE (tickets superseded,
               waits cancelled); PENDING/READY stay (READY drops back to PENDING); committed side effects are
               never re-run (IRREVERSIBLE_ACTION ticket instead).
    """
    res = Invalidation()
    if not changed:
        return res.as_dict()
    dag = load_dag(c, job_id)
    seeds: set[str] = set()
    for kind, key in changed:
        seeds |= {r[0] for r in c.execute("SELECT node_id FROM node_reads WHERE job_id=? AND read_kind=? AND read_key=?",
                                          (job_id, kind, key))}
    res.seeds = sorted(seeds)
    causal: set[str] = set()
    kept: set[str] = set()
    if in_reply_to:
        r = c.execute("SELECT node_id FROM idempotency_ledger WHERE job_id=? AND external_ref=? AND status='COMMITTED'",
                      (job_id, in_reply_to)).fetchone()
        if r and r[0] in dag.nodes:
            req = r[0]
            res.request_node = req
            # R-08: causal history is keyed to the request AND the affected evidence. It applies only when a changed
            # artifact was read by the request node or one of its ancestors (the evidence the request was about); an
            # unrelated supersession that merely carries a matching In-Reply-To must not satisfy waits downstream.
            upstream, frontier = {req}, [req]
            while frontier:
                for p in dag.parents[frontier.pop()]:
                    if p not in upstream:
                        upstream.add(p)
                        frontier.append(p)
            if seeds & upstream:
                causal = {req} | dag.descendants({req}) | {p for p in dag.parents[req]
                                                             if dag.nodes[p]["node_type"].startswith("hitl.")}
                # S1 (#31): a quorum wait (and everything downstream of one, e.g. its collation) is satisfied
                # only by real matching events, never causally (reply-correlated waits, e.g. T-03, still are); it keeps its state (neither SATISFIED nor STALE).
                waits = {n for n in causal if dag.nodes[n]["node_type"] == "wait.event"
                         and json.loads(dag.nodes[n]["params"] or "{}").get("quorum") is not None}
                protected = waits | dag.descendants(waits)
                causal -= protected
                kept = protected
    affected = ((seeds | dag.descendants(seeds)) - causal) - kept
    status = {n: dag.nodes[n]["status"] for n in dag.nodes}
    for n in sorted(causal):
        if status[n] in ("SATISFIED", "SKIPPED", "FAILED", "CANCELLED"):
            continue
        proj: list[dict[str, Any]] = [{"t": "node", "id": n, "status": "SATISFIED"}]
        for w in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND node_id=? AND status='OPEN'", (job_id, n)):
            proj.append({"t": "wait", "id": w[0], "status": "SATISFIED", "satisfied_by": cause_seq})
        emit(c, job_id, "NODE_WOKEN", node_id=n,
             payload={"node_status": "SATISFIED", "reason": "causal_chain_satisfied", "cause_seq": cause_seq},
             proj=proj, causation_seq=cause_seq)
        res.satisfied.append(n)
    for n in dag.topo(affected):
        st = status[n]
        if st in ("PENDING", "READY"):
            if st == "READY":
                emit(c, job_id, "NODE_INVALIDATED", node_id=n,
                     payload={"node_status": "PENDING", "prev_status": st, "cause_seq": cause_seq},
                     proj=[{"t": "node", "id": n, "status": "PENDING"}], causation_seq=cause_seq)
            res.pending.append(n)
            continue
        if st in ("STALE", "CANCELLED", "SKIPPED", "SATISFIED"):
            continue
        if dag.nodes[n]["side_effecting"] and c.execute(
                "SELECT 1 FROM idempotency_ledger WHERE job_id=? AND node_id=? AND status='COMMITTED'", (job_id, n)).fetchone():
            comp = [json.loads(r[0]) for r in c.execute(
                "SELECT compensation FROM idempotency_ledger WHERE job_id=? AND node_id=? AND status='COMMITTED'"
                " AND compensation IS NOT NULL", (job_id, n))]
            t = new_ticket(job_id, n, node_generation(c, job_id, n), trigger_type="IRREVERSIBLE_ACTION",
                           severity="HIGH", title=f"Committed side effect {n} is now based on stale inputs",
                           question="Run the stored compensation, or keep the committed action?",
                           options=[{"option_id": "compensate", "label": "Run compensation", "effect": "compensate"},
                                    {"option_id": "keep", "label": "Keep as is", "effect": "none"}],
                           proposed_diff={"compensation": comp}, key=f"irreversible:{cause_seq}")
            emit(c, job_id, "HITL_OPENED", node_id=n, payload={"hitl_id": t["id"], "trigger_type": "IRREVERSIBLE_ACTION"},
                 proj=[{"t": "hitl", "status": "OPEN", **t}], causation_seq=cause_seq)
            res.irreversible.append(n)
            continue
        res.superseded_tickets += supersede_node_tickets(c, job_id, n, cause_seq)
        proj = [{"t": "node", "id": n, "status": "STALE"}]
        for w in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND node_id=? AND status='OPEN'", (job_id, n)):
            proj.append({"t": "wait", "id": w[0], "status": "CANCELLED"})
        emit(c, job_id, "NODE_INVALIDATED", node_id=n,
             payload={"node_status": "STALE", "prev_status": st, "cause": sorted(map(list, changed)),
                      "cause_seq": cause_seq}, proj=proj, causation_seq=cause_seq)
        res.stale.append(n)
    return res.as_dict()


def submit_external_event(c: sqlite3.Connection, *, job_id: str | None, event_kind: str, dedupe_key: str,
                          payload: dict[str, Any], artifacts: list[dict[str, Any]],
                          actor: str = "external") -> dict[str, Any]:
    """ONE transaction: dedupe + event append + artifact ingest/supersede + invalidation + waking waits."""
    if job_id is None:
        refs = payload.get("references") or []
        if isinstance(refs, str):
            refs = re.findall(r"<[^<>\s]+>", refs) or refs.split()
        r = None
        for cand in [payload.get("in_reply_to"), *refs, payload.get("thread_id")]:
            if cand:
                r = c.execute("SELECT job_id FROM idempotency_ledger WHERE external_ref=? AND status='COMMITTED'",
                              (cand,)).fetchone()
                if r:
                    break
        if r is None:
            raise EngineError("NOT_FOUND", "no job_id given and In-Reply-To/References/thread_id match no message we sent")
        job_id = r[0]
    job = job_row(c, job_id)
    if job["status"] == "CANCELLED":
        raise EngineError("CONFLICT", f"job {job_id} is cancelled")
    try:
        seq = emit(c, job_id, "EXTERNAL_EVENT_RECEIVED", payload={"event_kind": event_kind, "dedupe_key": dedupe_key,
                                                                   "payload": payload,
                                                                   "artifact_ids": [a["artifact_id"] for a in artifacts]},
                   dedupe_key=dedupe_key, actor=actor)
    except DuplicateEvent as d:
        return {"accepted": True, "duplicate": True, "job_id": job_id, "event_seq": d.seq,
                "woken_nodes": [], "invalidated_nodes": [], "superseded_artifacts": []}
    superseded: list[str] = []
    changed: set[tuple[str, str]] = set()
    for a in artifacts:
        r = ingest_artifact(c, job_id=job_id, cause_seq=seq, **a)
        if r["superseded"]:
            superseded.append(r["superseded"])
            changed.add(("ARTIFACT", a["logical_name"]))
    inv = invalidate(c, job_id, changed, in_reply_to=payload.get("in_reply_to"), cause_seq=seq) if changed else Invalidation().as_dict()
    woken = wake_matching_waits(c, job_id, seq)
    promote_ready(c, job_id)
    refresh_job_status(c, job_id)
    maybe_checkpoint(c, job_id)
    return {"accepted": True, "duplicate": False, "job_id": job_id, "event_seq": seq, "woken_nodes": woken,
            "invalidated_nodes": inv["stale"], "superseded_artifacts": superseded, "_invalidation": inv}


# ------------------------------------------------------------------------------------ checkpoints
def maybe_checkpoint(c: sqlite3.Connection, job_id: str, force: bool = False) -> int | None:
    last = c.execute("SELECT last_event_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
    prev = c.execute("SELECT MAX(upto_seq) FROM checkpoints WHERE job_id=?", (job_id,)).fetchone()[0] or 0
    if last == prev or (not force and last - prev < CHECKPOINT_EVERY):
        return None
    snap = projection_snapshot(c, job_id)
    c.execute("INSERT OR REPLACE INTO checkpoints(job_id, upto_seq, state_json, state_hash) VALUES (?,?,?,?)",
              (job_id, last, canonical(snap), state_hash(snap)))
    return last


def job_events(c: sqlite3.Connection, job_id: str, after: int = 0, upto: int | None = None) -> list[tuple[int, str]]:
    q, a = "SELECT seq, payload FROM event_log WHERE job_id=? AND seq>?", [job_id, after]
    if upto is not None:
        q += " AND seq<=?"
        a.append(upto)
    return list(c.execute(q + " ORDER BY seq", a))


def state_as_of(c: sqlite3.Connection, job_id: str, as_of_seq: int | None = None) -> dict[str, Any]:
    """Latest checkpoint <= as_of_seq + fold of the tail (resume and time travel share this path)."""
    q = "SELECT upto_seq, state_json FROM checkpoints WHERE job_id=?"
    a: list[Any] = [job_id]
    if as_of_seq is not None:
        q += " AND upto_seq<=?"
        a.append(as_of_seq)
    cp = c.execute(q + " ORDER BY upto_seq DESC LIMIT 1", a).fetchone()
    base, after = (json.loads(cp[1]), cp[0]) if cp else (None, 0)
    return fold(job_events(c, job_id, after, as_of_seq), base)


def verify_resume(c: sqlite3.Connection, job_id: str) -> str:
    """Checkpoint + replay must reproduce the live projections exactly; returns the state_hash."""
    folded = state_as_of(c, job_id)
    live = projection_snapshot(c, job_id)
    if state_hash(folded) != state_hash(live):
        raise EngineError("INTERNAL", f"resume check failed for {job_id}: fold(checkpoint+tail) != projections")
    return state_hash(live)
