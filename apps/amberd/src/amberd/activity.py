"""``GET /api/activity`` and ``GET /api/activity/stream``: what Kaya is doing right now, and everything it has done.

Read-only. Every field is derived from state the engine already persisted: the event log, the DAG projection, the
HITL tickets, the idempotency ledger and the telemetry spans. Nothing is simulated: a step is "running" only when the
projection says it is, and its elapsed time is computed from a recorded start time.

Shape (one entry per job)::

    {job_id, title, job_type, status, started_at, ended_at, current, killable, counts, cancellation, steps: [Step]}
    Step = {id, kind: node|tool_call|effect|approval|plan|system, label, status: running|done|waiting|failed|cancelled|pending,
            started_at, ended_at, duration_ms, detail, meta, children: [Step]}

Tool calls (``MCP_CALL_STARTED`` joined to its ``MCP_CALL`` span), model calls, outside actions (ledger rows) and
approvals (HITL tickets) nest under the node that produced them. A call with a start event but no span is still in
flight (a span is written when the call ends), so ``running`` is a recorded fact, not an animation.

Auth is the same as the other ``/api`` routes: identity auth hands this handler the set of job ids the principal may
see (``amber_activity_jobs`` in the ASGI state) and the handler filters in Python before anything is serialized. The
SSE stream is filtered the same way (a streaming body cannot go through the buffered list filter).
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from amberd.activity_story import build_story, fact_refs, read_facts
from amberd.rest import SSE_HEARTBEAT_SECONDS, SSE_POLL_SECONDS, Api, _int_param, _sse

NOT_KILLABLE = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
FINISHED = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "BUDGET_EXCEEDED"})
STEP_COUNTED = frozenset({"node", "tool_call", "effect", "approval"})  # plan/system rows are context, not work
NODE_STATUS = {"RUNNING": "running", "WAITING": "waiting", "SUCCEEDED": "done", "SATISFIED": "done", "SKIPPED": "done",
               "FAILED": "failed", "CANCELLED": "cancelled", "PENDING": "pending", "READY": "pending", "STALE": "pending"}
NODE_DETAIL = {"SATISFIED": "Reused an earlier result", "SKIPPED": "Skipped: not needed for this run",
               "READY": "Queued to run", "STALE": "Needs a recheck after new information", "PENDING": "Not started yet"}
SPAN_STATUS = {"OK": "done", "ERROR": "failed", "TIMEOUT": "failed", "CANCELLED": "cancelled", "INTERRUPTED": "failed"}
LEDGER_STATUS = {"PREPARED": "running", "COMMITTED": "done", "FAILED": "failed", "COMPENSATED": "done", "UNKNOWN_OUTCOME": "waiting"}
LEDGER_DETAIL = {"PREPARED": "Prepared, waiting to be carried out", "COMMITTED": "Carried out and recorded",
                 "FAILED": "The provider refused it", "COMPENSATED": "Carried out, then undone",
                 "UNKNOWN_OUTCOME": "Outcome not confirmed. Needs reconciling"}
HITL_STATUS = {"OPEN": "waiting", "APPROVED": "done", "EDITED": "done", "REJECTED": "done", "EXPIRED": "cancelled",
               "CANCELLED": "cancelled", "SUPERSEDED": "cancelled"}
HITL_DETAIL = {"OPEN": "Waiting for a decision", "APPROVED": "Approved", "EDITED": "Approved with changes",
               "REJECTED": "Declined", "EXPIRED": "Expired before anyone decided", "CANCELLED": "Cancelled",
               "SUPERSEDED": "Replaced by a newer request"}

# Plain-language labels. Keys mirror the step ids the planners emit (the text before the first ":").
STEP_LABELS = {
    "await_context": "Collect project inputs", "directory": "Find qualified vendors", "need_date": "Get required delivery date",
    "allowances": "Read pricing allowances", "spec": "Read specification", "project_context": "Check project requirements",
    "hitl_plan": "Review quote requests", "rfq_send": "Send quote request", "await_quote": "Wait for quote",
    "quote": "Review vendor quote", "schedule_risk": "Forecast delivery", "level_bids": "Compare adjusted bids",
    "recommend": "Recommend supplier", "hitl_award": "Review award", "po_draft": "Draft purchase order",
    "late": "Find late submittals", "parties": "Find responsible contacts", "window": "Check follow-up window",
    "hitl_followups": "Review follow-ups", "chase": "Send follow-ups", "report": "Summarize follow-ups",
    "remind_gate": "Decide whether to send a reminder", "remind": "Send reminder", "await_quote_2": "Wait for reminder reply",
    "await_quote_final": "Wait for final reply", "replies": "Read replies", "exposure": "Assess schedule exposure",
    "hitl_log": "Review log update", "log_update": "Update submittal log", "reply_report": "Summarize replies",
}
TYPE_LABELS = {
    "derive": "Work out a result", "artifact.read": "Read a document", "artifact.collect": "Collect documents",
    "hitl.approval": "Wait for your decision", "email.send": "Send an email", "wait.event": "Wait for an update",
    "wait.timer": "Wait for a timer", "mcp.call": "Ask a specialist", "check.evidence": "Check the evidence",
    "complete.check": "Check the work is complete", "decide.recommend": "Recommend an option", "email.rfq": "Send quote request",
    "email.remind": "Send a reminder", "mail.send": "Send an email", "effect.email": "Send an email",
}
SERVERS = {"doc-parser": "Document reader", "bid-leveler": "Bid comparison", "spec-compliance": "Spec checker",
           "schedule-risk": "Schedule forecast", "email": "Email", "erp": "ERP", "schedule": "Schedule",
           "vault": "Vault", "vendor-intel": "Vendor lookup"}
SYSTEM_EVENTS = {
    "JOB_CREATED": ("Job created", "done"), "EXTERNAL_EVENT_RECEIVED": ("Received an outside update", "done"),
    "ARTIFACT_INGESTED": ("Received a document", "done"), "ARTIFACT_SUPERSEDED": ("A document was replaced", "done"),
    "CONSTRAINT_CHANGED": ("Instructions changed", "done"), "BUDGET_WARNING": ("Budget warning", "waiting"),
    "BUDGET_EXCEEDED": ("Budget exceeded", "failed"), "JOB_SUCCEEDED": ("Job finished", "done"),
    "JOB_FAILED": ("Job failed", "failed"), "JOB_CANCELLED": ("Job cancelled", "cancelled"),
}
_FAR = 10**12  # sort key for steps that have no event yet (not started): after everything that has


def _humanize(value: str) -> str:
    words = re.sub(r"[_.\-]+", " ", value).strip().lower()
    return words[:1].upper() + words[1:]


def _clip(value: Any, n: int = 180) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _ms(start: str | None, end: str | None) -> int | None:
    a, b = _ts(start), _ts(end)
    return None if a is None or b is None else max(int((b - a).total_seconds() * 1000), 0)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _payload(raw: str) -> dict[str, Any]:
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    if isinstance(body, dict):
        body.pop("_proj", None)
        return body
    return {}


def _node_label(node_id: str, node_type: str | None, params: dict[str, Any]) -> str:
    key, *suffix = node_id.split(":")
    if node_type == "hitl.approval" and isinstance(params.get("title"), str) and params["title"].strip():
        base = f"Your decision: {_clip(params['title'], 90)}"
    else:
        base = STEP_LABELS.get(key) or TYPE_LABELS.get(node_type or "") or _humanize(key)
    return " · ".join([base, *suffix])


def _tool_label(server: str, tool: str) -> str:
    name = server.removeprefix("mcp-").removeprefix("mcp_").replace("_", "-")
    return f"{SERVERS.get(name, _humanize(name))}: {_humanize(tool).lower()}"


def _step(id_: str, kind: str, label: str, status: str, *, started_at: str | None = None, ended_at: str | None = None,
          duration_ms: int | None = None, detail: str | None = None, meta: dict[str, Any] | None = None,
          children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if duration_ms is None and ended_at:
        duration_ms = _ms(started_at, ended_at)
    return {"id": id_, "kind": kind, "label": label, "status": status, "started_at": started_at, "ended_at": ended_at,
            "duration_ms": duration_ms, "detail": detail, "meta": meta or {}, "children": children or []}


def _walk(steps: list[dict[str, Any]], parent: list[dict[str, Any]] | None = None):
    for s in steps:
        yield s, parent or []
        yield from _walk(s["children"], [*(parent or []), s])


def _rename(steps: list[dict[str, Any]], sub: Any) -> None:
    for s in steps:
        for key in ("label", "detail"):
            if isinstance(s[key], str):
                s[key] = sub(s[key])
        _rename(s["children"], sub)


def _topological_rank(nodes: list[str], edges: list[tuple[str, str]]) -> dict[str, int]:
    """Stable DAG order for steps that have not started (so 'upcoming' reads in the order they will run)."""
    indeg = {n: 0 for n in nodes}
    out: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        if a in indeg and b in indeg:
            indeg[b] += 1
            out[a].append(b)
    rank: dict[str, int] = {}
    ready = sorted(n for n, d in indeg.items() if d == 0)
    while ready:
        n = ready.pop(0)
        rank[n] = len(rank)
        for m in sorted(out[n]):
            indeg[m] -= 1
            if indeg[m] == 0:
                ready.append(m)
        ready.sort()
    for n in sorted(set(nodes) - set(rank)):  # a cycle cannot happen in a valid plan; stay total anyway
        rank[n] = len(rank)
    return rank


def job_activity(c: Any, job: Any) -> dict[str, Any]:
    """One job's activity tree, from persisted state only. ``c`` is a read connection from ``store.read``."""
    job_id, job_status = job["job_id"], job["status"]
    spec = json.loads(job["goal_spec"]) if job["goal_spec"] else {}
    events = [(r["seq"], r["event_type"], r["node_id"], r["created_at"], r["actor"], _payload(r["payload"]))
              for r in c.execute("SELECT seq, event_type, node_id, created_at, actor, payload FROM event_log"
                                 " WHERE job_id=? AND event_type<>'NODE_READY' ORDER BY seq", (job_id,))]
    node_rows = {r["node_id"]: r for r in c.execute("SELECT * FROM dag_nodes WHERE job_id=?", (job_id,))}
    edges = [(r[0], r[1]) for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (job_id,))]
    spans = [dict(r) for r in c.execute(
        "SELECT span_id, node_id, span_kind, name, model, input_tokens, output_tokens, cache_read_tokens, cost_usd,"
        " started_at, ended_at, duration_ms, status, attrs FROM telemetry_spans WHERE trace_id=? ORDER BY started_at", (job_id,))]
    tickets = [dict(r) for r in c.execute(
        "SELECT hitl_id, node_id, status, title, severity, created_at, resolved_at, resolved_by FROM hitl_requests"
        " WHERE job_id=? ORDER BY created_at, hitl_id", (job_id,))]
    ledger = [dict(r) for r in c.execute(
        "SELECT idem_key, node_id, connector, action, mode, status, external_ref, prepared_at, committed_at"
        " FROM idempotency_ledger WHERE job_id=? ORDER BY prepared_at, idem_key", (job_id,))]
    cancelled_job = job_status == "CANCELLED"
    cancel_ev = next((e for e in reversed(events) if e[1] == "JOB_CANCELLED"), None)

    # ---- per-node event facts
    started: dict[str, list[tuple[int, str]]] = {}
    ended: dict[str, str] = {}
    retry: dict[str, dict[str, Any]] = {}
    prepared_at: dict[str, str] = {}
    calls: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
    hitl_opened: dict[str, str] = {}
    for seq, kind, node, at, _actor, body in events:
        if kind == "NODE_STARTED" and node:
            started.setdefault(node, []).append((seq, at))
        elif kind in ("NODE_SUCCEEDED", "NODE_FAILED") and node:
            ended[node] = at
        elif kind == "NODE_RETRY_SCHEDULED" and node:
            retry[node] = body
        elif kind == "SIDE_EFFECT_PREPARED" and body.get("key"):
            prepared_at[body["key"]] = at
        elif kind == "MCP_CALL_STARTED" and node:
            calls.setdefault(node, []).append((seq, at, body))
        elif kind == "HITL_OPENED" and body.get("hitl_id"):
            hitl_opened[body["hitl_id"]] = at
    span_by_id = {s["span_id"]: s for s in spans}

    def child_calls(node_id: str, node_state: str) -> list[dict[str, Any]]:
        out: list[tuple[str, dict[str, Any]]] = []
        for _seq, at, body in calls.get(node_id, []):
            sid = body.get("span_id") or f"seq{_seq}"
            span = span_by_id.get(sid)
            server, tool = str(body.get("server") or "specialist"), str(body.get("tool") or "call")
            meta = {"server": server, "tool": tool, "attempt": body.get("attempt")}
            if span is not None:
                status = SPAN_STATUS.get(span["status"], "done")
                attrs = _payload(span["attrs"]) if span["attrs"] else {}
                detail = (_clip(attrs.get("error"), 140) or ("Interrupted before it finished" if span["status"] == "INTERRUPTED" else
                          None if status == "done" else _humanize(span["status"])))
                out.append((at, _step(f"call:{sid}", "tool_call", _tool_label(server, tool), status, started_at=at,
                                      ended_at=span["ended_at"], duration_ms=span["duration_ms"], detail=detail,
                                      meta={**meta, "span_id": sid, "cost_usd": span["cost_usd"]})))
            else:  # the span is written when a call ends: no span yet means it is genuinely in flight
                status = ("running" if node_state == "RUNNING" else "cancelled" if node_state == "CANCELLED" or cancelled_job
                          else "waiting" if node_state == "WAITING" else "cancelled")
                detail = {"running": "In progress", "waiting": "Paused until the specialist is reachable",
                          "cancelled": "Stopped before it reported back"}[status]
                out.append((at, _step(f"call:{sid}", "tool_call", _tool_label(server, tool), status, started_at=at,
                                      detail=detail, meta={**meta, "span_id": sid})))
        for s in spans:
            if s["node_id"] == node_id and s["span_kind"] == "LLM":
                tokens = (s["input_tokens"] or 0) + (s["output_tokens"] or 0) + (s["cache_read_tokens"] or 0)
                status = SPAN_STATUS.get(s["status"], "done")
                out.append((s["started_at"], _step(f"call:{s['span_id']}", "tool_call", "Asked an AI model to reason it through",
                                                   status, started_at=s["started_at"], ended_at=s["ended_at"],
                                                   duration_ms=s["duration_ms"], detail=f"{s['model'] or 'model'} · {tokens:,} tokens",
                                                   meta={"span_id": s["span_id"], "model": s["model"], "cost_usd": s["cost_usd"], "tokens": tokens})))
        return [s for _, s in sorted(out, key=lambda t: t[0])]

    def child_effects(node_id: str) -> list[dict[str, Any]]:
        out = []
        for row in ledger:
            if row["node_id"] != node_id:
                continue
            at = prepared_at.get(row["idem_key"]) or row["prepared_at"]
            action = _humanize(row["action"])
            out.append(_step(f"effect:{row['idem_key']}", "effect", f"{action} ({row['connector']})", LEDGER_STATUS[row["status"]],
                             started_at=at, ended_at=row["committed_at"] if row["status"] in ("COMMITTED", "COMPENSATED") else None,
                             detail=LEDGER_DETAIL[row["status"]],
                             meta={"connector": row["connector"], "action": row["action"], "mode": row["mode"],
                                   "external_ref": row["external_ref"]}))
        return out

    def ticket_step(t: dict[str, Any]) -> dict[str, Any]:
        decided = bool(t["resolved_by"]) and t["status"] in ("APPROVED", "EDITED", "REJECTED")
        auto = decided and t["resolved_by"] == "script:unrestricted-mode"
        who = " automatically (Unrestricted mode)" if auto else f" by {t['resolved_by'].split(':', 1)[-1]}" if decided else ""
        title = f"{'Decided automatically' if auto else 'Your decision'}: {_clip(t['title'], 90)}"
        return _step(f"hitl:{t['hitl_id']}", "approval", title, HITL_STATUS[t["status"]],
                     started_at=hitl_opened.get(t["hitl_id"]) or t["created_at"],
                     ended_at=t["resolved_at"], detail=HITL_DETAIL[t["status"]] + who,
                     meta={"hitl_id": t["hitl_id"], "severity": t["severity"]})

    # ---- top-level steps, each with a sort key (first event seq) so the tree reads in the order work happened
    rows: list[tuple[int, int, dict[str, Any]]] = []
    rank = _topological_rank(list(node_rows), edges)
    for node_id, n in node_rows.items():
        params = _payload(n["params"]) if n["params"] else {}
        state = n["status"]
        runs = started.get(node_id, [])
        first_seq, first_at = runs[0] if runs else (_FAR + rank.get(node_id, 0), None)
        detail = NODE_DETAIL.get(state)
        if state == "FAILED":
            detail = _clip(n["last_error"]) or "The step failed"
        elif state in ("READY", "PENDING") and node_id in retry:
            detail = f"Will retry (attempt {(n['attempt'] or 0) + 1} of {n['max_attempts']})"
        elif state == "WAITING":
            detail = "Waiting for a reply, a decision, or a timer"
        elif state == "RUNNING":
            detail = "In progress" + (f" (attempt {n['attempt']})" if (n["attempt"] or 0) > 1 else "")
        elif state == "CANCELLED":
            detail = "Stopped before it finished" if runs else "Never started: the job was stopped"
        elif state == "SUCCEEDED":
            detail = None  # the icon says done; a row only carries text when there is something to add
        end_at = ended.get(node_id) if state in ("SUCCEEDED", "SATISFIED", "FAILED") else (cancel_ev[3] if state == "CANCELLED" and cancel_ev and runs else None)
        children = [*child_calls(node_id, state), *child_effects(node_id),
                    *[ticket_step(t) for t in tickets if t["node_id"] == node_id]]
        children.sort(key=lambda s: (s["started_at"] or "9", s["id"]))
        rows.append((first_seq, 0, _step(f"node:{node_id}", "node", _node_label(node_id, n["node_type"], params),
                                         NODE_STATUS.get(state, "pending"), started_at=first_at, ended_at=end_at, detail=detail,
                                         meta={"node_id": node_id, "node_type": n["node_type"], "attempt": n["attempt"],
                                               "side_effecting": bool(n["side_effecting"])}, children=children)))
    # work that points at a node the plan no longer has (an intake ticket, a replaced node)
    for t in tickets:
        if t["node_id"] not in node_rows:
            rows.append((_FAR // 2, 1, ticket_step(t)))
    for row in ledger:
        if row["node_id"] not in node_rows:
            rows.append((_FAR // 2, 2, _step(
                f"effect:{row['idem_key']}", "effect", f"{_humanize(row['action'])} ({row['connector']})", LEDGER_STATUS[row["status"]],
                started_at=row["prepared_at"], ended_at=row["committed_at"], detail=LEDGER_DETAIL[row["status"]])))
    for seq, kind, _node, at, actor, body in events:
        if kind in ("PLAN_COMPILED", "PLAN_REVISED"):
            label = "Prepared the plan" if kind == "PLAN_COMPILED" else f"Revised the plan{' (version %s)' % body['plan_version'] if body.get('plan_version') else ''}"
            rows.append((seq, 0, _step(f"plan:{seq}", "plan", label, "done", started_at=at, ended_at=at, duration_ms=0,
                                       detail=_clip(body.get("reason") or body.get("summary")), meta={"seq": seq})))
        elif kind in SYSTEM_EVENTS:
            label, status = SYSTEM_EVENTS[kind]
            detail = _clip(body.get("reason") or body.get("logical_name") or body.get("event_kind") or body.get("message"))
            if kind == "JOB_CREATED":
                detail = _clip(body.get("goal_text"))
            if kind == "JOB_CANCELLED":
                by_user = body.get("killed_by") == "user" or actor.startswith("human:")
                label = "Stopped by you" if by_user else "Job cancelled"
            rows.append((seq, 0, _step(f"sys:{seq}", "system", label, status, started_at=at, ended_at=at, duration_ms=0,
                                       detail=detail, meta={"seq": seq, "event_type": kind})))
    rows.sort(key=lambda t: (t[0], t[1], t[2]["id"]))
    steps = [s for _, _, s in rows]

    # ---- roll-ups
    # Counts are per top-level piece of work (a step and what it did inside are one unit); ``calls`` is the nested detail.
    counts: dict[str, int] = {k: 0 for k in ("done", "running", "waiting", "failed", "cancelled", "pending")}
    for s in steps:
        if s["kind"] in STEP_COUNTED:
            counts[s["status"]] += 1
    counts["calls"] = sum(1 for s, parents in _walk(steps) if parents and s["kind"] in ("tool_call", "effect"))
    current = None
    if job_status not in FINISHED:
        live = [(s, p) for s, p in _walk(steps) if s["kind"] in STEP_COUNTED and s["status"] == "running"]
        pick = max(live, key=lambda sp: (len(sp[1]), sp[0]["started_at"] or ""), default=None)
        if pick is None:
            wait = [(s, p) for s, p in _walk(steps) if s["kind"] in STEP_COUNTED and s["status"] == "waiting"]
            pick = max(wait, key=lambda sp: (sp[0]["kind"] == "approval", sp[0]["started_at"] or ""), default=None)
        if pick is not None:
            s, parents = pick
            current = {"step_id": s["id"], "kind": s["kind"], "label": s["label"], "status": s["status"], "started_at": s["started_at"],
                       "detail": s["detail"], "path": [p["label"] for p in parents], "running": counts["running"],
                       "waiting": counts["waiting"]}
    cancellation = None
    if cancel_ev is not None:
        _seq, _k, _n, at, actor, body = cancel_ev
        by = body.get("killed_by") or ("user" if actor.startswith("human:") else None)
        interrupted = [{"node_id": s["meta"]["node_id"], "label": s["label"]} for s in steps
                       if s["kind"] == "node" and s["status"] == "cancelled" and s["started_at"]]
        cancellation = {"killed_by": by, "reason": body.get("reason") if isinstance(body.get("reason"), str) else None,
                        "at": at, "interrupted": interrupted}
    directory = node_rows.get("directory")
    terminal_at = next((e[3] for e in reversed(events) if e[1] in ("JOB_SUCCEEDED", "JOB_FAILED", "JOB_CANCELLED")), None)
    return {"job_id": job_id, "title": job["goal_text"], "job_type": spec.get("job_type"), "status": job_status,
            "started_at": job["created_at"], "ended_at": terminal_at if job_status in FINISHED else None,
            "updated_at": job["updated_at"], "last_event_seq": job["last_event_seq"], "spent_usd": job["spent_usd"],
            "open_hitl": sum(1 for t in tickets if t["status"] == "OPEN"), "current": current,
            "killable": job_status not in NOT_KILLABLE, "counts": counts, "cancellation": cancellation, "steps": steps,
            "_directory_ref": directory["output_ref"] if directory is not None and directory["status"] == "SUCCEEDED" else None,
            "_fact_refs": fact_refs(node_rows)}


class ActivityApi:
    """Routes for the Activity page. Wraps the shared :class:`~amberd.rest.Api` (same store, same project scoping)."""

    HISTORY_DEFAULT = 25

    def __init__(self, api: Api) -> None:
        self.api = api
        self._memo: dict[tuple[str, int, int, str], dict[str, Any]] = {}

    @staticmethod
    def _allowed(request: Request) -> set[str] | None:
        allowed = (request.scope.get("state") or {}).get("amber_activity_jobs")
        return allowed if isinstance(allowed, set) else None

    def _job_ids_sql(self, request: Request) -> tuple[str, tuple[Any, ...]]:
        return self.api._scope_sql(self.api._project_param(request), "job_id")

    def _read_jobs(self, c: Any, frag: str, params: tuple[Any, ...], allowed: set[str] | None, history: int,
                   only: set[str] | None = None) -> list[dict[str, Any]]:
        rows = [r for r in c.execute(f"SELECT * FROM jobs WHERE 1=1{frag} ORDER BY created_at DESC, job_id", params)
                if (allowed is None or r["job_id"] in allowed) and (only is None or r["job_id"] in only)]
        span_counts = dict(c.execute("SELECT trace_id, COUNT(*) FROM telemetry_spans GROUP BY trace_id").fetchall())
        live = [r for r in rows if r["status"] not in FINISHED]
        done = [r for r in rows if r["status"] in FINISHED][:history]
        out = []
        for r in [*live, *done]:
            key = (r["job_id"], r["last_event_seq"], span_counts.get(r["job_id"], 0), r["status"])
            if key not in self._memo:  # fully determined by persisted state, so safe to reuse until an event or span lands
                if len(self._memo) > 256:
                    self._memo.pop(next(iter(self._memo)))
                self._memo[key] = job_activity(c, r)
            out.append(self._memo[key])
        return out

    async def _name_vendors(self, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace vendor codes (``V-A``) in labels with the legal names the job's own ``directory`` step recorded, then
        drop internal keys. Names come from the persisted blob, so a job without a directory keeps its codes."""
        out = []
        for job in jobs:
            if "_named" not in job:
                names: dict[str, str] = {}
                body = await self.api.blob_json(job.get("_directory_ref"))
                for v in ((body or {}).get("result") or {}).get("vendors") or []:
                    if isinstance(v, dict) and isinstance(v.get("vendor_id"), str) and isinstance(v.get("legal_name"), str):
                        names[v["vendor_id"]] = v["legal_name"]
                if names:
                    pattern = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")(?![\w-])")
                    sub = lambda text: pattern.sub(lambda m: names[m.group(0)], text)  # noqa: E731
                    _rename(job["steps"], sub)
                    if job["current"]:
                        job["current"] = {**job["current"], "label": sub(job["current"]["label"]),
                                          "detail": sub(job["current"]["detail"]) if job["current"]["detail"] else None,
                                          "path": [sub(x) for x in job["current"]["path"]]}
                    if job["cancellation"]:
                        job["cancellation"] = {**job["cancellation"], "interrupted": [
                            {**i, "label": sub(i["label"])} for i in job["cancellation"]["interrupted"]]}
                facts = await read_facts(job.get("_fact_refs") or {}, self.api.blob_json)
                job["story"] = build_story(job, {**facts, "vendors": names or facts["vendors"]})  # the plain-English view of the same steps
                job["_named"] = True
            out.append({k: v for k, v in job.items() if not k.startswith("_")})
        return out

    async def activity(self, request: Request) -> Response:
        frag, params = self._job_ids_sql(request)
        allowed = self._allowed(request)
        history = _int_param(request, "history", self.HISTORY_DEFAULT)
        jobs = await self.api._read(lambda c: self._read_jobs(c, frag, params, allowed, history))
        return JSONResponse({"now": _now(), "jobs": await self._name_vendors(jobs)})

    async def stream(self, request: Request) -> Response:
        frag, params = self._job_ids_sql(request)
        allowed = self._allowed(request)
        history = _int_param(request, "history", self.HISTORY_DEFAULT)

        def _fingerprints(c: Any) -> dict[str, tuple[Any, ...]]:
            spans = dict(c.execute("SELECT trace_id, COUNT(*) FROM telemetry_spans GROUP BY trace_id").fetchall())
            return {r["job_id"]: (r["status"], r["last_event_seq"], spans.get(r["job_id"], 0))
                    for r in c.execute(f"SELECT job_id, status, last_event_seq FROM jobs WHERE 1=1{frag}", params)
                    if allowed is None or r["job_id"] in allowed}

        async def gen() -> AsyncIterator[bytes]:
            first = await self.api._read(lambda c: (self._read_jobs(c, frag, params, allowed, history), _fingerprints(c)))
            jobs, known = first
            yield _sse("hello", {"now": _now(), "jobs": await self._name_vendors(jobs)})
            idle = 0.0
            while not await request.is_disconnected():
                prints = await self.api._read(_fingerprints)
                changed = {j for j, fp in prints.items() if known.get(j) != fp}
                if changed:
                    fresh = await self.api._read(lambda c: self._read_jobs(c, frag, params, allowed, 10**6, only=changed))
                    for job in await self._name_vendors(fresh):
                        yield _sse("job", {"now": _now(), "job": job})
                    known = {**known, **{j: prints[j] for j in changed}}
                    idle = 0.0
                else:
                    idle += SSE_POLL_SECONDS
                    if idle >= SSE_HEARTBEAT_SECONDS:
                        idle = 0.0
                        yield b": keep-alive\n\n"
                await asyncio.sleep(SSE_POLL_SECONDS)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
