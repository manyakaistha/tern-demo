"""Engine: async orchestration over the single-owner store (blueprint 4.2).

One asyncio scheduler loop: expire timers -> claim READY nodes (fan-out capped) -> run handlers ->
write outputs/reads/events in one tx -> wake. No polling: ``run_forever`` sleeps until the next
``wake_at``/``next_attempt_at`` or until a public API call sets the wake event.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import random
import sqlite3
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from amber_harness import core, ledger
from amber_harness.budget_guard import BudgetGuard
from amber_harness.clock import Clock, SystemClock, iso, parse_iso
from amber_harness.completion import completion
from amber_harness.context import ConnectorRateLimited, NodeContext, NodeHandler, NodeRejected, Suspend
from amber_harness.core import EngineError
from amber_harness.events import DONE, canonical, sha256_hex
from amber_harness.ids import new_job_id, ulid
from amber_harness.planner.compensation import compensation_summary
from amber_harness.planner.handlers import PLANNER_HANDLERS
from amber_harness.quote_versions import quote_metadata
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing, SpanRecorder, interrupt_orphan_calls, job_economics

log = logging.getLogger("amber.engine")
INBOUND_NODE_COUNT_KEYS = ("PENDING", "READY", "RUNNING", "WAITING", "SUCCEEDED", "FAILED", "STALE", "SKIPPED",
                           "CANCELLED")


def default_config_dir() -> Path | None:
    env = os.environ.get("AMBER_CONFIG_DIR")
    if env:
        return Path(env)
    for p in [Path.cwd(), *Path.cwd().parents, *Path(__file__).resolve().parents]:
        if (p / "config" / "pricing.yaml").exists():
            return p / "config"
    return None


def _deferred_plan(c: Any, hitl_id: str) -> dict[str, Any] | None:
    """The stored MISSING_INFO plan carried by an intake ticket (E7), or None."""
    r = c.execute("SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", (hitl_id,)).fetchone()
    if r is None or not r[0]:
        return None
    detail = (json.loads(r[0]) or {}).get("intake", {}).get("deferred_plan")
    return detail if isinstance(detail, dict) and detail.get("kind") == "MISSING_INFO" else None


def cancel_record(c: Any, job_id: str) -> dict[str, Any] | None:
    """The job's committed ``JOB_CANCELLED`` record (receipt-backed facts for every "this job was stopped" report)."""
    r = c.execute("SELECT seq, payload, created_at, actor FROM event_log WHERE job_id=? AND event_type='JOB_CANCELLED'"
                  " ORDER BY seq DESC LIMIT 1", (job_id,)).fetchone()
    if r is None:
        return None
    p = json.loads(r[1])
    return {"seq": r[0], "cancelled_at": r[2], "actor": r[3], "killed_by": p.get("killed_by"), "reason": p.get("reason"),
            "requested_by": p.get("requested_by"), "interrupted": list(p.get("interrupted") or []),
            "interrupted_mcp_calls": list(p.get("interrupted_mcp_calls") or []),
            "draft_disposition": dict(p.get("draft_disposition") or {}),
            "compensation_status": p.get("compensation_status"), "standing_effects": list(p.get("standing_effects") or [])}


def kill_notice(rec: dict[str, Any] | None) -> str | None:
    """One plain sentence for a user kill (None for any other cancel)."""
    if not rec or rec.get("killed_by") != "user":
        return None
    reason = (rec.get("reason") or "").strip()
    return ("Killed by the user" + (f": {reason}" if reason else "") + f" (at {rec['cancelled_at']}). "
            "Work in progress was stopped; nothing further will run or be sent for this job.")


