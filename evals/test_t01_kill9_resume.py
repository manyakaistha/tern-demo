"""T-01 (Day-2 fallback gate, part 1): real SIGKILL at both ledger crash windows.

The real engine (scheduler + ledger + single-owner store) runs in a subprocess (`amber-worker`)
against a SEPARATE mail.db (provider-side UNIQUE(idempotency_key)). It SIGKILLs itself exactly
inside a ledger window of rfq_send:V-B; the identical command is then re-run (= resume).

Pass predicate:
  * first run dies with -SIGKILL; resume exits 0 with job SUCCEEDED; a 3rd run changes nothing
  * mail.db: exactly 1 outbound message per vendor (4 total) -> exactly one side effect each
  * ledger: 4 COMMITTED; V-B committed via reconcile (after_send) or via a single act (after_prepare)
  * every node that SUCCEEDED before the crash was started exactly once (no repeated completed work)
  * fold(event_log) == projection tables (state_hash) and final node statuses == an uninterrupted run
  * R-28: the sends go through a real approval (one receipt per send, consumed exactly once, joined both ways to the
    ledger and to mail.db); the same plan WITHOUT the approval is refused: 0 mail rows, 0 ledger rows, 0 receipts
"""
from __future__ import annotations

import json
import os
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from amber_harness import core
from amber_harness.events import fold, projection_snapshot, state_hash

VENDORS = ["V-A", "V-B", "V-C", "V-D"]
SENDS = [{"id": f"rfq_send:{v}", "type": "email.send",
          "params": {"to_addrs": [f"bids@{v.lower()}.example"], "subject": f"RFQ SWG-480V-DC02 ({v})",
                     "body_text": "Please quote per Spec 26 23 00.", "action": "send_rfq"}} for v in VENDORS]
PLAN = {
    "nodes": [{"id": "load_context", "type": "derive"}, {"id": "rfq_build", "type": "derive"},
              {"id": "hitl_rfq", "type": "hitl.approval", "params": {"title": "Approve the 4 RFQs"}}]
    + SENDS + [{"id": "rfq_dispatched", "type": "derive"}],
    "edges": [["load_context", "rfq_build"], ["rfq_build", "hitl_rfq"]] + [["hitl_rfq", f"rfq_send:{v}"] for v in VENDORS]
    + [[f"rfq_send:{v}", "rfq_dispatched"] for v in VENDORS],
}
UNGATED_PLAN = {
    "nodes": [{"id": "load_context", "type": "derive"}] + SENDS,
    "edges": [["load_context", f"rfq_send:{v}"] for v in VENDORS],
}


def worker(tmp: Path, env_extra: dict[str, str] | None = None, plan_doc: dict | None = None) -> subprocess.CompletedProcess:
    plan = tmp / "plan.json"
    plan.write_text(json.dumps(plan_doc or PLAN))
    env = {k: v for k, v in os.environ.items() if k != "AMBER_CHAOS_KILL"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "amber_harness.cli", "run", "--db", str(tmp / "harness.db"),
                           "--mail-db", str(tmp / "mail.db"), "--plan", str(plan),
                           "--client-request-id", "chaos-req-0001"],
                          capture_output=True, text=True, env=env, timeout=120)


def ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def started_counts(h: sqlite3.Connection) -> Counter:
    """Logical executions: an approval node suspended on a human is resumed by a 2nd NODE_STARTED of the SAME execution."""
    c = Counter(r[0] for r in h.execute("SELECT node_id FROM event_log WHERE event_type='NODE_STARTED'"))
    approvals = {r[0] for r in h.execute("SELECT node_id FROM dag_nodes WHERE node_type='hitl.approval'")}
    c.subtract(Counter(r[0] for r in h.execute("SELECT node_id FROM event_log WHERE event_type='NODE_WAITING'")
                       if r[0] in approvals))  # only a human gate legitimately starts twice; everything else stays strict
    return +c


