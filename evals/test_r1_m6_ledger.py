"""Issue #31 ledger/engine audit defects (items 3, 4, 5), on a real engine, real SQLite files and a real SandboxMail.

* item 3: a cancel injected exactly between the final receipt revalidation and ``connector.act`` must not leave a
  CANCELLED job with a send that completed behind it (cancel waits for the in-flight effect, or the effect never starts).
* item 4: a PREPARED row whose receipt expired, after a provider lookup MISS, re-opens the approval (never sends).
* item 5: a second rate limit after a human approved Retry parks again instead of exhausting attempts.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import ledger
from amber_harness.clock import SimClock, iso
from amber_harness.context import ConnectorRateLimited
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402

pytestmark = pytest.mark.anyio
TO = ["bids@v-b.example"]
ARGS = {"to_addrs": TO, "subject": "RFQ", "body_text": "Please quote."}


def rows(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


@pytest.fixture
async def world(tmp_path: Path):
    mail = SandboxMail(tmp_path / "mail.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": mail},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    job_id, _ = await eng.create_job(goal_text="m6 ledger", client_request_id="req-m6-ledger-0001",
                                     goal_spec={"job_type": "generic", "objective": "t"})
    yield eng, job_id, tmp_path
    await eng.close()
    mail.close()


def send(eng, job, node="rfq", args=ARGS):
    return ledger.side_effect(eng, job_id=job, node_id=node, connector="email", action="send_email", args=args)


# ---- item 3: cancel vs dispatch --------------------------------------------------------------------------------------
async def test_cancel_injected_between_final_revalidation_and_act_waits_for_the_effect(world, monkeypatch):
    eng, job, tmp = world
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    order: list[str] = []
    state_at_cancel_return: dict = {}
    cancel_task: list[asyncio.Task] = []

    async def cancel_and_record():
        res = await eng.cancel_job(job, reason="pm cancelled", requested_by="pm")
        order.append("cancel_returned")
        state_at_cancel_return["ledger"] = rows(tmp / "harness.db", "SELECT status FROM idempotency_ledger")
        state_at_cancel_return["mail"] = rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages")
        return res

    real_tx = eng.store.tx
    seen_revalidation = []

    async def tx(fn):
        out = await real_tx(fn)
        if getattr(fn, "__code__", None) is not None and "_revalidate" in fn.__code__.co_names and not seen_revalidation:
            seen_revalidation.append(True)  # the final revalidation tx has just committed; connector.act is next
            cancel_task.append(asyncio.create_task(cancel_and_record()))
            await asyncio.sleep(0.3)  # give the cancel every chance to commit before act runs (pre-fix it does)
            order.append("act_about_to_run")
        return out
    monkeypatch.setattr(eng.store, "tx", tx)
    real_act = eng.connectors["email"].act

    async def act(*a, **kw):
        order.append("act")
        return await real_act(*a, **kw)
    monkeypatch.setattr(eng.connectors["email"], "act", act)

    out = await send(eng, job)
    res = await cancel_task[0]
    assert seen_revalidation and out["external_ref"]
    assert res["status"] == "CANCELLED"
    # consistent end state: the one send is COMMITTED in the ledger and the job is CANCELLED, in that order
    assert order == ["act_about_to_run", "act", "cancel_returned"]
    assert state_at_cancel_return == {"ledger": [("COMMITTED",)], "mail": [(1,)]}  # cancel returned only after the effect settled
    assert rows(tmp / "harness.db", "SELECT status FROM jobs") == [("CANCELLED",)]
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]


async def test_a_cancel_already_pending_refuses_a_new_dispatch_and_sends_nothing(world):
    eng, job, tmp = world
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    eng._cancelling.add(job)  # noqa: SLF001  (a cancel is waiting on another in-flight effect)
    with pytest.raises(ledger.DispatchRefused, match="being CANCELLED"):
        await send(eng, job)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]


# ---- item 4: expired receipt on a PREPARED row ------------------------------------------------------------------------
async def test_expired_receipt_on_a_prepared_row_reopens_the_approval_after_a_lookup_miss(world):
    eng, job, tmp = world
    db = tmp / "harness.db"
    await eng.submit_plan(job, {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {"title": "Approve RFQ"}},
                                          {"id": "rfq", "type": "email.send", "params": {**ARGS}}],
                                "edges": [["gate", "rfq"]]})
    await eng.run_until_quiescent()
    [t0] = (await eng.job_state(job))["open_hitl"]
    await eng.resolve_hitl(hitl_id=t0["hitl_id"], decision_nonce=t0["decision_nonce"], decision="approve", resolved_by="pm")
    key = ledger.idem_key(job, "rfq", "send_email", ARGS)
    rh = ledger.request_hash("email", "send_email", ARGS, "COMMIT")
    # crash right after PREPARED (receipt claimed with it), provider never called
    await eng.store.tx(lambda c: ledger._prepare(  # noqa: SLF001
        c, key=key, job_id=job, node_id="rfq", connector="email", action="send_email", request_hash=rh,
        mode="COMMIT", compensation=None, now=iso(eng.clock.now())))
    assert rows(db, "SELECT status FROM dispatch_receipts") == [("CONSUMED",)]
    eng.clock.advance(hours=25)  # past the 24h TTL; the provider lookup will MISS
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]  # expired receipt authorizes nothing
    assert rows(db, "SELECT COUNT(*) FROM dag_nodes WHERE status='FAILED'") == [(0,)]
    [t1] = (await eng.job_state(job))["open_hitl"]  # a NEW, re-rendered approval ticket
    assert t1["hitl_id"] != t0["hitl_id"]
    assert rows(db, "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_INVALIDATED'"
                " AND json_extract(payload,'$.reason')='receipt_expired'")[0][0] >= 1
    await eng.resolve_hitl(hitl_id=t1["hitl_id"], decision_nonce=t1["decision_nonce"], decision="approve", resolved_by="pm")
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]  # exactly one send after fresh approval
    assert rows(db, "SELECT status FROM idempotency_ledger WHERE idem_key=?", key) == [("COMMITTED",)]
    old, new = rows(db, "SELECT receipt_id, status, consumed_idem_key FROM dispatch_receipts ORDER BY minted_at, receipt_id")
    assert len(rows(db, "SELECT 1 FROM dispatch_receipts")) == 2  # the dead receipt was NOT deleted
    assert new[1:] == ("CONSUMED", key) and old[2] == f"superseded:{old[0]}" and old[2] != key
    [(tomb_status, tomb_json)] = rows(db, "SELECT status, response_json FROM idempotency_ledger WHERE idem_key=?", old[2])
    assert tomb_status == "FAILED"  # linked: the old receipt -> tombstone -> (real key, fresh receipt)
    assert json.loads(tomb_json)["prior_idem_key"] == key and json.loads(tomb_json)["superseded_by_receipt_id"] == new[0]
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"


# ---- item 5: second rate limit after an approved Retry ----------------------------------------------------------------
class Limited:
    node_type, version, side_effecting = "test.limited", "0", False

    def __init__(self, clock: SimClock, times: int) -> None:
        self.clock, self.times, self.calls = clock, times, 0

    async def run(self, ctx, params):
        self.calls += 1
        if self.calls <= self.times:
            raise ConnectorRateLimited("You've hit your 5-hour limit", self.clock.now() + timedelta(hours=1))
        return {"ok": True}


async def test_second_rate_limit_after_an_approved_retry_parks_again_never_failed(tmp_path):
    clock = SimClock()
    handler = Limited(clock, times=3)
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, "test.limited": handler},
                 connectors={}, clock=clock, retry_base_seconds=0.01)
    await eng.start()
    eng.rate_limit_max_parks = 1
    db = tmp_path / "harness.db"
    try:
        job, _ = await eng.create_job(goal_text="rl", client_request_id="req-m6-ratelimit-1",
                                      goal_spec={"job_type": "generic", "objective": "t"})
        await eng.submit_plan(job, {"nodes": [{"id": "n", "type": "test.limited", "params": {}, "max_attempts": 1}]})
        await eng.run_until_quiescent()  # call 1: limited -> parked
        clock.advance(hours=1, seconds=1)
        await eng.run_until_quiescent()  # call 2: limited, park bound reached -> ticket
        st = await eng.job_state(job)
        assert handler.calls == 2 and st["status"] == "WAITING_HUMAN" and len(st["open_hitl"]) == 1
        [t] = st["open_hitl"]
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                               option_id="approve", resolved_by="pm")
        await eng.run_until_quiescent()  # call 3: limited AGAIN after the approved Retry -> must park, not FAIL
        assert handler.calls == 3
        assert rows(db, "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_FAILED'") == [(0,)]
        assert rows(db, "SELECT status FROM dag_nodes WHERE node_id='n'") != [("FAILED",)]
        parked = [json.loads(p[0]) for p in rows(db, "SELECT payload FROM event_log WHERE event_type='NODE_RETRY_SCHEDULED'")]
        assert len(parked) == 2 and all(p["rate_limited"] for p in parked)
        clock.advance(hours=1, seconds=1)
        await eng.run_until_quiescent()  # call 4 succeeds
        assert handler.calls == 4 and (await eng.job_state(job))["status"] == "SUCCEEDED"
        assert rows(db, "SELECT COUNT(*) FROM event_log WHERE event_type='NODE_FAILED'") == [(0,)]
    finally:
        await eng.close()
