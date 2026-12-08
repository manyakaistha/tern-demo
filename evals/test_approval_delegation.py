"""Absent-approver delegation (approval_policy): real engine, real SQLite files, real (DRAFT) ledgered send; no mocks.

The connected, multi-process version of the same behaviour is steps 11-12 of ``scripts/reliability_demo.py``
(``evals/test_reliability_demo.py``); this file pins the engine rules in seconds.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import approval_policy
from amber_harness.clock import SimClock
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore

pytestmark = pytest.mark.anyio

BACKUP, PRIMARY = "script:backup", "script:primary"
PLAN = {
    "nodes": [
        {"id": "approve_send", "type": "hitl.approval", "params": {"title": "Approve the RFQ"}},
        {"id": "send", "type": "email.send",
         "params": {"to_addrs": ["rfq+v-a@vendors.sandbox.invalid"], "subject": "RFQ", "body_text": "x",
                    "action": "send_rfq", "mode": "DRAFT"}},
    ],
    "edges": [["approve_send", "send"]],
}


@pytest.fixture
async def world(tmp_path: Path):
    clock = SimClock()
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS,
                 connectors={"email": SandboxMail(tmp_path / "mail.db")}, clock=clock, retry_base_seconds=0.01)
    eng.approval_delegation = approval_policy.parse(
        {"enabled": True, "timeout_hours": 48, "backup_approver": BACKUP, "trigger_types": ["IRREVERSIBLE_ACTION"]})
    await eng.start()
    yield eng, clock, tmp_path
    await eng.close()


def q(tmp: Path, sql: str, *a):
    c = sqlite3.connect(tmp / "harness.db")
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


async def open_job(eng: Engine, rid: str) -> str:
    job_id, _ = await eng.create_job(goal_text="delegation", client_request_id=rid,
                                     goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_plan(job_id, PLAN)
    await eng.run_until_quiescent()
    return job_id


def tickets(tmp: Path, job_id: str) -> list[tuple]:
    return q(tmp, "SELECT hitl_id, status, decision_nonce, resolved_by, expires_at FROM hitl_requests WHERE job_id=?"
                  " ORDER BY created_at, hitl_id", job_id)


async def decide(eng: Engine, hitl_id: str, nonce: str, by: str):
    return await eng.resolve_hitl(hitl_id=hitl_id, decision_nonce=nonce, decision="approve", resolved_by=by)


async def test_absent_primary_is_delegated_and_only_the_backup_decides(world):
    eng, clock, tmp = world
    job_id = await open_job(eng, "deleg-0001")
    [(primary, status, nonce, _, expires)] = tickets(tmp, job_id)
    assert status == "OPEN" and expires == "2026-12-03T09:00:00.000000Z"  # SimClock start + 48 h
    clock.advance(hours=47)
    await eng.run_until_quiescent()
    assert len(tickets(tmp, job_id)) == 1  # not yet past the deadline
    clock.advance(hours=2)
    with pytest.raises(EngineError) as late_open:  # window closed, node not yet re-run: refused already
        await decide(eng, primary, nonce, PRIMARY)
    assert late_open.value.code == "CONFLICT" and "decision window closed" in late_open.value.message
    await eng.run_until_quiescent()
    [p, d] = tickets(tmp, job_id)
    assert p[0] == primary and p[1] == "EXPIRED" and p[3] == "system:approval-delegation"
    assert d[1] == "OPEN" and d[4] is None
    res = json.loads(q(tmp, "SELECT resolution FROM hitl_requests WHERE hitl_id=?", primary)[0][0])
    assert res["delegated_to"] == BACKUP and res["delegated_ticket"] == d[0]
    for hid, n, by, text in ((primary, nonce, PRIMARY, f"delegated to {BACKUP}"), (d[0], d[2], PRIMARY, "was delegated to")):
        with pytest.raises(EngineError) as refused:
            await decide(eng, hid, n, by)
        assert refused.value.code == "CONFLICT" and text in refused.value.message
    assert q(tmp, "SELECT count(*) FROM dispatch_receipts WHERE job_id=?", job_id) == [(0,)]
    await decide(eng, d[0], d[2], BACKUP)
    await eng.run_until_quiescent()
    assert (await eng.job_state(job_id))["status"] == "SUCCEEDED"
    assert q(tmp, "SELECT hitl_id, approver, status FROM dispatch_receipts WHERE job_id=?", job_id) == [(d[0], BACKUP, "CONSUMED")]
    assert q(tmp, "SELECT count(*) FROM idempotency_ledger WHERE job_id=? AND status='COMMITTED'", job_id) == [(1,)]


async def test_primary_decision_inside_the_window_is_accepted_without_delegation(world):
    eng, clock, tmp = world
    job_id = await open_job(eng, "deleg-0002")
    [(primary, _, nonce, _, _)] = tickets(tmp, job_id)
    clock.advance(hours=47)
    await decide(eng, primary, nonce, PRIMARY)
    clock.advance(hours=5)  # the deadline passes after the decision: nothing is delegated
    await eng.run_until_quiescent()
    assert [t[1] for t in tickets(tmp, job_id)] == ["APPROVED"]
    assert (await eng.job_state(job_id))["status"] == "SUCCEEDED"


def test_policy_section_is_off_by_default_and_fails_closed_when_malformed(tmp_path):
    assert approval_policy.parse(None) is None and approval_policy.parse({"enabled": False}) is None
    assert approval_policy.load(tmp_path / "missing.yaml") is None
    for bad in ({"enabled": True, "backup_approver": BACKUP}, {"enabled": True, "timeout_hours": 0, "backup_approver": BACKUP},
                {"enabled": True, "timeout_hours": 1, "backup_approver": " "},
                {"enabled": True, "timeout_hours": 1, "backup_approver": BACKUP, "trigger_types": ["NOPE"]}):
        with pytest.raises(ValueError):
            approval_policy.parse(bad)


async def test_an_edit_on_the_delegated_ticket_reopens_a_delegated_ticket(world):
    eng, clock, tmp = world
    job_id = await open_job(eng, "deleg-0003")
    clock.advance(hours=49)
    await eng.run_until_quiescent()
    [_, d] = tickets(tmp, job_id)
    await eng.resolve_hitl(hitl_id=d[0], decision_nonce=d[2], decision="edit", resolved_by=BACKUP,
                           constraint_patch={"unused_note": "x"})
    await eng.run_until_quiescent(timeout=5)
    [_, edited, again] = tickets(tmp, job_id)
    assert edited[1] == "EDITED" and again[1] == "OPEN"
    t = q(tmp, "SELECT title, proposed_diff FROM hitl_requests WHERE hitl_id=?", again[0])[0]
    assert "delegated" in t[0] and json.loads(t[1])["approval_delegation"]["assigned_to"] == BACKUP
    await decide(eng, again[0], again[2], BACKUP)
    await eng.run_until_quiescent()
    assert (await eng.job_state(job_id))["status"] == "SUCCEEDED"


@pytest.mark.parametrize("setting", ["timeout_hours: .nan", "timeout_hours: .inf", "enabled: 'false'"])
def test_invalid_delegation_policy_refuses_daemon_startup(tmp_path, setting):
    config = tmp_path / "config"
    config.mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[1] / "config/pricing.yaml", config / "pricing.yaml")
    field, value = setting.split(": ", 1)
    policy = {"enabled": "true", "timeout_hours": "48", "backup_approver": BACKUP}
    policy[field] = value
    (config / "policy.yaml").write_text("approval_delegation:\n" + "".join(
        f"  {key}: {value}\n" for key, value in policy.items()))
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TMPDIR") if key in os.environ}
    proc = subprocess.Popen([sys.executable, "-m", "amberd.cli", "serve", "--config", str(config),
                             "--db", str(tmp_path / "harness.db"), "--mail-db", str(tmp_path / "mail.db"),
                             "--port", "0"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        output, _ = proc.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        proc.terminate()
        output, _ = proc.communicate(timeout=10)
        pytest.fail(f"invalid {setting} was admitted at startup:\n{output}")
    assert proc.returncode != 0 and "approval_delegation" in output, output
    assert "amberd up:" not in output