class Engine:
    journal: Any = None  # optional amber_harness.story.StoryJournal (sidecar; best-effort, never read back)

    def __init__(self, store: HarnessStore, *, handlers: dict[str, NodeHandler], connectors: dict[str, Any] | None = None,
                 clock: Clock | None = None, pricing: Pricing | None = None, fanout: int = 4, lease_seconds: int = 300,
                 retry_base_seconds: float = 2.0, retry_max_seconds: float = 60.0) -> None:
        self.store = store
        self.handlers = {**PLANNER_HANDLERS, **handlers}  # planner-owned wait.timer; a caller's own handler of that type wins
        self.connectors = dict(connectors or {})
        self.clock = clock or SystemClock()
        if pricing is None and (cfg := default_config_dir()) is not None:
            pricing = Pricing.load(cfg / "pricing.yaml")
        self.pricing = pricing
        self.spans = SpanRecorder(store, pricing)
        self.fanout = fanout
        self.lease_seconds = lease_seconds
        self.retry_base, self.retry_max = retry_base_seconds, retry_max_seconds
        self.owner = f"amberd:{os.getpid()}:{ulid()[-6:]}"
        self._wake = asyncio.Event()
        self._running: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._inflight: dict[str, int] = {}  # job_id -> effects between the final receipt look and COMMITTED/FAILED
        self._dispatch_tasks: dict[asyncio.Task[Any], int] = {}  # node tasks currently inside ``dispatching``
        self._cancelling: set[str] = set()
        self.cancel_listeners: list[Any] = []  # async fn(job_id, cancel_result): amberd pushes "job cancelled" signals
        self._inflight_changed = asyncio.Condition()
        self.started = False
        self._scheduler_tick_started: float | None = None
        self._wake_requested_at: float | None = None
        # (goal_spec, dry_run) -> (plan | None, intake ticket specs); installed by amberd, which owns the templates
        self.intake_planner: Any = None
        # E7: the E1 authority gate (planner.authority.AuthorityGate) revisions and deferred plans are checked against;
        # installed by amberd, which owns identity. None = no plan-time authority check (dispatch still gates).
        self.authority: Any = None
        # Absent-approver delegation (approval_policy.ApprovalDelegation); installed by amberd from policy.yaml. None = off.
        self.approval_delegation: Any = None
        # #54: one guard in front of every model call and every model-using specialist dispatch (jobs.max_usd always; the
        # project budget when amberd installs one). Replaced by amberd when identity is configured.
        self.budget_guard: BudgetGuard = BudgetGuard(self)

    def authority_gate(self, *, job_id: str | None = None, actor: str | None = None, scope: Any = None) -> Any:
        """The ``AuthorityGate`` for this actor/job: ``self.authority`` is either a plain gate or a resolver (an object with
        ``for_actor``, e.g. ``IdentityAuthority``) that builds one from the actor's CURRENT roles and project mandates."""
        a = self.authority
        return a.for_actor(job_id=job_id, actor=actor, scope=scope) if hasattr(a, "for_actor") else a

    # ------------------------------------------------------------------ lifecycle
    def side_effecting_types(self) -> set[str]:
        return {t for t, h in self.handlers.items() if getattr(h, "side_effecting", False)}

    async def start(self) -> dict[str, Any]:
        """Resume after a crash/restart: void dead leases, verify checkpoint+replay == projections."""
        from amber_harness.story import _wall_iso
        started_wall = _wall_iso()
        reclaimed = await self.store.tx(core.reclaim_running)
        interrupted = await self.store.tx(interrupt_orphan_calls)  # R-35: a call with a start and no span never returned
        jobs = await self.store.read(lambda c: [r[0] for r in c.execute(
            "SELECT job_id FROM jobs WHERE status NOT IN ('SUCCEEDED','CANCELLED')")])
        hashes = {}
        for j in jobs:
            hashes[j] = await self.store.read(lambda c, j=j: core.verify_resume(c, j))
        self.started = True
        boot = {"reclaimed": reclaimed, "interrupted_calls": interrupted, "verified_jobs": hashes}
        if self.journal is not None:
            await self.journal.boot(self, started_wall=started_wall, result=boot)
        self._wake.set()
        return boot

    def wake(self) -> None:
        if self._wake_requested_at is None:
            self._wake_requested_at = time.monotonic()
        self._wake.set()

    rate_limit_max_parks = 12
    rate_limit_max_wait = timedelta(hours=24)

    async def _park_rate_limited(self, ctx: Any, cl: dict[str, Any], e: ConnectorRateLimited, sp: Any, *, reads: Any) -> bool:
        """A provider usage limit never FAILS a node: park until ``reset_at`` (default backoff when unknown) without
        consuming an attempt. Past ``rate_limit_max_parks`` parks, or a reset more than 24h away, open a ticket instead."""
        job_id, node_id = ctx.job_id, ctx.node_id
        parks = await self.store.read(lambda c: c.execute(
            "SELECT COUNT(*) FROM event_log WHERE job_id=? AND node_id=? AND event_type='NODE_RETRY_SCHEDULED'"
            " AND json_extract(payload,'$.rate_limited')=1", (job_id, node_id)).fetchone()[0])
        now = self.clock.now()
        approved_retry = False
        if (e.reset_at is not None and e.reset_at > now + self.rate_limit_max_wait) or parks >= self.rate_limit_max_parks:
            try:
                decision = await ctx.ask_human(
                    trigger_type="MISSING_DATA", severity="HIGH", title="LLM provider usage limit keeps blocking this step",
                    question=f"{e}. Wait for the limit to reset, switch provider, or cancel?",
                    options=[{"option_id": "approve", "label": "Retry", "effect": "Retry the step"},
                             {"option_id": "reject", "label": "Stop", "effect": "Fail this step"}], key="rate-limit")
            except Suspend as s:
                sp.attrs["outcome"] = "WAITING"
                await self._tx(lambda c: core.suspend_on_wait(
                    c, job_id, node_id, wait_id=s.wait_id, kind=s.kind, spec=s.spec, quorum_n=s.quorum_n,
                    wake_at=s.wake_at, reads=reads, hitl=s.ticket, attempt=cl["attempt"]))
                return True
            if decision.get("status") != "APPROVED":
                return False  # the human chose Stop: fail this step
            approved_retry = True  # a human already approved Retry: a further limit parks again (never exhausts attempts)
        if e.reset_at is not None:
            when = max(e.reset_at, now)
            if approved_retry:
                when = min(when, now + self.rate_limit_max_wait)
        else:
            when = now + timedelta(seconds=min(self.retry_max, self.retry_base * 2 ** parks))
        sp.attrs["outcome"] = "RETRY"
        sp.attrs["rate_limited"] = True
        sp.status = "ERROR"
        await self._tx(lambda c: core.fail_node(c, job_id, node_id, error=f"{type(e).__name__}: {e}", retry_at=iso(when),
                                                reads=reads, attempt=cl["attempt"], rate_limited=True))
        return True

    async def _tx(self, fn: Any) -> Any:
        out = await self.store.tx(fn)
        self._wake.set()
        return out

    # ------------------------------------------------------------------ public API
    async def create_job(self, *, goal_text: str, client_request_id: str, goal_spec: dict[str, Any],
                         max_usd: float = 5.0, tenant_id: str = "default",
                         intake_tickets: list[dict[str, Any]] | None = None, dry_run: bool = False) -> tuple[str, bool]:
        jid = new_job_id()
        return await self._tx(lambda c: core.create_job(c, job_id=jid, goal_text=goal_text, goal_spec=goal_spec,
                                                        client_request_id=client_request_id, tenant_id=tenant_id,
                                                        max_usd=max_usd, intake_tickets=intake_tickets, dry_run=dry_run))

    async def submit_plan(self, job_id: str, plan: dict[str, Any], *, if_absent: bool = False) -> list[str]:
        return await self._tx(lambda c: core.submit_plan(c, job_id, plan, set(self.handlers),
                                                         self.side_effecting_types(), if_absent=if_absent))

    async def revise_plan(self, job_id: str, plan: dict[str, Any], *, reason: str, requested_by: str,
                          constraint_patch: dict[str, Any] | None = None, evidence_text: str = "", catalog: Any = None,
                          gate: Any = None, endpoints: dict[str, Any] | None = None) -> dict[str, Any]:
        """Structural replan (E7 40/41): validate ``plan`` (already-expanded nodes/edges) against the job's goal (with an
        optional ``constraint_patch`` and ``evidence_text`` that grounds any new literal), re-check authority (RBAC +
        mandates, V9) for every effect not yet executed, then apply it as plan_version+1 in one transaction.
        Raises ``RevisionRefused`` / ``EngineError`` with nothing changed on any failure."""
        from amber_harness.planner import revision
        from amber_harness.planner.authority import check_plan_authority
        from amber_harness.planner.capabilities import CapabilityCatalog
        from amber_harness.planner.catalog_planner import _read_directory
        from amber_harness.planner.plan_validator import ADAPTIVE_TYPES, MAX_NODES_ADAPTIVE, validate_composed_plan

        gate = gate if gate is not None else self.authority_gate(job_id=job_id, actor=requested_by)
        job = await self.store.read(lambda c: dict(core.job_row(c, job_id)))
        spec = core._merge_patch(json.loads(job["goal_spec"]), constraint_patch or {})
        catalog = catalog or CapabilityCatalog(None, gate=gate)
        text = job["goal_text"] + ("\n" + evidence_text if evidence_text else "")
        errs = validate_composed_plan(plan, goal_text=text, goal_spec=spec, catalog=catalog, allowed_types=ADAPTIVE_TYPES,
                                      max_nodes=MAX_NODES_ADAPTIVE)
        if not errs and gate is not None:
            vendors = parties = None
            if endpoints is not None and any(n["type"] == "effect.email" for n in plan["nodes"]):
                vendors, parties, problem = await _read_directory(endpoints)
                if problem:
                    errs = [f"V7 {problem}"]
            if not errs:
                errs = check_plan_authority(plan, gate=gate, goal_spec=spec, vendors=vendors, parties=parties, catalog=catalog)
        if errs:
            raise EngineError("INVALID_INPUT", "revised plan rejected: " + "; ".join(errs[:6]))

        def _tx(c: Any) -> dict[str, Any]:
            if constraint_patch:  # same tx: evidence invalidation (stale reads, approvals) and the structure change together
                core.apply_constraint_patch(c, job_id, constraint_patch, cause_seq=None, actor=f"human:{requested_by}")
            return revision.apply_revision(c, job_id, plan, reason=reason, requested_by=requested_by,
                                           known_types=set(self.handlers), side_effecting_types=self.side_effecting_types())
        return await self._tx(_tx)

    def _artifact_rows(self, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for a in artifacts:
            data = base64.b64decode(a["content_b64"]) if "content_b64" in a else a["content"].encode()
            aid = "sha256:" + sha256_hex(data)
            p = self.store.blobs.put(aid, data)
            meta = a.get("meta", {})
            revision = a.get("revision", "A")
            if a["logical_name"].startswith("quote:"):
                meta = quote_metadata(data, a.get("mime_type", "text/plain"), meta)
                # Do not invent a supplier revision for an unlabeled quote: dates may establish its order.
                revision = a.get("revision") or ""
            rows.append({"artifact_id": aid, "logical_name": a["logical_name"], "kind": a.get("kind", "SOURCE_EMAIL"),
                         "mime_type": a.get("mime_type", "text/plain"), "byte_size": len(data), "uri": p.as_uri(),
                         "revision": revision, "source_ref": a.get("source_ref"), "meta": meta})
        return rows

    async def submit_external_event(self, *, event_kind: str, dedupe_key: str, payload: dict[str, Any],
                                    job_id: str | None = None, artifacts: list[dict[str, Any]] | None = None,
                                    actor: str = "external") -> dict[str, Any]:
        rows = self._artifact_rows(artifacts or [])  # blobs are content-addressed: safe to write before the tx
        out = await self._tx(lambda c: core.submit_external_event(
            c, job_id=job_id, event_kind=event_kind, dedupe_key=dedupe_key, payload=payload, artifacts=rows, actor=actor))
        if self.journal is not None:
            await self.journal.inbound(self, event_kind=event_kind, dedupe_key=dedupe_key, result=out)
        return out

    async def resolve_hitl(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("now", iso(self.clock.now()))  # receipt expiry runs on the engine's injectable clock
        if "intake_planner" not in kw:
            deferred = await self.store.read(lambda c: _deferred_plan(c, kw.get("hitl_id", "")))
            if deferred is not None:  # E7 MISSING_INFO: the answered ticket carries the plan to validate and start
                from amber_harness.planner.adaptive import deferred_intake_planner
                jid = await self.store.read(lambda c: (c.execute("SELECT job_id FROM hitl_requests WHERE hitl_id=?",
                                                                 (kw["hitl_id"],)).fetchone() or [None])[0])
                kw["intake_planner"] = deferred_intake_planner(deferred, self.authority_gate(job_id=jid, actor=kw.get("resolved_by")))
        kw.setdefault("intake_planner", self.intake_planner)  # set by the admission layer (amberd) that owns templates
        kw.setdefault("known_types", set(self.handlers))
        kw.setdefault("side_effecting_types", self.side_effecting_types())
        try:
            out = await self._tx(lambda c: core.resolve_hitl(c, **kw))
        except EngineError as e:  # the refusing tx rolled back: only the journal can show a refused (e.g. stale) approval
            if self.journal is not None and e.code in ("STALE_NONCE", "CONFLICT"):
                await self.journal.approval(self, hitl_id=kw.get("hitl_id", ""), resolved_by=kw.get("resolved_by"),
                                            decision=kw.get("decision"), error=e)
            raise
        if self.journal is not None:
            await self.journal.approval(self, hitl_id=kw.get("hitl_id", ""), resolved_by=kw.get("resolved_by"),
                                        decision=kw.get("decision"))
        return out

    cancel_inflight_wait_seconds = 30.0

    @contextlib.asynccontextmanager
    async def dispatching(self, job_id: str, connector: str, action: str) -> Any:
        """Mark one effect in flight for ``job_id`` (see ledger.side_effect). Refused while a cancel is pending."""
        if job_id in self._cancelling:
            raise ledger.DispatchRefused(connector, action, "job is being CANCELLED")
        self._inflight[job_id] = self._inflight.get(job_id, 0) + 1
        task = asyncio.current_task()
        if task is not None:  # a cancel never interrupts this task while it is past the last receipt check
            self._dispatch_tasks[task] = self._dispatch_tasks.get(task, 0) + 1
        try:
            yield
        finally:
            if task is not None:
                left = self._dispatch_tasks.get(task, 1) - 1
                if left > 0:
                    self._dispatch_tasks[task] = left
                else:
                    self._dispatch_tasks.pop(task, None)
            async with self._inflight_changed:
                self._inflight[job_id] -= 1
                self._inflight_changed.notify_all()

    cancel_stop_wait_seconds = 10.0
    TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})

    def _job_tasks(self, job_id: str) -> dict[str, asyncio.Task[None]]:
        me = asyncio.current_task()
        return {n: t for (j, n), t in self._running.items() if j == job_id and t is not me and not t.done()}

    async def cancel_job(self, job_id: str, *, reason: str, requested_by: str, killed_by: str | None = None,
                         refuse_terminal: bool = False) -> dict[str, Any]:
        """Stop a job for real, then commit the cancel.

        1. New dispatches are refused (``dispatching`` raises DispatchRefused) from this point on.
        2. Every running node task of the job that is NOT inside an effect dispatch is cancelled at once: an in-flight
           LLM or specialist (MCP) call is abandoned (CLI providers kill their subprocess on cancel).
        3. A dispatch already past its last receipt check is waited for, never raced: the cancel blocks until that
           effect's ledger row is final (COMMITTED/FAILED), then cancels that task too. If the wait exceeds
           ``cancel_inflight_wait_seconds`` the cancel is refused with CONFLICT, the stopped nodes go back to READY and
           nothing else changed.
        4. One transaction cancels the job, its open nodes, waits and HITL tickets and records ``JOB_CANCELLED`` (with
           ``killed_by``, ``reason`` and the ``interrupted`` nodes) plus one ``MCP_CALL_INTERRUPTED`` per abandoned
           specialist call. After it commits the receipt gate refuses every effect of the job (``job is CANCELLED``).

        ``refuse_terminal``: raise ``CONFLICT`` ("already_terminal: <status>") instead of cancelling a SUCCEEDED/FAILED
        job (a user kill); the default keeps the frozen ``cancel_job`` tool's behaviour."""
        self._cancelling.add(job_id)
        stopped: dict[str, asyncio.Task[None]] = {}
        try:
            status = await self.store.read(lambda c: core.job_row(c, job_id)["status"])
            if refuse_terminal and status in self.TERMINAL_STATUSES:
                raise EngineError("CONFLICT", f"already_terminal: {status}")
            for node_id, t in self._job_tasks(job_id).items():
                if t not in self._dispatch_tasks:
                    t.cancel()
                    stopped[node_id] = t
            timed_out = False
            async with self._inflight_changed:
                try:
                    await asyncio.wait_for(self._inflight_changed.wait_for(lambda: self._inflight.get(job_id, 0) == 0),
                                           self.cancel_inflight_wait_seconds)
                except asyncio.TimeoutError:
                    timed_out = True
            if timed_out:
                await self._settle(stopped)
                await self._release_stopped(job_id, list(stopped))
                raise EngineError("CONFLICT", f"job {job_id} has an external effect in flight; retry the cancel")
            for node_id, t in self._job_tasks(job_id).items():  # tasks whose effect just finished: stop them now
                t.cancel()
                stopped[node_id] = t
            await self._settle(stopped)
            out = await self._cancel_job(job_id, reason=reason, requested_by=requested_by, killed_by=killed_by,
                                         refuse_terminal=refuse_terminal)
            for t in self._job_tasks(job_id).values():  # defensive: nothing of a cancelled job keeps running
                t.cancel()
        finally:
            self._cancelling.discard(job_id)
        for listener in list(self.cancel_listeners):
            try:
                await listener(job_id, out)
            except Exception as e:  # a notification channel must never undo or fail a committed cancel
                log.warning("cancel listener for %s failed: %r", job_id, e)
        return out

    async def _settle(self, tasks: dict[str, asyncio.Task[None]]) -> None:
        """Wait (bounded) for cancelled node tasks to unwind (spans written, leases still held, rows still RUNNING)."""
        pending = [t for t in tasks.values() if not t.done()]
        if pending:
            _, still = await asyncio.wait(pending, timeout=self.cancel_stop_wait_seconds)
            for t in still:
                log.warning("node task %s did not stop within %.0fs of a cancel", t.get_name(), self.cancel_stop_wait_seconds)

    async def _release_stopped(self, job_id: str, node_ids: list[str]) -> None:
        """A refused cancel must leave the job runnable: nodes whose task was stopped go back to READY (as on boot)."""
        def _tx(c: Any) -> None:
            for node_id in node_ids:
                r = c.execute("SELECT status, lease_owner FROM dag_nodes WHERE job_id=? AND node_id=?",
                              (job_id, node_id)).fetchone()
                if r is None or r[0] != "RUNNING":
                    continue
                c.execute("UPDATE dag_nodes SET lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND node_id=?",
                          (job_id, node_id))
                core.emit(c, job_id, "NODE_READY", node_id=node_id, payload={"released_after_refused_cancel": r[1]},
                          proj=[{"t": "node", "id": node_id, "status": "READY"}])
                core.refresh_job_status(c, job_id)
        if node_ids:
            await self._tx(_tx)

    @staticmethod
    def _node_label(node_type: str, node_id: str, params: str | None) -> str:
        try:
            p = json.loads(params or "{}")
        except ValueError:
            p = {}
        named = next((p[k] for k in ("label", "title", "name") if isinstance(p.get(k), str) and p[k].strip()), None)
        return (named or f"{node_type.replace('.', ' ').replace('_', ' ')} ({node_id})")[:200]

    async def _cancel_job(self, job_id: str, *, reason: str, requested_by: str, killed_by: str | None = None,
                          refuse_terminal: bool = False) -> dict[str, Any]:
        def _tx(c: Any) -> dict[str, Any]:
            j = core.job_row(c, job_id)
            if refuse_terminal and j["status"] in self.TERMINAL_STATUSES:  # re-checked atomically with the write
                raise EngineError("CONFLICT", f"already_terminal: {j['status']}")
            proj: list[dict[str, Any]] = [{"t": "job", "cancelled": True}]
            interrupted: list[dict[str, Any]] = []
            for r in c.execute("SELECT node_id, node_type, status, params FROM dag_nodes WHERE job_id=? ORDER BY node_id",
                               (job_id,)):
                if r[2] not in DONE and r[2] not in ("FAILED", "CANCELLED"):
                    proj.append({"t": "node", "id": r[0], "status": "CANCELLED"})
                    if r[2] in ("RUNNING", "WAITING"):  # work in progress (a running step or one parked on a wait)
                        interrupted.append({"node_id": r[0], "label": self._node_label(r[1], r[0], r[3]),
                                            "status": r[2]})
            # every specialist call of a RUNNING node's current attempt that never returned an envelope: its span is
            # missing (the task is still unwinding) or CANCELLED (this cancel abandoned it). Same dedupe key as the boot
            # path (R-35), so a later boot never records it twice.
            calls = []
            for seq, node_id, payload in c.execute(
                    "SELECT e.seq, e.node_id, e.payload FROM event_log e JOIN dag_nodes n ON n.job_id=e.job_id"
                    " AND n.node_id=e.node_id WHERE e.job_id=? AND e.event_type='MCP_CALL_STARTED' AND n.status='RUNNING'"
                    " AND json_extract(e.payload,'$.attempt')=n.attempt"
                    " AND NOT EXISTS (SELECT 1 FROM telemetry_spans s WHERE s.span_id=json_extract(e.payload,'$.span_id')"
                    "   AND s.status<>'CANCELLED')"
                    " ORDER BY e.seq", (job_id,)).fetchall():
                p = json.loads(payload)
                try:
                    core.emit(c, job_id, "MCP_CALL_INTERRUPTED", node_id=node_id, causation_seq=seq,
                              payload={"span_id": p["span_id"], "server": p["server"], "tool": p["tool"],
                                       "started_seq": seq, "reason": "job cancelled"
                                       + (f" (killed by the {killed_by})" if killed_by else "")},
                              dedupe_key=f"mcp_call_interrupted:{p['span_id']}")
                except core.DuplicateEvent:
                    continue
                calls.append({"node_id": node_id, "server": p["server"], "tool": p["tool"], "span_id": p["span_id"]})
            for r in c.execute("SELECT wait_id FROM waits WHERE job_id=? AND status='OPEN'", (job_id,)):
                proj.append({"t": "wait", "id": r[0], "status": "CANCELLED"})
            for r in c.execute("SELECT hitl_id FROM hitl_requests WHERE job_id=? AND status='OPEN'", (job_id,)):
                proj.append({"t": "hitl", "id": r[0], "status": "CANCELLED"})
            drafts = [dict(r) for r in c.execute("SELECT idem_key, external_ref FROM idempotency_ledger"
                                                 " WHERE job_id=? AND mode='DRAFT' AND status='COMMITTED'", (job_id,))]
            # Cancel never dispatches (R-33/R-32): no connector call, no COMPENSATED. A draft with a provider record
            # (external_ref) is left in place there, untouched; one with none was only ever local state.
            disposition = {d["idem_key"]: "drafts_left_in_place" if d["external_ref"] else "discarded_local" for d in drafts}
            comp = compensation_summary(c, job_id)
            payload = {"reason": reason, "requested_by": requested_by, "draft_keys": [d["idem_key"] for d in drafts],
                       "draft_disposition": disposition, "compensation_status": comp["compensation_status"],
                       "standing_effects": comp["standing_effects"], "interrupted": interrupted,
                       "interrupted_mcp_calls": calls}
            if killed_by:
                payload["killed_by"] = killed_by
            seq = core.emit(c, job_id, "JOB_CANCELLED", payload=payload, proj=proj, actor=f"human:{requested_by}",
                            dedupe_key=f"cancel:{job_id}")
            return {"drafts": drafts, "seq": seq}
        try:
            out = await self._tx(_tx)
        except core.DuplicateEvent as dup:
            out = {"drafts": [], "seq": dup.seq}
        left = [d["external_ref"] for d in out["drafts"] if d["external_ref"]]
        local = [d["idem_key"] for d in out["drafts"] if not d["external_ref"]]
        # drafts_voided / compensations_run are the frozen contract's fields: nothing was voided or compensated.
        comp = await self.store.read(lambda c: compensation_summary(c, job_id))  # truthful: from the ledger, after the cancel
        return {"job_id": job_id, "status": "CANCELLED", "drafts_voided": [], "compensations_run": [],
                "drafts_left_in_place": left, "drafts_discarded_local": local, **comp,
                "cancel": await self.store.read(lambda c: cancel_record(c, job_id))}

    async def job_state(self, job_id: str, include: list[str] | None = None) -> dict[str, Any]:
        """Shape of tools.schema.json#/$defs/get_job_state_out (SATISFIED is reported as SUCCEEDED there)."""
        include = include or ["hitl", "economics"]

        def _r(c: Any) -> dict[str, Any]:
            j = core.job_row(c, job_id)
            counts: dict[str, int] = {}
            satisfied = 0
            for status, n in c.execute("SELECT status, COUNT(*) FROM dag_nodes WHERE job_id=? GROUP BY status", (job_id,)):
                if status == "SATISFIED":
                    satisfied += n
                    status = "SUCCEEDED"
                counts[status] = counts.get(status, 0) + n
            waiting = []
            for r in c.execute("SELECT w.node_id, w.wait_kind, w.wake_at FROM waits w JOIN dag_nodes n ON n.job_id=w.job_id"
                               " AND n.node_id=w.node_id WHERE w.job_id=? AND w.status='OPEN' AND n.status='WAITING'"
                               " ORDER BY w.node_id", (job_id,)):
                item = {"node_id": r[0], "wait_kind": r[1]}
                if r[2]:
                    item["wake_at"] = r[2]
                waiting.append(item)
            open_hitl = []
            for t in c.execute("SELECT * FROM hitl_requests WHERE job_id=? AND status='OPEN' ORDER BY created_at, hitl_id",
                               (job_id,)):
                open_hitl.append({"hitl_id": t["hitl_id"], "trigger_type": t["trigger_type"], "severity": t["severity"],
                                  "title": t["title"], "question": t["question"], "decision_nonce": t["decision_nonce"],
                                  "options": json.loads(t["options"]), "citation_ids": json.loads(t["citation_ids"])})
            out: dict[str, Any] = {"job_id": job_id, "status": j["status"], "plan_version": j["plan_version"],
                                   "node_counts": counts, "waiting_on": waiting, "open_hitl": open_hitl,
                                   "last_event_seq": j["last_event_seq"]}
            if "economics" in include:
                out["economics"] = job_economics(c, job_id)
            done = completion(c, job_id)
            if done["outcome"]:
                out["outcome"] = done["outcome"]
                out["outcomes"] = {"met": done["met"], "handed_off": done["handed_off"]}
            total = sum(counts.values())
            killed = kill_notice(cancel_record(c, job_id)) if j["status"] == "CANCELLED" else None
            out["summary"] = ((f"{killed} " if killed else "")
                              + f"{j['status']}: {total} nodes; " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
                              + (f" ({satisfied} SATISFIED by a causal reply, counted as SUCCEEDED)" if satisfied else "")
                              + f"; {len(open_hitl)} open HITL; waiting on {len(waiting)}")[:1200]
            return out
        return await self.store.read(_r)

    async def audit_trace(self, job_id: str, *, from_seq: int = 0, to_seq: int | None = None,
                          as_of_seq: int | None = None, limit: int = 100) -> dict[str, Any]:
        def _r(c: Any) -> dict[str, Any]:
            core.job_row(c, job_id)
            q, a = "SELECT seq, event_type, node_id, actor, created_at, payload FROM event_log WHERE job_id=? AND seq>=?", [job_id, from_seq]
            if to_seq is not None:
                q += " AND seq<=?"
                a.append(to_seq)
            rows = c.execute(q + " ORDER BY seq LIMIT ?", (*a, limit + 1)).fetchall()
            events = []
            for r in rows[:limit]:
                body = json.loads(r["payload"])
                body.pop("_proj", None)
                ev = {"seq": r["seq"], "event_type": r["event_type"], "actor": r["actor"], "created_at": r["created_at"],
                      "summary": canonical(body)[:300]}
                if r["node_id"] is not None:
                    ev["node_id"] = r["node_id"]
                events.append(ev)
            out: dict[str, Any] = {"events": events, "next_seq": rows[limit]["seq"] if len(rows) > limit else None}
            if as_of_seq is not None:
                st = core.state_as_of(c, job_id, as_of_seq)
                out["state_as_of"] = st
                out["state_hash"] = sha256_hex(canonical(st))
            return out
        return await self.store.read(_r)

    # ------------------------------------------------------------------ scheduler
    def _now(self) -> str:
        return iso(self.clock.now())

    async def _tick(self) -> int:
        now = self._now()
        await self.store.tx(lambda c: core.expire_timers(c, now))
        free = self.fanout - len(self._running)
        if free <= 0:
            return 0
        lease_until = iso(self.clock.now() + timedelta(seconds=self.lease_seconds))
        busy = set(self._running)
        halted = set(self._cancelling)  # a job being cancelled starts no new step while its cancel is in progress
        claims = await self.store.tx(lambda c: core.claim_ready(c, now=now, limit=free, owner=self.owner,
                                                                lease_until=lease_until, exclude=busy,
                                                                exclude_jobs=halted))
        for cl in claims:
            k = (cl["job_id"], cl["node_id"])
            task = asyncio.create_task(self._run_node(cl), name=f"node:{cl['node_id']}")
            task.add_done_callback(self._log_task_failure)
            self._running[k] = task
        return len(claims)

    @staticmethod
    def _log_task_failure(t: asyncio.Task[None]) -> None:
        if not t.cancelled() and t.exception() is not None:
            log.error("node task %s crashed: %r", t.get_name(), t.exception())

    async def run_until_quiescent(self, *, timeout: float = 60.0, max_sleep: float = 2.0) -> None:
        """Run until no node is READY/RUNNING. Sleeps (real time) only for retries due within ``max_sleep``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if loop.time() > deadline:
                raise TimeoutError("engine did not quiesce")
            await self._tick()
            if self._running:
                done, _ = await asyncio.wait(list(self._running.values()), return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if not t.cancelled():  # a node task stopped by cancel_job is a normal outcome, not a crash
                        t.result()
                continue
            nxt = await self.store.read(core.next_wake_at)
            if nxt is None:
                return
            delay = (parse_iso(nxt) - self.clock.now()).total_seconds()
            if delay <= 0:
                continue
            if delay > max_sleep or not isinstance(self.clock, SystemClock):
                return
            await asyncio.sleep(delay)

    async def run_forever(self, stop: asyncio.Event) -> None:
        stall_file = (
            os.environ.get("AMBER_SCHEDULER_STALL_FILE")
            if os.environ.get("AMBER_ENV", "development") != "production"
            else None
        )
        while not stop.is_set():
            self._wake.clear()
            self._wake_requested_at = None
            storage_err = False
            self._scheduler_tick_started = time.monotonic()
            try:
                while stall_file and Path(stall_file).exists() and not stop.is_set():
                    await asyncio.sleep(0.05)
                if stop.is_set():
                    break
                try:
                    await self._tick()
                    nxt = await self.store.read(core.next_wake_at)
                except (sqlite3.Error, OSError) as exc:
                    log.warning("scheduler tick deferred after storage error: %s", exc)
                    nxt = None
                    storage_err = True
            finally:
                self._scheduler_tick_started = None
            timeout = None
            if storage_err:
                timeout = 0.5
            elif nxt is not None:
                timeout = max(0.0, (parse_iso(nxt) - self.clock.now()).total_seconds())
                if not isinstance(self.clock, SystemClock):
                    timeout = min(timeout, 0.5)
            elif stall_file:
                timeout = 0.1
            waiters = [asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait()),
                       *self._running.values()]
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for w in waiters[:2]:
                w.cancel()

    async def _run_node(self, cl: dict[str, Any]) -> None:
        job_id, node_id, ntype = cl["job_id"], cl["node_id"], cl["node_type"]
        try:
            handler = self.handlers[ntype]
            async with self.spans.span(job_id, "NODE", ntype, node_id=node_id, attrs={"attempt": cl["attempt"]}) as sp:
                ctx = NodeContext(self, job_id=job_id, node_id=node_id, node_type=ntype, params=cl["params"],
                                  attempt=cl["attempt"], span=sp)
                try:
                    await self.budget_guard.check_node(job_id, ntype, cl["params"])  # #54: no model-using dispatch once spent
                    out = await handler.run(ctx, cl["params"])
                    if not isinstance(out, dict):
                        raise EngineError("SCHEMA_VALIDATION_FAILED", f"{ntype} returned {type(out).__name__}, not an object")
                    data = canonical(out).encode()
                except Suspend as s:
                    sp.attrs["outcome"] = "WAITING"
                    await self._tx(lambda c: core.suspend_on_wait(
                        c, job_id, node_id, wait_id=s.wait_id, kind=s.kind, spec=s.spec, quorum_n=s.quorum_n,
                        wake_at=s.wake_at, reads=ctx.reads_list(), hitl=s.ticket, attempt=cl["attempt"]))
                    return
                except Exception as e:
                    if isinstance(e, ConnectorRateLimited) and await self._park_rate_limited(ctx, cl, e, sp, reads=ctx.reads_list()):
                        return
                    invalid_request = (isinstance(e, EngineError) and not e.retryable
                                       and e.code in ("INVALID_INPUT", "SCHEMA_VALIDATION_FAILED"))
                    retryable = not (invalid_request or isinstance(e, (NodeRejected, ledger.PermanentRefusal)))
                    retry_at = None
                    if retryable and cl["attempt"] < cl["max_attempts"]:
                        backoff = min(self.retry_max, self.retry_base * 2 ** (cl["attempt"] - 1))
                        backoff *= 1 + random.Random(f"{job_id}|{node_id}|{cl['attempt']}").uniform(0, 0.2)
                        retry_at = iso(self.clock.now() + timedelta(seconds=backoff))
                    sp.attrs["outcome"] = "RETRY" if retry_at else "FAILED"
                    sp.status = "ERROR"
                    await self._tx(lambda c: core.fail_node(c, job_id, node_id, error=f"{type(e).__name__}: {e}",
                                                            retry_at=retry_at, reads=ctx.reads_list(),
                                                            attempt=cl["attempt"]))
                    return
                aid = "sha256:" + sha256_hex(data)
                p = self.store.blobs.put(aid, data)
                sp.attrs["outcome"] = "SUCCEEDED"

                def _done(c: Any) -> dict[str, Any]:
                    core.ingest_artifact(c, job_id=job_id, artifact_id=aid, logical_name=f"node:{node_id}",
                                         kind="NODE_OUTPUT", mime_type="application/json", byte_size=len(data),
                                         uri=p.as_uri())
                    return core.complete_node(c, job_id, node_id, output_ref=aid, reads=ctx.reads_list(),
                                              attempt=cl["attempt"])
                await self._tx(_done)
        finally:
            try:  # #54: specialists' reported usage counts toward spend; BUDGET_WARNING / BUDGET_EXCEEDED events
                await self.budget_guard.after_node(job_id, node_id)
            except Exception as e:  # accounting must never fail or strand a node
                log.warning("budget settle for %s/%s failed: %r", job_id, node_id, e)
            if self._running.get((job_id, node_id)) is asyncio.current_task():
                del self._running[(job_id, node_id)]
            self._wake.set()

    async def close(self) -> None:
        tasks = list(self._running.values())
        for t in tasks:
            t.cancel()
        # Node finally blocks write accounting and release state. Keep the actor alive until they finish.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.started = False
        if self.journal is not None:
            await self.journal.stop(self)
        self.store.close()
