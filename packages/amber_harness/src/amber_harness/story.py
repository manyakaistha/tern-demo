"""A judge-readable job story: one ordered, typed timeline of what happened across the simulated days of a long job.

Two halves:

* ``StoryJournal``: a SIDECAR SQLite file (``story_journal.db`` beside ``harness.db``) holding the facts the event log
  cannot hold, written best-effort by the engine and never read back by it:

  - daemon boots and clean stops (a boot with no clean stop before it means the previous process died: a crash), with
    the in-flight effects (ledger rows still ``PREPARED``) and the interrupted specialist calls each job had at boot;
  - an inbound event absorbed as a duplicate (the event log deliberately does not change on a duplicate);
  - an approval refused as stale (the refusing transaction rolls back, so nothing reaches the event log);
  - the engine-clock instant of every inbound event and approval (event-log times are wall time; the simulated clock
    can run days ahead of it).

  Every journal write is wrapped so that it can never change engine behaviour; a failed write is logged and dropped.

* ``build_story``: reads ``harness.db`` (and the journal, and optionally the provider files ``mail.db`` / ``erp.db``)
  READ-ONLY and returns ``{"entries": [...], "days": [...], ...}``. Each entry is typed (``kind``), positioned
  (``pos``: event-log sequence; journal rows sit just after the last sequence they saw), carries its simulated time
  (``sim_at`` / ``sim_day``) and the basis of that time (``engine`` = recorded on the engine clock, ``derived`` = wall
  time plus the engine-clock offset of the nearest earlier anchor, ``recorded`` = no anchor, wall time), badges and the
  evidence behind it.

``render_html`` turns a story into one self-contained HTML file (inline CSS and script, no network).
"""
from __future__ import annotations

import html
import json
import logging
import os
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from amber_harness.clock import iso, parse_iso
from amber_harness.telemetry import _trace_bundle, cost_report

log = logging.getLogger("amber.story")

JOURNAL_NAME = "story_journal.db"
KINDS = ("job", "inbound", "decision", "approval", "effect", "restart", "outage", "timer", "model")
BADGES = {
    "crash": "crash",
    "reconciled": "reconciled, not resent",
    "stale_refused": "stale approval refused",
    "duplicate": "duplicate ignored",
    "superseded": "superseded",
    "revision": "revision",
    "draft": "DRAFT",
    "in_flight": "in flight at crash",
    "outage": "outage",
    "expired": "approver absent, expired",
    "delegated": "delegated to backup",
    "refused": "decision refused",
}
_SCHEMA = ("CREATE TABLE IF NOT EXISTS story_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
           "job_id TEXT, after_seq INTEGER, wall_at TEXT NOT NULL, engine_at TEXT, payload TEXT NOT NULL)")


