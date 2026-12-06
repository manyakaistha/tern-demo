"""#25 / R1-M3: the days-long proof (Challenge 1.3), deterministic, on the sandbox stack.

The REAL ``procure_package`` template (quote waits with deadlines, reminder approval gate, escalation, award approval,
PO draft, dispatch gate + receipts) runs in a worker PROCESS (``r1_days_scenario.py``) against SandboxMail, a sandbox ERP
file and a ``FileClock`` this test advances. Specialists are stubs (the real ones are covered by the wave-2 e2e).

  day 0  context + RFQs approved: 2 RFQ sends, 2 quote waits OPEN with wake_at = T0+3d
  day 1  V-A quotes Rev A
  day 3  V-B silent: wait TIMED_OUT -> ONE reminder approval ticket (rendered effect) -> approved -> exactly 1 reminder
  day 5  V-B still silent -> exactly ONE escalation ticket, 0 extra sends
  day 5.5 escalation acknowledged, V-B's late quote arrives
  day 6  V-A Rev B arrives: the expected dirty set (and only it) re-runs, the old award ticket is SUPERSEDED
         ERP outage: park (breaker ticket) -> kill -9 at that quiescent boundary -> restart -> recover -> PO DRAFT
  also   approve -> outage > receipt TTL -> recovery -> a FRESH re-rendered approval -> exactly one PO (owner directive)
  unit   TIMED_OUT never reaches quote parsing; a quote at the deadline beats the timeout

Sends are counted by (connector, action, vendor, phase), never by idempotency key.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill
from amber_harness.clock import FileClock, SimClock, advance_clock_file, iso, parse_iso
from amber_harness.engine import Engine
from amber_harness.events import fold, projection_snapshot, state_hash
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.proof_export import build_proof, write_proof
from amber_harness.store import HarnessStore

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from r1_days_scenario import PARSE_LOG, context_event, quote_event  # noqa: E402
from sqlite_after_kill import connect_ro, retry_locked  # noqa: E402

WORKER = HERE / "r1_days_scenario.py"
T0 = "2026-12-01T09:00:00.000000Z"


# ---- driver ------------------------------------------------------------------------------------------------------
def set_clock(d: Path, when: str) -> None:
    (d / "clock.json").write_text(json.dumps({"now": when}))


def at(days: float = 0, hours: float = 0) -> str:
    return iso(parse_iso(T0) + timedelta(days=days, hours=hours))


def _env(extra: dict[str, str] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AMBER_")}
    return {**env, **(extra or {})}


def worker(d: Path, actions: list[dict] | None = None, *, no_run: bool = False, env: dict[str, str] | None = None) -> dict:
    cmd = [sys.executable, str(WORKER), "--dir", str(d)]
    if actions:
        (d / "actions.json").write_text(json.dumps(actions))
        cmd += ["--actions", str(d / "actions.json")]
    if no_run:
        cmd.append("--no-run")
    r = subprocess.run(cmd, capture_output=True, text=True, env=_env(env), timeout=180)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(next(ln for ln in r.stdout.splitlines() if ln.startswith("DONE ")).removeprefix("DONE "))


def worker_then_kill9(d: Path, actions: list[dict], *, no_run: bool = False, env: dict[str, str] | None = None) -> dict:
    """Run to a quiescent boundary, then kill -9 the process (no finally, no atexit)."""
    (d / "actions.json").write_text(json.dumps(actions))
    cmd = [sys.executable, str(WORKER), "--dir", str(d), "--actions", str(d / "actions.json"), "--hold"]
    if no_run:
        cmd.append("--no-run")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(env))
    try:
        line = p.stdout.readline()
        assert line.startswith("READY "), (line, p.poll())
        hard_kill(p.pid)
        assert p.wait(20) == HARD_KILL_RETURNCODE
        return json.loads(line.removeprefix("READY "))
    finally:
        if p.poll() is None:
            hard_kill(p.pid)
        p.stdout.close()
        p.stderr.close()


def ro(d: Path, name: str) -> sqlite3.Connection:
    return connect_ro(d / name)  # rides out a just-killed writer's WAL lock on Windows (evals/sqlite_after_kill.py)


def q(d: Path, db: str, sql: str, *args) -> list[tuple]:
    def _read() -> list[tuple]:
        c = ro(d, db)
        try:
            return [tuple(r) for r in c.execute(sql, args)]
        finally:
            c.close()
    return retry_locked(_read)


def mail(d: Path) -> list[tuple]:
    return q(d, "mail.db", "SELECT to_addrs, subject FROM mail_messages WHERE direction='OUTBOUND' ORDER BY rowid")


def open_titles(d: Path) -> list[str]:
    return [r[0] for r in q(d, "harness.db", "SELECT title FROM hitl_requests WHERE status='OPEN' ORDER BY created_at, hitl_id")]


def started(d: Path) -> Counter:
    return Counter(r[0] for r in q(d, "harness.db", "SELECT node_id FROM event_log WHERE event_type='NODE_STARTED'"))


def day0(d: Path) -> str:
    set_clock(d, T0)
    s = worker(d, [{"op": "event", "event": context_event()}, {"op": "run"}, {"op": "approve", "title": "Approve RFQs"}])
    return s["job_id"]


# ---- the scenario ------------------------------------------------------------------------------------------------
@pytest.mark.chaos
def test_days_scenario_reminder_escalation_rev_b_outage_kill9_restart(tmp_path):
    d = tmp_path
    # DAY 0: RFQs
    job = day0(d)
    assert [r[1] for r in mail(d)] == ["RFQ: Alpha 480V main switchgear package"] * 2
    assert sorted(r[0] for r in q(d, "harness.db", "SELECT node_id, status FROM waits WHERE node_id LIKE 'await_quote:%'")
                  ) == ["await_quote:V-A", "await_quote:V-B"]
    assert q(d, "harness.db", "SELECT DISTINCT status, wake_at FROM waits WHERE node_id LIKE 'await_quote:%'") == [
        ("OPEN", at(days=3))]

    # DAY 1: V-A quotes Rev A
    set_clock(d, at(days=1))
    worker(d, [{"op": "event", "event": quote_event("V-A", 100_000)}])
    assert q(d, "harness.db", "SELECT status FROM dag_nodes WHERE node_id IN ('quote:V-A','schedule_risk:V-A','remind_gate:V-A')"
             " ORDER BY node_id") == [("SUCCEEDED",)] * 3  # V-A needs no reminder: its gate was skipped, not asked
    assert open_titles(d) == []

    # DAY 3: V-B silent -> a reminder approval ticket carrying the rendered effect; nothing is sent before approval
    set_clock(d, at(days=3))
    s = worker(d)
    assert s["open_titles"] == ["Approve reminder to V-B"] and len(mail(d)) == 2
    assert q(d, "harness.db", "SELECT status FROM waits WHERE node_id='await_quote:V-B'") == [("TIMED_OUT",)]
    [(diff,)] = q(d, "harness.db", "SELECT proposed_diff FROM hitl_requests WHERE title='Approve reminder to V-B'")
    [eff] = json.loads(diff)["effects"]
    assert (eff["node_id"], eff["to_addrs"], eff["phase"], eff["mode"]) == ("remind:V-B", ["bids@v-b.example"], "reminder", "COMMIT")
    assert eff["subject"].startswith("Reminder:") and eff["request_hash"]
    worker(d)  # ticking again opens nothing new and sends nothing
    assert len(q(d, "harness.db", "SELECT 1 FROM hitl_requests WHERE title='Approve reminder to V-B'")) == 1 and len(mail(d)) == 2
    worker(d, [{"op": "approve", "title": "Approve reminder to V-B"}])
    sent = mail(d)
    assert len(sent) == 3 and [r for r in sent if "v-b" in r[0] and r[1].startswith("Reminder:")] == [sent[2]]
    assert q(d, "harness.db", "SELECT status, wake_at FROM waits WHERE node_id='await_quote_2:V-B'") == [("OPEN", at(days=5))]

    # DAY 5: still silent -> exactly one escalation ticket, nothing sent
    set_clock(d, at(days=5))
    s = worker(d)
    assert s["open_titles"] == ["Vendor silent: V-B has not quoted after a reminder"] and len(mail(d)) == 3
    worker(d)
    assert len(q(d, "harness.db", "SELECT 1 FROM hitl_requests WHERE title LIKE 'Vendor silent:%'")) == 1 and len(mail(d)) == 3
    assert q(d, "harness.db", "SELECT status FROM dag_nodes WHERE node_id IN ('quote:V-B','await_quote_final:V-B') ORDER BY node_id"
             ) == [("WAITING",), ("PENDING",)]  # the timeout never became a quote evaluation

    # DAY 5.5: escalation acknowledged, V-B's LATE quote arrives -> award ticket for the cheaper V-A Rev A
    set_clock(d, at(days=5, hours=12))
    worker(d, [{"op": "approve", "title": "Vendor silent", "option_id": "keep_waiting"},
               {"op": "event", "event": quote_event("V-B", 110_000)}])
    assert open_titles(d) == ["Approve V-A Rev A"]

    # DAY 6: V-A sends Rev B -> exactly the expected dirty set re-runs; untouched nodes do not
    before = started(d)
    set_clock(d, at(days=6))
    worker(d, [{"op": "event", "event": quote_event("V-A", 90_000, "B")}])
    rerun = {n: c - before[n] for n, c in started(d).items() if c != before[n]}
    assert rerun == {"quote:V-A": 1, "schedule_risk:V-A": 1, "level_bids": 1, "recommend": 1, "hitl_award": 1}, rerun
    assert open_titles(d) == ["Approve V-A Rev B"]
    assert sorted(q(d, "harness.db", "SELECT status FROM hitl_requests WHERE title LIKE 'Approve V-A Rev%'")) == [
        ("OPEN",), ("SUPERSEDED",)]
    assert len(mail(d)) == 3

    # ERP outage: approve the award, the PO send hits the dead ERP -> breaker ticket parks the job; kill -9 right there
    (d / "erp_down").write_text("down")
    parked = worker_then_kill9(d, [{"op": "approve", "title": "Approve V-A Rev B"}, {"op": "run"}])
    assert parked["status"] == "WAITING_HUMAN" and parked["open_titles"] == ["Specialist unavailable: mcp-erp"]
    assert q(d, "erp.db", "SELECT COUNT(*) FROM purchase_orders") == [(0,)] and len(mail(d)) == 3
    h = ro(d, "harness.db")
    events = [(r[0], r[1]) for r in h.execute("SELECT seq, payload FROM event_log WHERE job_id=? ORDER BY seq", (job,))]
    assert state_hash(fold(events)) == state_hash(projection_snapshot(h, job))  # replayed projection == stored projection
    h.close()

    # RESTART after the outage cleared: the job continues, one DRAFT PO, job closed WITH HANDOFF
    (d / "erp_down").unlink()
    set_clock(d, at(days=6, hours=1))
    done = worker(d, [{"op": "approve", "title": "Specialist unavailable"}, {"op": "run"}])
    assert done["status"] == "SUCCEEDED" and done["outcome"] == "COMPLETED_WITH_HANDOFF" and done["reclaimed"] == []
    assert q(d, "erp.db", "SELECT vendor_id, amount_usd, status FROM purchase_orders") == [("V-A", 90_000, "DRAFT")]
    assert len(mail(d)) == 3

    # enumerated reclaim / retry events: a kill at a quiescent boundary reclaims nothing and schedules no retry
    assert q(d, "harness.db", "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_RETRY_SCHEDULED'") == [(0,)]
    assert q(d, "harness.db", "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_READY'"
             " AND json_extract(payload,'$.reclaimed_from') IS NOT NULL") == [(0,)]
    # every quote evaluation had a real quote behind it (TIMED_OUT never reached the parser)
    parsed = [json.loads(ln) for ln in (d / PARSE_LOG).read_text().splitlines()]
    assert sorted((p["vendor"], p["rev"]) for p in parsed) == [("V-A", "A"), ("V-A", "B"), ("V-B", "A")]

    # PROOF EXPORT: exact logical sends (by action+vendor+phase, not key), provider deltas, the full chain
    proof = build_proof(d / "harness.db", job, mail_db=d / "mail.db", erp_db=d / "erp.db")
    j, m = write_proof(proof, d / "proof")
    assert j.exists() and m.exists() and json.loads(j.read_text())["job_id"] == job
    assert proof["logical_sends"] == [
        {"connector": "email", "action": "send_email", "vendor": "V-A", "phase": "rfq", "count": 1},
        {"connector": "email", "action": "send_email", "vendor": "V-B", "phase": "reminder", "count": 1},
        {"connector": "email", "action": "send_email", "vendor": "V-B", "phase": "rfq", "count": 1},
        {"connector": "erp", "action": "create_po_draft", "vendor": None, "phase": "po_draft", "count": 1}]
    assert proof["checks"] == {
        "repeated_logical_sends": 0, "committed_effects_without_consumed_receipt": 0,
        "committed_effects_without_provider_row": 0, "provider_rows_without_ledger_row": 0,
        "receipts_minted": 4, "receipts_consumed": 4, "approvals_reopened_after_receipt_expiry": 0}
    assert proof["provider_deltas"]["mail_messages"]["outbound"] == 3
    assert [p["status"] for p in proof["provider_deltas"]["purchase_orders"]["rows"]] == ["DRAFT"]
    assert proof["outcome"] == "COMPLETED_WITH_HANDOFF" and proof["outcomes"]["handed_off"]
    chain = next(c for c in proof["chains"] if c["effect"]["node_id"] == "remind:V-B")
    assert chain["approval"]["title"] == "Approve reminder to V-B" and chain["approval"]["resolved_by"] == "script:days-driver"
    assert chain["receipt"]["status"] == "CONSUMED" and chain["provider_row"]["subject"].startswith("Reminder:")
    assert chain["evidence"]["reads"] and chain["evidence"]["approval_node"] == "remind_gate:V-B"
    kinds = {e["event_type"] for e in proof["timeline"]}
    assert {"SIDE_EFFECT_COMMITTED", "NODE_WOKEN", "HITL_RESOLVED", "NODE_INVALIDATED"} <= kinds
    wake = [e for e in proof["timeline"] if e["event_type"] == "NODE_WOKEN" and e["payload"].get("reason") == "timeout"]
    assert sorted((e["node_id"], e["payload"]["at"]) for e in wake) == [
        ("await_quote:V-B", at(days=3)), ("await_quote_2:V-B", at(days=5))]
    assert "Approve reminder to V-B" in m.read_text() and "COMPLETED_WITH_HANDOFF" in m.read_text()


@pytest.mark.chaos
@pytest.mark.parametrize("ttl_hours, outage_hours", [(None, 30), ("2", 3)])
def test_expired_receipt_reopens_a_fresh_approval_and_sends_exactly_once(tmp_path, ttl_hours, outage_hours):
    """Owner directive: approve -> outage longer than the receipt TTL -> recovery -> a FRESH approval -> exactly one send.
    The TTL is configurable (AMBER_RECEIPT_TTL_HOURS; default 24h); an expired receipt never fails or skips the send."""
    d = tmp_path
    env = {"AMBER_RECEIPT_TTL_HOURS": ttl_hours} if ttl_hours else None
    ttl = float(ttl_hours or 24)
    day0(d)
    set_clock(d, at(days=1))
    worker(d, [{"op": "event", "event": quote_event("V-A", 100_000)}, {"op": "event", "event": quote_event("V-B", 110_000)}])
    assert open_titles(d) == ["Approve V-A Rev A"]
    # approve, then the whole system goes down (kill -9) before the PO send claims its receipt
    worker_then_kill9(d, [{"op": "approve", "title": "Approve V-A Rev A"}], no_run=True, env=env)
    [(minted, expires)] = q(d, "harness.db", "SELECT minted_at, expires_at FROM dispatch_receipts WHERE effect_node_id='po_draft'")
    assert parse_iso(expires) - parse_iso(minted) == timedelta(hours=ttl)
    assert q(d, "erp.db", "SELECT COUNT(*) FROM purchase_orders") == [(0,)]

    set_clock(d, iso(parse_iso(at(days=1)) + timedelta(hours=outage_hours)))  # recovery, past the TTL
    s = worker(d, env=env)
    # not FAILED, not silently skipped, nothing sent: a re-rendered approval ticket is OPEN
    assert s["status"] != "FAILED" and s["open_titles"] == ["Approve V-A Rev A"], s  # (STALE po_draft derives RUNNING)
    assert q(d, "harness.db", "SELECT status FROM hitl_requests WHERE node_id='hitl_award' ORDER BY created_at, hitl_id"
             ) in ([("APPROVED",), ("OPEN",)], [("OPEN",), ("APPROVED",)])
    assert q(d, "harness.db", "SELECT COUNT(*) FROM dag_nodes WHERE status='FAILED'") == [(0,)]
    assert q(d, "erp.db", "SELECT COUNT(*) FROM purchase_orders") == [(0,)]
    assert q(d, "harness.db", "SELECT COUNT(*) FROM idempotency_ledger WHERE node_id='po_draft'") == [(0,)]
    assert q(d, "harness.db", "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_INVALIDATED'"
             " AND json_extract(payload,'$.reason')='receipt_expired'") == [(2,)]
    [(effects,)] = q(d, "harness.db", "SELECT proposed_diff FROM hitl_requests WHERE status='OPEN'")
    assert [e["node_id"] for e in json.loads(effects)["effects"]] == ["po_draft"]  # re-rendered with the current effect

    done = worker(d, [{"op": "approve", "title": "Approve V-A Rev A"}, {"op": "run"}], env=env)
    assert done["status"] == "SUCCEEDED" and done["outcome"] == "COMPLETED_WITH_HANDOFF"
    assert q(d, "erp.db", "SELECT vendor_id, amount_usd, status FROM purchase_orders") == [("V-A", 100_000, "DRAFT")]
    assert q(d, "harness.db", "SELECT status, COUNT(*) FROM dispatch_receipts WHERE effect_node_id='po_draft' GROUP BY status"
             ) == [("ACTIVE", 1), ("CONSUMED", 1)]  # the expired receipt was never used
    assert q(d, "harness.db", "SELECT COUNT(*) FROM idempotency_ledger WHERE node_id='po_draft' AND status='COMMITTED'") == [(1,)]
    assert len(mail(d)) == 2
    proof = build_proof(d / "harness.db", s["job_id"], mail_db=d / "mail.db", erp_db=d / "erp.db")
    assert proof["checks"]["repeated_logical_sends"] == 0 and proof["checks"]["approvals_reopened_after_receipt_expiry"] == 2


# ---- units: in-process, SimClock -----------------------------------------------------------------------------------
class CountingParse:
    node_type, version, side_effecting = "t.parse", "0.1.0", False

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run(self, ctx, params):
        await ctx.inputs()
        self.calls.append(ctx.node_id)
        return {"parsed": True}


WHERE = {"event_kind": "vendor_email", "kind": "vendor_response", "vendor_id": "V-A"}
CHAIN = {
    "nodes": [{"id": "w1", "type": "wait.event", "params": {"where": WHERE, "timeout_after": {"days": 1}}},
              {"id": "w2", "type": "wait.event", "params": {"where": WHERE, "timeout_after": {"days": 1}}},
              {"id": "final", "type": "quote.escalate_wait", "params": {"await": "w2", "vendor_id": "V-A", "where": WHERE}},
              {"id": "parse", "type": "t.parse"}],
    "edges": [["w1", "w2"], ["w2", "final"], ["final", "parse"]]}


async def _engine(tmp_path, parse):
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, "t.parse": parse}, clock=SimClock(T0),
                 retry_base_seconds=0.01)
    await eng.start()
    jid, _ = await eng.create_job(goal_text="g", client_request_id="r", goal_spec={"job_type": "generic", "objective": "g"})
    await eng.submit_plan(jid, CHAIN)
    return eng, jid


def status(eng, jid, node):
    return eng.store.read(lambda c: c.execute("SELECT status FROM dag_nodes WHERE job_id=? AND node_id=?", (jid, node)).fetchone()[0])


def test_timed_out_never_reaches_quote_parsing(tmp_path):
    async def main():
        parse = CountingParse()
        eng, jid = await _engine(tmp_path, parse)
        try:
            await eng.run_until_quiescent()
            eng.clock.advance(days=1)
            await eng.run_until_quiescent()  # w1 TIMED_OUT -> w2 opens
            eng.clock.advance(days=1)
            await eng.run_until_quiescent()  # w2 TIMED_OUT -> one escalation ticket
            st = await eng.job_state(jid)
            assert [t["title"] for t in st["open_hitl"]] == ["Vendor silent: V-A has not quoted after a reminder"]
            assert parse.calls == [] and await status(eng, jid, "parse") == "PENDING"
            t = st["open_hitl"][0]
            await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                                   option_id="keep_waiting", resolved_by="script:t")
            await eng.run_until_quiescent()
            eng.clock.advance(days=30)  # no deadline on the final wait: silence never becomes a parse
            await eng.run_until_quiescent()
            assert parse.calls == [] and await status(eng, jid, "final") == "WAITING"
            await eng.submit_external_event(job_id=jid, event_kind="vendor_email", dedupe_key="e1",
                                            payload={"vendor_id": "V-A", "kind": "vendor_response"})
            await eng.run_until_quiescent()
            assert parse.calls == ["parse"] and (await eng.job_state(jid))["status"] == "SUCCEEDED"
        finally:
            await eng.close()
    asyncio.run(main())


def test_quote_at_the_deadline_wins_over_the_timeout(tmp_path):
    async def main():
        parse = CountingParse()
        eng, jid = await _engine(tmp_path, parse)
        try:
            await eng.run_until_quiescent()
            eng.clock.advance(days=1)  # exactly the deadline; the scheduler has not ticked yet
            await eng.submit_external_event(job_id=jid, event_kind="vendor_email", dedupe_key="e1",
                                            payload={"vendor_id": "V-A", "kind": "vendor_response"})
            await eng.run_until_quiescent()
            assert await eng.store.read(lambda c: c.execute("SELECT status FROM waits WHERE node_id='w1'").fetchone()[0]) == "SATISFIED"
            assert await eng.store.read(lambda c: c.execute(
                "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_WOKEN' AND json_extract(payload,'$.reason')='timeout'"
                " AND node_id='w1'").fetchone()[0]) == 0
            assert parse.calls == ["parse"]  # w2/final fast-forward: the quote is already in the log
        finally:
            await eng.close()
    asyncio.run(main())
