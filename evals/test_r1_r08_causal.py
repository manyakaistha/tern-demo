"""R1-M1c / R-08 (issue #23): an unrelated artifact supersession plus a matching ``In-Reply-To`` must not mark the RFQ
quorum wait (``await_quotes``) or collation SATISFIED. X2 reproduction through the real engine, real SQLite files and a
real ledgered (DRAFT) RFQ send; no mocks. T-03 (genuine supersession keeps its causal sets) is asserted by its own eval.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_effects, email_effect  # noqa: E402

pytestmark = pytest.mark.anyio

PLAN = {
    "nodes": [
        {"id": "rfq_send:V-A", "type": "email.send",
         "params": {"to_addrs": ["rfq+v-a@vendors.sandbox.invalid"], "subject": "RFQ", "body_text": "x",
                    "action": "send_rfq", "mode": "DRAFT"}},
        {"id": "await_quotes", "type": "wait.event",
         "params": {"where": {"event_kind": "vendor_email", "kind": "quote"}, "quorum": 2, "distinct": "vendor_id"}},
        {"id": "collate_quotes", "type": "artifact.collect",
         "params": {"logical_names": ["quote:V-A", "quote:V-B"]}},
    ],
    "edges": [["rfq_send:V-A", "await_quotes"], ["await_quotes", "collate_quotes"]],
}


@pytest.fixture
async def world(tmp_path: Path):
    mail = SandboxMail(tmp_path / "mail.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": mail},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    yield eng, tmp_path
    await eng.close()


def statuses(tmp: Path) -> dict[str, str]:
    c = sqlite3.connect(tmp / "harness.db")
    try:
        return dict(c.execute("SELECT node_id, status FROM dag_nodes"))
    finally:
        c.close()


async def waiting_job(eng: Engine, tmp: Path, rid: str) -> tuple[str, str]:
    job_id, _ = await eng.create_job(goal_text="r08", client_request_id=rid,
                                     goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_plan(job_id, PLAN)
    send = PLAN["nodes"][0]["params"]  # R1-M1b: the RFQ send needs an approved receipt (no approval node in this plan)
    await approve_effects(eng, job_id, [email_effect(send["to_addrs"], send["subject"], send["body_text"],
                                                     mode=send["mode"], action=send["action"])], key="rfq",
                          for_node="rfq_send:V-A")
    await eng.run_until_quiescent()
    assert statuses(tmp) == {"rfq_send:V-A": "SUCCEEDED", "await_quotes": "WAITING", "collate_quotes": "PENDING"}
    c = sqlite3.connect(tmp / "harness.db")
    try:
        (msg,) = c.execute("SELECT external_ref FROM idempotency_ledger WHERE node_id='rfq_send:V-A' "
                           "AND status='COMMITTED'").fetchone()
    finally:
        c.close()
    return job_id, msg


async def vendor(eng, job_id, vendor_id, msg, kind, *, in_reply_to=None, artifacts=()):
    p = {"vendor_id": vendor_id, "kind": kind, "message_id": msg}
    if in_reply_to:
        p["in_reply_to"] = in_reply_to
    return await eng.submit_external_event(job_id=job_id, event_kind="vendor_email", dedupe_key=f"email:{msg}",
                                           payload=p, artifacts=list(artifacts), actor=f"vendor:{vendor_id}")


def status_only(rev: str) -> list[dict]:
    return [{"logical_name": "status-only", "kind": "SOURCE_PDF", "revision": rev, "mime_type": "text/plain",
             "content": f"SYNTHETIC status note rev {rev}"}]


def quote(v: str) -> list[dict]:
    return [{"logical_name": f"quote:{v}", "kind": "SOURCE_PDF", "revision": "A", "mime_type": "application/pdf",
             "content": f"SYNTHETIC quote {v}"}]


async def x2_status_events(eng, job_id, msg_id):
    r1 = await vendor(eng, job_id, "V-A", "<s1@v-a>", "status_only", in_reply_to=msg_id, artifacts=status_only("1"))
    r2 = await vendor(eng, job_id, "V-A", "<s2@v-a>", "status_only", in_reply_to=msg_id, artifacts=status_only("2"))
    assert r2["superseded_artifacts"], "the second status event must supersede the first (unrelated) artifact"
    await eng.run_until_quiescent()
    return r1, r2


async def test_x2_unrelated_supersession_with_matching_in_reply_to_does_not_satisfy_quorum(world):
    eng, tmp = world
    job_id, msg = await waiting_job(eng, tmp, "req-r08-x2-0001")
    _, r2 = await x2_status_events(eng, job_id, msg)
    assert r2["_invalidation"]["satisfied"] == []
    assert statuses(tmp)["await_quotes"] == "WAITING" and statuses(tmp)["collate_quotes"] == "PENDING"
    assert (await eng.job_state(job_id))["status"] == "WAITING_EXTERNAL"


async def test_x2_control_one_quote_against_quorum_two_stays_open(world):
    eng, tmp = world
    job_id, msg = await waiting_job(eng, tmp, "req-r08-x2-0002")
    await vendor(eng, job_id, "V-A", "<qa@v-a>", "quote", artifacts=quote("V-A"))
    await x2_status_events(eng, job_id, msg)
    assert statuses(tmp)["await_quotes"] == "WAITING" and statuses(tmp)["collate_quotes"] == "PENDING"
    assert (await eng.job_state(job_id))["status"] == "WAITING_EXTERNAL"


async def test_positive_control_two_distinct_quotes_still_complete_the_round(world):
    eng, tmp = world
    job_id, msg = await waiting_job(eng, tmp, "req-r08-x2-0003")
    await x2_status_events(eng, job_id, msg)
    await vendor(eng, job_id, "V-A", "<qa@v-a>", "quote", artifacts=quote("V-A"))
    r = await vendor(eng, job_id, "V-B", "<qb@v-b>", "quote", artifacts=quote("V-B"))
    assert r["woken_nodes"] == ["await_quotes"]
    await eng.run_until_quiescent()
    assert statuses(tmp)["await_quotes"] == "SUCCEEDED" and statuses(tmp)["collate_quotes"] == "SUCCEEDED"
    assert (await eng.job_state(job_id))["status"] == "SUCCEEDED"