def _wall_iso(dt: datetime | None = None) -> str:
    """Wall time in the event log's own format (``...T10:09:22.051Z``) so the two compare as strings."""
    dt = dt or datetime.now(UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ===================================================================================================== journal (write)
class StoryJournal:
    """Append-only sidecar journal. ``beside(path)`` returns None for an in-memory store."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.boot_id: str | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with self._conn() as c:
            c.execute(_SCHEMA)

    @classmethod
    def beside(cls, harness_db: str | Path) -> StoryJournal | None:
        if str(harness_db) == ":memory:":
            return None
        try:
            return cls(Path(harness_db).with_name(JOURNAL_NAME))
        except (OSError, sqlite3.Error) as e:  # the journal is optional: never stop a daemon from starting
            log.warning("story journal unavailable: %s", e)
            return None

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def _write(self, rows: list[tuple[str, str | None, int | None, str, str | None, dict[str, Any]]]) -> None:
        with self._conn() as c:
            c.executemany("INSERT INTO story_journal(kind,job_id,after_seq,wall_at,engine_at,payload) VALUES (?,?,?,?,?,?)",
                          [(k, j, s, w, e, json.dumps(p, default=str, sort_keys=True)) for k, j, s, w, e, p in rows])

    @staticmethod
    def _engine_now(engine: Any) -> str | None:
        try:
            return iso(engine.clock.now())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    async def _max_seq(engine: Any, job_id: str) -> int | None:
        return await engine.store.read(lambda c: c.execute(
            "SELECT MAX(seq) FROM event_log WHERE job_id=?", (job_id,)).fetchone()[0])

    # -- hooks (each one swallows every error: the journal must never change what the engine does)
    async def boot(self, engine: Any, *, started_wall: str, result: dict[str, Any]) -> None:
        try:
            await self._boot(engine, started_wall, result)
        except Exception as e:  # noqa: BLE001
            log.warning("story journal boot write failed: %s", e)

    async def _boot(self, engine: Any, started_wall: str, result: dict[str, Any]) -> None:
        with self._conn() as c:
            last = c.execute("SELECT kind, wall_at FROM story_journal WHERE job_id IS NULL"
                             " AND kind IN ('daemon_boot','daemon_stop') ORDER BY id DESC LIMIT 1").fetchone()
        previous = "first_start" if last is None else "clean_stop" if last[0] == "daemon_stop" else "crash"
        self.boot_id = uuid.uuid4().hex
        jobs = list((result.get("verified_jobs") or {}).keys())

        def per_job(c: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for j in jobs:
                last_seq = c.execute("SELECT MAX(seq) FROM event_log WHERE job_id=? AND created_at<?",
                                     (j, started_wall)).fetchone()[0]
                in_flight = [dict(zip(("node_id", "idem_key", "connector", "action", "mode", "prepared_at"), r, strict=True))
                             for r in c.execute("SELECT node_id,idem_key,connector,action,mode,prepared_at FROM"
                                                " idempotency_ledger WHERE job_id=? AND status='PREPARED'"
                                                " ORDER BY prepared_at", (j,))]
                interrupted = [dict(zip(("seq", "node_id", "payload"), r, strict=True)) for r in c.execute(
                    "SELECT seq,node_id,payload FROM event_log WHERE job_id=? AND event_type='MCP_CALL_INTERRUPTED'"
                    " AND created_at>=?", (j, started_wall))]
                for x in interrupted:
                    x["payload"] = _json(x["payload"])
                out[j] = {"last_seq": last_seq, "in_flight": in_flight, "interrupted_calls": interrupted}
            return out

        detail = await engine.store.read(per_job)
        now_engine = self._engine_now(engine)
        rows: list[tuple[str, str | None, int | None, str, str | None, dict[str, Any]]] = [
            ("daemon_boot", None, None, started_wall, now_engine,
             {"boot_id": self.boot_id, "previous_exit": previous, "previous_row_at": last[1] if last else None,
              "owner": getattr(engine, "owner", None)})]
        for j, d in detail.items():
            rows.append(("restart", j, d["last_seq"], started_wall, now_engine,
                         {"boot_id": self.boot_id, "previous_exit": previous, **d}))
        self._write(rows)

    async def stop(self, engine: Any) -> None:
        try:
            self._write([("daemon_stop", None, None, _wall_iso(), self._engine_now(engine), {"boot_id": self.boot_id})])
        except Exception as e:  # noqa: BLE001
            log.warning("story journal stop write failed: %s", e)

    async def inbound(self, engine: Any, *, event_kind: str, dedupe_key: str, result: dict[str, Any]) -> None:
        try:
            job_id = result.get("job_id")
            if not job_id:
                return
            seq = await self._max_seq(engine, job_id)
            kind = "duplicate" if result.get("duplicate") else "inbound"
            self._write([(kind, job_id, seq, _wall_iso(), self._engine_now(engine),
                          {"event_kind": event_kind, "dedupe_key": dedupe_key, "event_seq": result.get("event_seq")})])
        except Exception as e:  # noqa: BLE001
            log.warning("story journal inbound write failed: %s", e)

    async def approval(self, engine: Any, *, hitl_id: str, resolved_by: str | None, decision: str | None,
                       error: Exception | None = None) -> None:
        try:
            t = await engine.store.read(lambda c: c.execute(
                "SELECT job_id,status,title,node_id FROM hitl_requests WHERE hitl_id=?", (hitl_id,)).fetchone())
            if t is None:
                return
            job_id = t["job_id"]
            seq = await self._max_seq(engine, job_id)
            payload: dict[str, Any] = {"hitl_id": hitl_id, "resolved_by": resolved_by, "decision": decision,
                                       "ticket_status": t["status"], "title": t["title"], "node_id": t["node_id"]}
            if error is not None:
                payload.update(code=getattr(error, "code", type(error).__name__), message=getattr(error, "message", str(error)))
            self._write([("approval_refused" if error is not None else "approval", job_id, seq, _wall_iso(),
                          self._engine_now(engine), payload)])
        except Exception as e:  # noqa: BLE001
            log.warning("story journal approval write failed: %s", e)


# ===================================================================================================== story (read)
def _ro(path: str | Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _json(v: Any) -> Any:
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return v


def _rows(c: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in c.execute(sql, args)]
    except sqlite3.Error:
        return []


def _pt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return parse_iso(s)
    except (ValueError, TypeError):
        return None


def _usd(v: Any) -> str:
    try:
        return f"USD {float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def _effect_title(node_id: str, action: str, mode: str, ref: str | None) -> str:
    head, _, vendor = node_id.partition(":")
    if head == "rfq_send":
        return f"RFQ email sent to {vendor}"
    if head == "remind":
        return f"Reminder email sent to {vendor}"
    if head == "po_draft" or action == "create_po_draft":
        return f"Purchase order {mode} created" + (f": {ref}" if ref else "")
    return f"{action} ({mode}) on {node_id}"


class _Anchors:
    """Engine-clock anchors: (position, wall instant, engine instant). Offset = engine - wall."""

    def __init__(self) -> None:
        self.items: list[tuple[float, float, str]] = []  # (pos, offset_seconds, source)

    def add(self, pos: float, wall: str | None, engine: str | None, source: str) -> None:
        w, e = _pt(wall), _pt(engine)
        if w is not None and e is not None:
            self.items.append((pos, (e - w).total_seconds(), source))

    def offset(self, pos: float) -> tuple[float, str] | None:
        if not self.items:
            return None
        self.items.sort(key=lambda x: x[0])
        best = None
        for p, off, src in self.items:
            if p <= pos:
                best = (off, src)
            else:
                break
        return best or (self.items[0][1], self.items[0][2])


def build_story(harness_db: str | Path, job_id: str, *, journal_db: str | Path | None = None,
                mail_db: str | Path | None = None, erp_db: str | Path | None = None) -> dict[str, Any]:
    """Ordered, typed story entries for one job, from persisted rows only (read-only; works on a dead daemon's files)."""
    harness_db = Path(harness_db)
    jpath = Path(journal_db) if journal_db else harness_db.with_name(JOURNAL_NAME)
    h = _ro(harness_db)
    try:
        job = h.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(f"job {job_id} not found")
        events = _rows(h, "SELECT seq,event_type,node_id,actor,causation_seq,payload,created_at FROM event_log"
                          " WHERE job_id=? ORDER BY seq", (job_id,))
        for e in events:
            p = _json(e["payload"])
            if isinstance(p, dict):
                p.pop("_proj", None)
            e["payload"] = p if isinstance(p, dict) else {}
        tickets = {t["hitl_id"]: t for t in _rows(h, "SELECT * FROM hitl_requests WHERE job_id=?", (job_id,))}
        for t in tickets.values():
            for k in ("proposed_diff", "options", "resolution", "citation_ids"):
                t[k] = _json(t[k])
        receipts = _rows(h, "SELECT * FROM dispatch_receipts WHERE job_id=? ORDER BY minted_at", (job_id,))
        ledger = {r["idem_key"]: r for r in _rows(h, "SELECT * FROM idempotency_ledger WHERE job_id=?", (job_id,))}
        node_types = {r["node_id"]: r["node_type"] for r in _rows(h, "SELECT node_id,node_type FROM dag_nodes WHERE job_id=?",
                                                                   (job_id,))}
        reads: dict[str, list[dict[str, Any]]] = {}
        for r in _rows(h, "SELECT node_id,read_kind,read_key,version_ref FROM node_reads WHERE job_id=? ORDER BY 1,2,3",
                       (job_id,)):
            reads.setdefault(r.pop("node_id"), []).append(r)
        spans = _rows(h, "SELECT * FROM telemetry_spans WHERE trace_id=? ORDER BY started_at, span_id", (job_id,))
        trace = _trace_bundle(h, job_id)
        cost = cost_report(h, job_id)
    finally:
        h.close()
    journal: list[dict[str, Any]] = []
    journal_state = "absent"
    if jpath.exists():
        try:
            jc = _ro(jpath)
            try:
                journal = [dict(r) for r in jc.execute(
                    "SELECT * FROM story_journal WHERE job_id=? ORDER BY id", (job_id,))]
                journal_state = "present"
            finally:
                jc.close()
        except sqlite3.Error as e:
            journal_state = f"unreadable: {e}"
    for r in journal:
        r["payload"] = _json(r["payload"]) or {}
    mail = _provider_rows(mail_db, "mail_messages")
    erp = _provider_rows(erp_db, "purchase_orders")

    seq_of: dict[int, dict[str, Any]] = {e["seq"]: e for e in events}
    walls = [(e["seq"], e["created_at"]) for e in events]

    def pos_of_wall(at: str | None) -> float:
        """Position just after the last event recorded at or before a wall instant."""
        best = 0
        for s, w in walls:
            if at is not None and w <= at:
                best = s
        return best + 0.25

    # ------------------------------------------------------------------ engine-clock anchors
    anchors = _Anchors()
    for e in events:
        p = e["payload"]
        if e["event_type"] == "NODE_WOKEN" and p.get("at"):
            anchors.add(e["seq"], e["created_at"], p["at"], "timer")
    resolved_seq = {e["payload"].get("hitl_id"): e["seq"] for e in events if e["event_type"] == "HITL_RESOLVED"}
    for r in receipts:
        t = tickets.get(r["hitl_id"])
        if t and t.get("resolved_at") and r["hitl_id"] in resolved_seq:
            anchors.add(resolved_seq[r["hitl_id"]], t["resolved_at"], r["minted_at"], "receipt")
    for r in journal:  # anchor at the event the row describes (after_seq also counts the cascade it caused)
        p = r["payload"] if isinstance(r["payload"], dict) else {}
        if r["kind"] == "inbound" and p.get("event_seq"):
            apos: float | None = p["event_seq"]
        elif r["kind"] == "approval" and p.get("hitl_id") in resolved_seq:
            apos = resolved_seq[p["hitl_id"]]
        else:
            apos = r["after_seq"] + 0.5 if r["after_seq"] is not None else None
        if r["engine_at"] and apos is not None:
            anchors.add(apos, r["wall_at"], r["engine_at"], "journal")

    entries: list[dict[str, Any]] = []

    def add(kind: str, pos: float, wall: str | None, title: str, *, detail: str = "", badges: list[str] | None = None,
            evidence: dict[str, Any] | None = None, engine_at: str | None = None, ref: str | None = None,
            seq: int | None = None, jid: int = 0) -> dict[str, Any]:
        e = {"kind": kind, "pos": pos, "jid": jid, "n": len(entries), "seq": seq, "wall_at": wall, "engine_at": engine_at, "title": title,
             "detail": detail, "badges": badges or [], "evidence": evidence or {}, "ref": ref}
        entries.append(e)
        return e

    # ------------------------------------------------------------------ restarts (journal, else inferred)
    restarts = [r for r in journal if r["kind"] == "restart"]
    restart_pos = [r["after_seq"] + 0.5 if r["after_seq"] is not None else pos_of_wall(r["wall_at"]) for r in restarts]
    committed_by_key = {e["payload"].get("key"): e for e in events if e["event_type"] == "SIDE_EFFECT_COMMITTED"}
    for r, pos in zip(restarts, restart_pos, strict=True):
        p = r["payload"]
        crash = p.get("previous_exit") == "crash"
        in_flight = []
        for f in p.get("in_flight") or []:
            done = committed_by_key.get(f["idem_key"])
            in_flight.append({**f, "outcome": (f"committed via {done['payload'].get('via')} at event #{done['seq']}"
                                               if done else "not committed")})
        recon = [f for f in in_flight if "via reconcile" in f["outcome"]]
        title = ("Daemon crashed (killed without a clean stop); restarted and recovered this job" if crash else
                 "Daemon restarted after a clean stop" if p.get("previous_exit") == "clean_stop" else "Daemon started")
        detail = (f"Last event before the crash: #{p.get('last_seq')}. The crash instant itself is not recorded; it was "
                  "detected at restart." if crash else "")
        if in_flight:
            detail += f" {len(in_flight)} effect(s) were in flight (ledger PREPARED): " + ", ".join(
                f"{f['node_id']} -> {f['outcome']}" for f in in_flight) + "."
        add("restart", pos, r["wall_at"], title, detail=detail.strip(), jid=r["id"],
            badges=(["crash"] if crash else []) + (["reconciled"] if recon else []),
            engine_at=r["engine_at"],
            evidence={"boot_id": p.get("boot_id"), "previous_exit": p.get("previous_exit"),
                      "last_seq_before_boot": p.get("last_seq"), "in_flight_effects": in_flight,
                      "interrupted_calls": p.get("interrupted_calls") or [], "source": "story_journal"})
    inferred_restart = not restarts

    # ------------------------------------------------------------------ event-log entries
    invalidated: dict[int, list[dict[str, Any]]] = {}
    superseded_artifacts: dict[int, dict[str, Any]] = {}
    ingested: dict[int, list[dict[str, Any]]] = {}
    last_external: int | None = None
    prepared: dict[str, dict[str, Any]] = {}
    for e in events:
        if e["event_type"] == "EXTERNAL_EVENT_RECEIVED":
            last_external = e["seq"]
        elif e["event_type"] == "NODE_INVALIDATED":
            invalidated.setdefault(e["payload"].get("cause_seq") or e["causation_seq"] or e["seq"], []).append(e)
        elif e["event_type"] == "ARTIFACT_SUPERSEDED" and last_external is not None:
            superseded_artifacts[last_external] = e["payload"]
        elif e["event_type"] == "ARTIFACT_INGESTED" and last_external is not None:
            ingested.setdefault(last_external, []).append(e["payload"])
        elif e["event_type"] == "SIDE_EFFECT_PREPARED":
            prepared[e["payload"].get("key")] = e
    chain_by_key = {c["correlation_id"]: c for c in trace["chains"]}
    receipt_by_key = {r["consumed_idem_key"]: r for r in receipts if r.get("consumed_idem_key")}
    receipts_by_hitl: dict[str, list[dict[str, Any]]] = {}
    for r in receipts:
        receipts_by_hitl.setdefault(r["hitl_id"], []).append(r)

    for e in events:
        et, p, seq, wall, node = e["event_type"], e["payload"], e["seq"], e["created_at"], e["node_id"]
        if et == "JOB_CREATED":
            spec = p.get("goal_spec") or {}
            add("job", seq, wall, "Job opened", seq=seq, detail=str(job["goal_text"] or spec.get("objective") or ""),
                evidence={"goal_spec": spec})
        elif et == "PLAN_COMPILED":
            add("decision", seq, wall, f"Plan compiled: {len(node_types)} steps", seq=seq,
                detail="The job was planned into a dependency graph of steps; irreversible steps wait for approval.",
                evidence={"steps": [{"node_id": n, "node_type": t} for n, t in node_types.items()]})
        elif et == "EXTERNAL_EVENT_RECEIVED":
            inner = p.get("payload") or {}
            kind = p.get("event_kind")
            sup = superseded_artifacts.get(seq)
            arts = ingested.get(seq, [])
            if kind == "vendor_email":
                vendor = inner.get("vendor_id") or next((a.get("logical_name", "").partition(":")[2] for a in arts
                                                        if ":" in (a.get("logical_name") or "")), "") or "vendor"
                disp = inner.get("disposition")
                title = f"Vendor email from {vendor}" + (f" ({disp})" if disp else "")
            elif kind == "document_uploaded":
                title = f"Documents uploaded ({len(arts) or len(p.get('artifact_ids') or [])})"
            else:
                title = f"Inbound event: {kind}"
            badges = []
            detail = ""
            if sup:
                badges.append("revision")
                detail = f"{sup.get('logical_name')} Rev {sup.get('revision')} supersedes the earlier revision."
            add("inbound", seq, wall, title, seq=seq, detail=detail, badges=badges,
                evidence={"event_kind": kind, "dedupe_key": p.get("dedupe_key"), "actor": e["actor"],
                          "message_id": inner.get("message_id"), "subject": inner.get("subject"),
                          "artifacts": arts or p.get("artifact_ids"), "supersedes": sup})
            inv = invalidated.get(seq)
            if inv:
                add("decision", seq + 0.1, wall, f"Revision invalidated {len(inv)} step(s); they will be recomputed",
                    seq=seq, detail=", ".join(f"{x['node_id']} ({x['payload'].get('prev_status')} -> "
                                              f"{x['payload'].get('node_status')})" for x in inv),
                    evidence={"cause_seq": seq, "invalidated": [{"node_id": x["node_id"], **x["payload"]} for x in inv]})
        elif et == "NODE_WOKEN" and p.get("reason") == "timeout":
            add("timer", seq, wall, f"Deadline passed for {node}", seq=seq, engine_at=p.get("at"),
                detail=f"Waited until {p.get('wake_at')} (engine clock); no matching reply had arrived.",
                evidence={"wait_id": p.get("wait_id"), "wake_at": p.get("wake_at"), "fired_at": p.get("at")})
        elif et == "HITL_OPENED":
            t = tickets.get(p.get("hitl_id")) or {}
            outage = (t.get("title") or "").startswith("Specialist unavailable")
            diff = t.get("proposed_diff") if isinstance(t.get("proposed_diff"), dict) else {}
            ev: dict[str, Any] = {"hitl_id": p.get("hitl_id"), "node_id": node, "trigger_type": p.get("trigger_type"),
                                  "severity": p.get("severity"), "question": t.get("question"),
                                  "options": t.get("options"), "citation_ids": t.get("citation_ids") or [],
                                  "reads": reads.get(node or "", [])}
            if diff:
                for k in ("recommended_vendor", "recommended_rev", "recommended_price_usd", "recommended_total_usd",
                          "cheapest_leveled_vendor", "premium_vs_cheapest_usd", "pct_of_budget_cap", "flags", "verdicts",
                          "owner_adders", "dates", "escalation", "vendor_id", "waited"):
                    if diff.get(k) not in (None, [], {}):
                        ev[k] = diff[k]
                fx = diff.get("effects") or []
                if fx:
                    ev["bound_effects"] = [{k: f.get(k) for k in ("node_id", "connector", "action", "mode", "vendor_id",
                                                                   "to_addrs", "subject", "amount_usd", "request_hash")
                                            if f.get(k) is not None} for f in fx]
            if outage:
                add("outage", seq, wall, t.get("title") or "Specialist unavailable", seq=seq, badges=["outage"],
                    detail="Work that needs this specialist is parked; nothing irreversible runs until it is restored "
                           "and a person approves the retry.", evidence=ev)
            else:
                ask = "approval" if p.get("trigger_type") == "IRREVERSIBLE_ACTION" else "a decision"
                det = t.get("question") or ""
                if diff.get("recommended_vendor"):
                    det = (f"Recommends {diff['recommended_vendor']} Rev {diff.get('recommended_rev')} at "
                           f"{_usd(diff.get('recommended_price_usd'))}. " + det)
                add("decision", seq, wall, f"Agent asked for {ask}: {p.get('title')}", seq=seq, detail=det,
                    evidence=ev, ref=p.get("hitl_id"))
        elif et == "HITL_RESOLVED":
            hid = p.get("hitl_id")
            t = tickets.get(hid) or {}
            status = p.get("status")
            res = p.get("resolution") or {}
            diff = t.get("proposed_diff") if isinstance(t.get("proposed_diff"), dict) else {}
            bound = [{k: f.get(k) for k in ("node_id", "action", "mode", "vendor_id", "amount_usd", "request_hash")
                      if f.get(k) is not None} for f in (diff.get("effects") or [])]
            rc = [{k: r.get(k) for k in ("receipt_id", "effect_node_id", "approver", "minted_at", "expires_at",
                                         "consumed_at", "status", "request_hash", "consumed_idem_key")}
                  for r in receipts_by_hitl.get(hid, [])]
            if status == "SUPERSEDED":
                add("approval", seq, wall, f"Approval request superseded: {t.get('title')}", seq=seq,
                    badges=["superseded"], ref=hid,
                    detail=f"Newer evidence (event #{p.get('cause_seq')}) made this request stale; its decision nonce "
                           "is now invalid and no effect it was bound to can run.",
                    evidence={"hitl_id": hid, "cause_seq": p.get("cause_seq"), "bound_effects": bound})
            else:
                who = res.get("resolved_by") or t.get("resolved_by") or e["actor"]
                opt = res.get("option_id")
                verb = {"approve": "Approved", "reject": "Rejected", "edit": "Edited"}.get(res.get("decision") or "",
                                                                                  str(status or "").capitalize())
                title = str(t.get("title") or "")
                appr_badges = (["expired"] if status == "EXPIRED" else []) + (["delegated"] if "(delegated to" in title else [])
                add("approval", seq, wall, f"{verb} by {who}: {t.get('title')}",
                    seq=seq, ref=hid, badges=appr_badges,
                    detail=(f"Option: {opt}. " if opt else "") + (f"Bound to {len(bound)} effect(s); "
                                                                  f"{len(rc)} single-use receipt(s) minted." if bound else ""),
                    evidence={"hitl_id": hid, "approver": who, "status": status, "decision": res.get("decision"),
                              "option_id": opt, "comment": res.get("comment"), "resolved_at": t.get("resolved_at"),
                              "bound_effects": bound, "receipts": rc})
        elif et == "SIDE_EFFECT_COMMITTED":
            key = p.get("key")
            led = ledger.get(key) or {}
            rc = receipt_by_key.get(key) or {}
            ch = chain_by_key.get(key) or {}
            via = p.get("via")
            ref = p.get("external_ref")
            prov = _provider_match(led, ref, key, mail, erp)
            badges = []
            if via == "reconcile":
                badges.append("reconciled")
            if led.get("mode") == "DRAFT":
                badges.append("draft")
            detail = f"Ledger {led.get('status')} via {via}; provider ref {ref}."
            if via == "reconcile":
                detail = ("After the restart, reconciliation found this effect already delivered under its idempotency "
                          "key and committed the ledger WITHOUT sending it again. " + detail)
            if prov is not None:
                detail += f" Provider rows with this key: {prov['count']}."
            pe = prepared.get(key)
            if pe is not None and any(pe["seq"] < rp < seq for rp in restart_pos):
                add("effect", pe["seq"], pe["created_at"], f"Effect prepared, then the daemon died: {node}",
                    seq=pe["seq"], badges=["in_flight"],
                    detail="The ledger row was PREPARED (intent recorded) before the provider call; the commit never "
                           "happened in this process.",
                    evidence={"idem_key": key, "node_id": node, "ledger_status_at_crash": "PREPARED", **pe["payload"]})
            add("effect", seq, wall, _effect_title(node or "", led.get("action") or "", led.get("mode") or "", ref),
                seq=seq, badges=badges, detail=detail,  # receipt consumed_at is the PREPARE instant, not the commit
                evidence={"idem_key": key, "node_id": node, "connector": led.get("connector"), "action": led.get("action"),
                          "mode": led.get("mode"), "ledger_status": led.get("status"), "via": via,
                          "prepared_at": led.get("prepared_at"), "committed_at": led.get("committed_at"),
                          "external_ref": ref,
                          "receipt": {k: rc.get(k) for k in ("receipt_id", "hitl_id", "approver", "minted_at",
                                                             "consumed_at", "expires_at", "request_hash", "status")}
                          if rc else None,
                          "approval_ticket": ch.get("approval_ticket_id"),
                          "specialist_calls": ch.get("specialist_calls") or [], "provider": prov})
        elif et == "MCP_CALL_INTERRUPTED":
            add("restart", seq, wall,
                f"Specialist call interrupted by a process exit: {p.get('server')}/{p.get('tool')}", seq=seq,
                badges=["crash"] if inferred_restart else [],
                detail=f"Started at event #{p.get('started_seq')} and never returned; the step was re-run after restart.",
                evidence=p)
        elif et in ("NODE_FAILED", "NODE_RETRY_SCHEDULED"):
            add("outage", seq, wall, f"{'Step failed' if et == 'NODE_FAILED' else 'Retry scheduled'}: {node}", seq=seq,
                badges=["outage"], detail=str(p.get("error") or p.get("last_error") or p.get("reason") or ""), evidence=p)
        elif et == "NODE_SUCCEEDED" and (node_types.get(node or "") or "").startswith("decide."):
            add("decision", seq, wall, f"Agent decision computed: {node}", seq=seq,
                detail=f"Read {len(reads.get(node or '', []))} versioned inputs.",
                evidence={"node_id": node, "node_type": node_types.get(node or ""), "reads": reads.get(node or "", [])})
        elif et in ("JOB_SUCCEEDED", "JOB_FAILED", "JOB_CANCELLED"):
            add("job", seq, wall, "Job " + et.removeprefix("JOB_").lower(), seq=seq, evidence=p)

    # inferred restart when there is no journal: a reconcile commit means a process died mid-effect
    if inferred_restart:
        for e in entries:
            if e["kind"] == "effect" and "reconciled" in e["badges"]:
                add("restart", e["pos"] - 0.5, e["wall_at"], "Process restart inferred (no story journal)",
                    badges=["crash"], detail="This effect was committed by reconciliation, which only happens after the "
                                             "process that prepared it died.", evidence={"source": "inferred"})

    # ------------------------------------------------------------------ journal-only entries
    superseded_at = {e["payload"].get("hitl_id"): e["seq"] for e in events
                     if e["event_type"] == "HITL_RESOLVED" and e["payload"].get("status") == "SUPERSEDED"}
    for r in journal:
        p, pos = r["payload"], (r["after_seq"] if r["after_seq"] is not None else 0) + 0.5
        if r["kind"] == "duplicate":
            orig = seq_of.get(p.get("event_seq") or -1)
            add("inbound", pos, r["wall_at"], "Redelivered inbound event ignored as a duplicate", engine_at=r["engine_at"],
                jid=r["id"],
                badges=["duplicate"],
                detail=(f"Same dedupe key as event #{p.get('event_seq')}"
                        + (f" ({orig['created_at']})" if orig else "") + "; the event log did not change."),
                evidence={**p, "event_log_max_seq_at_receipt": r["after_seq"]})
        elif r["kind"] == "approval_refused":
            stale = p.get("code") == "STALE_NONCE"
            add("approval", pos, r["wall_at"],
                f"{'Stale approval refused' if stale else 'Approval refused'}: {p.get('title')}", engine_at=r["engine_at"],
                jid=r["id"],
                badges=["stale_refused"] if stale else ["refused"],
                detail=(f"{p.get('code')}: {str(p.get('message') or '').rstrip('.')}."
                        + (f" The request was superseded at event #{superseded_at[p['hitl_id']]}."
                           if p.get("hitl_id") in superseded_at else "") + " Nothing was dispatched."),
                evidence=p, ref=p.get("hitl_id"))

    # ------------------------------------------------------------------ model calls and errored specialist calls
    for s in spans:
        tokens = (s.get("input_tokens") or 0) + (s.get("output_tokens") or 0)
        if s.get("model") or tokens:
            add("model", pos_of_wall(_wall_from_span(s.get("started_at"))), s.get("started_at"),
                f"Model call: {s.get('name')} ({s.get('model') or 'unknown model'})",
                detail=(f"{s.get('input_tokens') or 0} in / {s.get('output_tokens') or 0} out tokens; "
                        + (f"USD {s['cost_usd']:.4f}" if s.get("cost_usd") is not None else "cost not recorded")),
                evidence={k: s.get(k) for k in ("span_id", "node_id", "model", "effort", "input_tokens", "output_tokens",
                                                "cache_read_tokens", "cache_write_tokens", "cost_usd", "duration_ms",
                                                "status")})
        elif s.get("span_kind") == "MCP_CALL" and s.get("status") == "ERROR":
            add("outage", pos_of_wall(_wall_from_span(s.get("started_at"))), s.get("started_at"),
                f"Specialist call failed: {s.get('name')}", badges=["outage"],
                evidence={k: s.get(k) for k in ("span_id", "node_id", "name", "status", "duration_ms", "attrs")})

    # ------------------------------------------------------------------ order, simulated time, days
    entries.sort(key=lambda e: (e["pos"], e["jid"], e["n"]))  # journal rows at one position keep journal order
    start_wall = _pt(events[0]["created_at"]) if events else None
    off0 = anchors.offset(events[0]["seq"]) if events else None
    start_sim = start_wall + timedelta(seconds=off0[0]) if (start_wall and off0) else start_wall
    for i, e in enumerate(entries):
        e["id"] = f"s{i:04d}"
        if e["engine_at"]:
            sim, basis = _pt(e["engine_at"]), "engine"
        else:
            w = _pt(e["wall_at"])
            off = anchors.offset(e["pos"])
            sim, basis = ((w + timedelta(seconds=off[0]), "derived") if (w and off) else (w, "recorded"))
        e["sim_at"] = iso(sim) if sim else None
        e["clock_basis"] = basis
        e["sim_day"] = max(0, int((sim - start_sim).total_seconds() // 86400)) if (sim and start_sim) else 0
        e["badge_labels"] = [BADGES.get(b, b) for b in e["badges"]]
        for k in ("pos", "jid", "n"):
            del e[k]
    days: list[dict[str, Any]] = []
    for e in entries:
        if not days or days[-1]["day"] != e["sim_day"]:
            days.append({"day": e["sim_day"], "date": (e["sim_at"] or "")[:10], "count": 0})
        days[-1]["count"] += 1
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
        for b in e["badges"]:
            counts[f"badge:{b}"] = counts.get(f"badge:{b}", 0) + 1
    return {
        "job_id": job_id, "goal_text": job["goal_text"], "status": job["status"], "created_at": job["created_at"],
        "kinds": list(KINDS), "badges": BADGES, "counts": counts, "days": days, "entries": entries,
        "cost": cost["total"], "trace_counts": trace["counts"],
        "sources": {"harness_db": "read-only", "story_journal": journal_state,
                    "mail_db": "read-only" if mail is not None else "not provided",
                    "erp_db": "read-only" if erp is not None else "not provided"},
        "clock_note": ("sim_at is the job's simulated (engine) clock: 'engine' = recorded on it, 'derived' = recorded "
                       "wall time plus the engine-clock offset of the nearest earlier anchor, 'recorded' = wall time "
                       "(no anchor). Day 0 is the day the job opened."),
    }


def _wall_from_span(v: str | None) -> str | None:
    d = _pt(v)
    return _wall_iso(d) if d else v


def _provider_rows(path: str | Path | None, table: str) -> list[dict[str, Any]] | None:
    if not path or not Path(path).exists():
        return None
    c = _ro(path)
    try:
        return [dict(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608 - fixed table names
    except sqlite3.Error:
        return []
    finally:
        c.close()


def _provider_match(led: dict[str, Any], ref: str | None, key: str | None, mail: list[dict[str, Any]] | None,
                    erp: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    rows = mail if led.get("connector") == "email" else erp
    if rows is None:
        return None
    id_col = "message_id" if led.get("connector") == "email" else "po_number"
    hit = [r for r in rows if (ref and r.get(id_col) == ref) or (key and r.get("idempotency_key") == key)]
    keep = ("message_id", "direction", "to_addrs", "subject", "created_at") if id_col == "message_id" else (
        "po_number", "vendor_id", "amount_usd", "status", "created_at")
    return {"table": "mail_messages" if id_col == "message_id" else "purchase_orders", "count": len(hit),
            "rows": [{k: r.get(k) for k in keep} for r in hit]}


# ===================================================================================================== static HTML
_KIND_STYLE = {  # (label, colour, glyph)
    "job": ("Job", "#4966b1", "◆"), "inbound": ("Inbound", "#327158", "✉"), "decision": ("Agent decision", "#6b4fa3", "◇"),
    "approval": ("Approval", "#926424", "✓"), "effect": ("Irreversible effect", "#242728", "➤"),
    "restart": ("Crash / restart", "#b34446", "↻"), "outage": ("Outage", "#b34446", "⚠"),
    "timer": ("Clock", "#747981", "◷"), "model": ("Model call", "#4966b1", "∑"),
}
_HOT = {"crash", "reconciled", "stale_refused", "duplicate"}


def render_html(story: dict[str, Any]) -> str:
    """One self-contained HTML page (inline CSS + a few lines of inline script for the type filter; no network)."""
    esc = html.escape
    cost = story.get("cost") or {}
    by_day: dict[int, list[dict[str, Any]]] = {}
    for e in story["entries"]:
        by_day.setdefault(e["sim_day"], []).append(e)
    out = ["<!doctype html><html lang='en'><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width, initial-scale=1'>",
           f"<title>Job story {esc(story['job_id'])}</title><style>{_CSS}</style></head><body><main>",
           f"<header><p class='eyebrow'>Amber job story</p><h1>{esc(story.get('goal_text') or story['job_id'])}</h1>",
           f"<p class='meta'>{esc(story['job_id'])} · status <b>{esc(str(story['status']))}</b> · "
           f"{len(story['entries'])} entries over {len(story['days'])} simulated day(s) · model cost: "
           f"<b>{esc(str(cost.get('status')))}</b>"
           + (f" USD {cost['cost_usd']:.4f}" if isinstance(cost.get("cost_usd"), int | float) and cost.get("status") != "UNAVAILABLE" else "")
           + (f" ({esc(str(cost.get('reason')))})" if cost.get("reason") else "") + "</p>",
           "<div class='hot'>"]
    for b in ("crash", "reconciled", "stale_refused", "duplicate"):
        out.append(f"<span class='badge b-{b}'>{esc(BADGES[b])} × {story['counts'].get('badge:' + b, 0)}</span>")
    out.append("</div><fieldset class='filters'><legend>Show</legend>")
    for k in story["kinds"]:
        n = story["counts"].get(k, 0)
        if n:
            label, colour, glyph = _KIND_STYLE[k]
            out.append(f"<label><input type='checkbox' checked data-kind='{k}'><span class='dot' style='--c:{colour}'>"
                       f"{glyph}</span>{esc(label)} ({n})</label>")
    out.append("</fieldset></header>")
    for day, items in by_day.items():
        date = items[0]["sim_at"][:10] if items[0].get("sim_at") else ""
        out.append(f"<section class='day'><h2>Day {day} <small>{esc(date)} (simulated clock)</small></h2><ol>")
        for e in items:
            label, colour, glyph = _KIND_STYLE[e["kind"]]
            badges = "".join(f"<span class='badge b-{esc(b)}{' hot' if b in _HOT else ''}'>{esc(BADGES.get(b, b))}</span>"
                             for b in e["badges"])
            when = (e.get("sim_at") or "")[11:19]
            out.append(
                f"<li class='entry k-{e['kind']}' data-kind='{e['kind']}' style='--c:{colour}'>"
                f"<span class='icon' aria-hidden='true'>{glyph}</span><div class='body'>"
                f"<div class='line'><span class='kind'>{esc(label)}</span><time title='{esc(e['clock_basis'])} clock'>"
                f"{esc(when)} · {esc(e['clock_basis'])}</time>{(' · #' + str(e['seq'])) if e.get('seq') else ''}</div>"
                f"<h3>{esc(e['title'])}</h3>{badges and f'<div class=badges>{badges}</div>'}"
                + (f"<p>{esc(e['detail'])}</p>" if e.get("detail") else "")
                + (f"<details><summary>Evidence</summary><pre>{esc(json.dumps(e['evidence'], indent=2, default=str))}"
                   f"</pre></details>" if e.get("evidence") else "")
                + "</div></li>")
        out.append("</ol></section>")
    out.append(f"<footer><p>{esc(story['clock_note'])}</p><p>Sources: "
               + esc(", ".join(f"{k}={v}" for k, v in story["sources"].items())) + "</p></footer>")
    out.append("</main><script>for(const b of document.querySelectorAll('fieldset input')){b.addEventListener('change',()=>"
               "{for(const li of document.querySelectorAll('li.entry[data-kind=\"'+b.dataset.kind+'\"]'))li.hidden=!b.checked;"
               "for(const s of document.querySelectorAll('section.day'))s.hidden=!s.querySelector('li.entry:not([hidden])');"
               "})}</script></body></html>")
    return "\n".join(out)


_CSS = """
:root{--text:#242728;--text-2:#5c6066;--edge:#dddfe2;--recess:#f7f7f5;--font:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;--mono:ui-monospace,SFMono-Regular,Consolas,monospace}
*{box-sizing:border-box}body{margin:0;background:#fafafa;color:var(--text);font:14px/1.5 var(--font)}
main{max-width:980px;margin:0 auto;padding:32px 24px 64px}
.eyebrow{margin:0;color:#926424;font-weight:600;text-transform:uppercase;letter-spacing:.06em;font-size:12px}
h1{font-size:22px;margin:4px 0 6px}.meta{color:var(--text-2);margin:0 0 12px}
.hot{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.filters{border:1px solid var(--edge);border-radius:10px;background:#fff;display:flex;flex-wrap:wrap;gap:6px 16px;padding:8px 12px}
.filters legend{font-size:12px;color:var(--text-2);padding:0 4px}.filters label{display:flex;align-items:center;gap:6px}
.dot{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:50%;background:var(--c);color:#fff;font-size:11px}
.day h2{font-size:15px;margin:28px 0 8px;padding:6px 0;border-bottom:1px solid var(--edge);position:sticky;top:0;z-index:2;background:#fafafa}
.day h2 small{color:var(--text-2);font-weight:400}
ol{list-style:none;margin:0;padding:0 0 0 14px;border-left:2px solid var(--edge)}
.entry{position:relative;display:flex;gap:12px;padding:8px 0 8px 14px}
.icon{position:absolute;left:-26px;top:10px;width:22px;height:22px;border-radius:50%;background:var(--c);color:#fff;display:grid;place-items:center;font-size:12px;box-shadow:0 0 0 3px #fafafa}
.body{flex:1;background:#fff;border:1px solid var(--edge);border-left:3px solid var(--c);border-radius:8px;padding:8px 12px}
.line{display:flex;gap:8px;font-size:12px;color:var(--text-2)}.kind{font-weight:600;color:var(--c)}
h3{font-size:14px;margin:2px 0}p{margin:4px 0;color:var(--text-2)}
.badges{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0}
.badge{font-size:11px;font-weight:600;border-radius:999px;padding:1px 8px;border:1px solid var(--edge);background:var(--recess)}
.b-crash{background:#fbeaea;border-color:#e6b9ba;color:#8f2c2e}.b-reconciled{background:#e8f3ee;border-color:#b5d6c6;color:#245a44}
.b-stale_refused{background:#fbf1e3;border-color:#e5cb9f;color:#6d4813}.b-duplicate{background:#eef1f8;border-color:#c2cbe3;color:#34508f}
.b-draft{background:#242728;color:#fff;border-color:#242728}.b-superseded,.b-in_flight,.b-outage,.b-revision{background:#f3f3f1}
details summary{font-size:12px;color:#4966b1}pre{font:11px/1.45 var(--mono);background:var(--recess);border-radius:6px;padding:8px;overflow:auto;max-height:360px;white-space:pre-wrap;word-break:break-word}
footer{margin-top:32px;font-size:12px;color:var(--text-2)}
"""