def approve_open_tickets(tmp: Path) -> int:
    """Approve every open ticket through the real ``core.resolve_hitl`` (the same transaction amberd runs)."""
    c = sqlite3.connect(tmp / "harness.db", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        open_ = c.execute("SELECT hitl_id, decision_nonce FROM hitl_requests WHERE status='OPEN'").fetchall()
        for t in open_:
            c.execute("BEGIN IMMEDIATE")
            core.resolve_hitl(c, hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                              option_id="approve", resolved_by="script:t01")
            c.execute("COMMIT")
        return len(open_)
    finally:
        c.close()


def run_to_approval_then_approve(tmp: Path) -> None:
    """Run 0 (no chaos) parks at the approval ticket; the test (a script, not a person) approves it."""
    pre = worker(tmp)
    assert pre.returncode == 0, pre.stderr[-2000:]
    assert json.loads(pre.stdout.strip().splitlines()[-1])["status"] == "WAITING_HUMAN"
    assert approve_open_tickets(tmp) == 1


def final_statuses(h: sqlite3.Connection) -> dict[str, str]:
    return dict(h.execute("SELECT node_id, status FROM dag_nodes"))


@pytest.fixture(scope="module")
def uninterrupted(tmp_path_factory) -> dict[str, str]:
    tmp = tmp_path_factory.mktemp("clean")
    run_to_approval_then_approve(tmp)
    r = worker(tmp)
    assert r.returncode == 0, r.stderr
    return final_statuses(ro(tmp / "harness.db"))


@pytest.mark.chaos
@pytest.mark.parametrize("crash_at", ["after_prepare", "after_send"])
def test_sigkill_resume_exactly_one_side_effect(tmp_path, crash_at, uninterrupted):
    run_to_approval_then_approve(tmp_path)
    first = worker(tmp_path, {"AMBER_CHAOS_KILL": f"{crash_at}@rfq_send:V-B"})
    assert first.returncode == HARD_KILL_RETURNCODE, (first.returncode, first.stderr[-2000:])

    h = ro(tmp_path / "harness.db")
    m = ro(tmp_path / "mail.db")
    vb_key_status = h.execute("SELECT status FROM idempotency_ledger WHERE node_id='rfq_send:V-B'").fetchone()
    assert vb_key_status == ("PREPARED",), "crash must leave V-B PREPARED (durable before acting)"
    vb_sent_before = m.execute("SELECT COUNT(*) FROM mail_messages WHERE to_addrs LIKE '%v-b.example%'").fetchone()[0]
    assert vb_sent_before == (1 if crash_at == "after_send" else 0)
    crash_seq = h.execute("SELECT MAX(seq) FROM event_log").fetchone()[0]
    done_before = {r[0] for r in h.execute("SELECT node_id FROM event_log WHERE event_type='NODE_SUCCEEDED'")}
    h.close()
    m.close()

    second = worker(tmp_path)
    assert second.returncode == 0, second.stderr[-3000:]
    summary = json.loads(second.stdout.strip().splitlines()[-1])
    assert summary["created"] is False and summary["status"] == "SUCCEEDED", summary
    assert any(n == "rfq_send:V-B" for _, n in summary["reclaimed"]), summary["reclaimed"]

    third = worker(tmp_path)  # idempotent re-run after success
    assert third.returncode == 0 and json.loads(third.stdout.strip().splitlines()[-1])["status"] == "SUCCEEDED"

    h = ro(tmp_path / "harness.db")
    m = ro(tmp_path / "mail.db")
    per_vendor = {v: m.execute("SELECT COUNT(*) FROM mail_messages WHERE direction='OUTBOUND' AND to_addrs LIKE ?",
                               (f"%{v.lower()}.example%",)).fetchone()[0] for v in VENDORS}
    assert per_vendor == {v: 1 for v in VENDORS}, per_vendor
    assert m.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 4

    ledger = h.execute("SELECT node_id, status FROM idempotency_ledger ORDER BY node_id").fetchall()
    assert ledger == [(f"rfq_send:{v}", "COMMITTED") for v in VENDORS]
    # R-28: one receipt per send, each consumed by exactly its own ledger key (also across the kill + reconcile)
    joined = h.execute("SELECT l.node_id, r.status, r.approver, l.external_ref FROM dispatch_receipts r"
                       " JOIN idempotency_ledger l ON l.idem_key=r.consumed_idem_key ORDER BY l.node_id").fetchall()
    assert [(n, st, who) for n, st, who, _ in joined] == [(f"rfq_send:{v}", "CONSUMED", "script:t01") for v in VENDORS]
    assert h.execute("SELECT COUNT(*) FROM dispatch_receipts").fetchone()[0] == 4
    mail_ids = sorted(r[0] for r in m.execute("SELECT message_id FROM mail_messages WHERE direction='OUTBOUND'"))
    assert sorted(ref for *_, ref in joined) == mail_ids  # receipts <-> ledger <-> provider rows, both ways
    vb_via = [json.loads(p)["via"] for (p,) in h.execute(
        "SELECT payload FROM event_log WHERE event_type='SIDE_EFFECT_COMMITTED' AND node_id='rfq_send:V-B'")]
    assert vb_via == (["reconcile"] if crash_at == "after_send" else ["act"]), vb_via

    starts = started_counts(h)
    for n in done_before:
        assert starts[n] == 1, f"{n} completed before the crash but was started {starts[n]}x"
    assert starts["rfq_send:V-B"] == 2  # killed once, resumed once
    third_run_events = h.execute("SELECT COUNT(*) FROM event_log WHERE event_type='NODE_STARTED' AND seq>?",
                                 (crash_seq,)).fetchone()[0]
    assert third_run_events <= len(PLAN["nodes"]) + 1 - len(done_before)  # +1: the approval resumes once

    job_id = h.execute("SELECT job_id FROM jobs").fetchone()[0]
    events = list(h.execute("SELECT seq, payload FROM event_log WHERE job_id=? ORDER BY seq", (job_id,)))
    assert state_hash(fold(events)) == state_hash(projection_snapshot(h, job_id))
    assert final_statuses(h) == uninterrupted


def test_ungated_plan_is_refused_with_zero_mail_zero_ledger_rows_and_zero_receipts(tmp_path):
    """R-28 control: the same four sends with no approval upstream never reach the connector."""
    r = worker(tmp_path, plan_doc=UNGATED_PLAN)
    assert r.returncode == 0, r.stderr[-2000:]
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["status"] == "FAILED" and summary["node_counts"].get("FAILED") == 4, summary
    h, m = ro(tmp_path / "harness.db"), ro(tmp_path / "mail.db")
    assert m.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 0
    assert h.execute("SELECT COUNT(*) FROM idempotency_ledger").fetchone()[0] == 0
    assert h.execute("SELECT COUNT(*) FROM dispatch_receipts").fetchone()[0] == 0
    assert h.execute("SELECT COUNT(*) FROM event_log WHERE event_type LIKE 'SIDE_EFFECT%'").fetchone()[0] == 0
    errors = [e for (e,) in h.execute("SELECT last_error FROM dag_nodes WHERE node_id LIKE 'rfq_send:%'")]
    assert len(errors) == 4 and all("dispatch refused" in e and "no receipt" in e for e in errors), errors
