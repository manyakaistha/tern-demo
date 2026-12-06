"""R1-M6 / issue #31 core defects. Real engine + real SQLite files + real (DRAFT) ledgered RFQ send; no mocks.

S1: a ``status_only`` reply that supersedes evidence the RFQ request node READS must not causally satisfy the quorum
wait (``await_quotes``) or its collation. S2: byte-identical context uploaded to a second job must be readable there.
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
        {"id": "read_spec", "type": "artifact.read", "params": {"logical_name": "spec:26"}},
        {"id": "rfq_send:V-A", "type": "email.send",
         "params": {"to_addrs": ["rfq+v-a@vendors.sandbox.invalid"], "subject": "RFQ", "body_text": "x",
                    "action": "send_rfq", "mode": "DRAFT"}},
        {"id": "await_quotes", "type": "wait.event",
         "params": {"where": {"event_kind": "vendor_email", "kind": "quote"}, "quorum": 2, "distinct": "vendor_id"}},
        {"id": "collate_quotes", "type": "artifact.collect",
         "params": {"logical_names": ["quote:V-A", "quote:V-B"]}},
    ],
    "edges": [["read_spec", "rfq_send:V-A"], ["rfq_send:V-A", "await_quotes"], ["await_quotes", "collate_quotes"]],
}


def spec(rev: str) -> list[dict]:
    return [{"logical_name": "spec:26", "kind": "SOURCE_SPEC", "revision": rev, "mime_type": "text/plain",
             "content": f"SYNTHETIC spec rev {rev}"}]


def quote(v: str) -> list[dict]:
    return [{"logical_name": f"quote:{v}", "kind": "SOURCE_PDF", "revision": "A", "mime_type": "application/pdf",
             "content": f"SYNTHETIC quote {v}"}]


@pytest.fixture
async def world(tmp_path: Path):
    mail = SandboxMail(tmp_path / "mail.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": mail},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    yield eng, tmp_path
    await eng.close()


def q(tmp: Path, sql: str, *a):
    c = sqlite3.connect(tmp / "harness.db")
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def statuses(tmp: Path, job_id: str) -> dict[str, str]:
    return dict(q(tmp, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job_id))


async def rfq_job(eng: Engine, tmp: Path, rid: str) -> tuple[str, str]:
    job_id, _ = await eng.create_job(goal_text="m6", client_request_id=rid,
                                     goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_external_event(job_id=job_id, event_kind="context", dedupe_key=f"ctx:{rid}", payload={},
                                    artifacts=spec("A"))
    await eng.submit_plan(job_id, PLAN)
    send = PLAN["nodes"][1]["params"]
    await approve_effects(eng, job_id, [email_effect(send["to_addrs"], send["subject"], send["body_text"],
                                                     mode=send["mode"], action=send["action"])], key="rfq",
                          for_node="rfq_send:V-A")
    await eng.run_until_quiescent()
    assert statuses(tmp, job_id) == {"read_spec": "SUCCEEDED", "rfq_send:V-A": "SUCCEEDED",
                                     "await_quotes": "WAITING", "collate_quotes": "PENDING"}
    (msg,) = q(tmp, "SELECT external_ref FROM idempotency_ledger WHERE node_id='rfq_send:V-A' AND job_id=? "
                    "AND status='COMMITTED'", job_id)[0]
    return job_id, msg


async def vendor(eng, job_id, vendor_id, mid, kind, *, in_reply_to=None, artifacts=()):
    p = {"vendor_id": vendor_id, "kind": kind, "message_id": mid}
    if in_reply_to:
        p["in_reply_to"] = in_reply_to
    return await eng.submit_external_event(job_id=job_id, event_kind="vendor_email", dedupe_key=f"email:{mid}",
                                           payload=p, artifacts=list(artifacts), actor=f"vendor:{vendor_id}")


async def test_s1_status_only_superseding_request_evidence_does_not_satisfy_quorum(world):
    eng, tmp = world
    job_id, msg = await rfq_job(eng, tmp, "req-m6-s1-0001")
    r = await vendor(eng, job_id, "V-A", "<s1@v-a>", "status_only", in_reply_to=msg, artifacts=spec("B"))
    assert r["superseded_artifacts"], "the status_only reply must supersede the evidence the RFQ request read"
    assert r["_invalidation"]["request_node"] == "rfq_send:V-A"
    assert "await_quotes" not in r["_invalidation"]["satisfied"]
    assert "collate_quotes" not in r["_invalidation"]["satisfied"]
    await eng.run_until_quiescent()
    st = statuses(tmp, job_id)
    assert st["await_quotes"] == "WAITING" and st["collate_quotes"] == "PENDING"
    assert (await eng.job_state(job_id))["status"] == "WAITING_EXTERNAL"


async def test_s1_positive_control_two_real_quotes_still_complete(world):
    eng, tmp = world
    job_id, msg = await rfq_job(eng, tmp, "req-m6-s1-0002")
    await vendor(eng, job_id, "V-A", "<s1@v-a>", "status_only", in_reply_to=msg, artifacts=spec("B"))
    await eng.run_until_quiescent()
    await vendor(eng, job_id, "V-A", "<qa@v-a>", "quote", artifacts=quote("V-A"))
    r = await vendor(eng, job_id, "V-B", "<qb@v-b>", "quote", artifacts=quote("V-B"))
    assert r["woken_nodes"] == ["await_quotes"]
    await eng.run_until_quiescent()
    st = statuses(tmp, job_id)
    assert st["await_quotes"] == "SUCCEEDED" and st["collate_quotes"] == "SUCCEEDED"
    assert (await eng.job_state(job_id))["status"] == "SUCCEEDED"


READ_PLAN = {"nodes": [{"id": "read_spec", "type": "artifact.read", "params": {"logical_name": "spec:26"}}], "edges": []}


async def test_s2_identical_context_in_two_jobs_is_readable_in_both_and_dedupes_per_job(world):
    eng, tmp = world
    ids = []
    for i in (1, 2):
        jid, _ = await eng.create_job(goal_text="m6", client_request_id=f"req-m6-s2-000{i}",
                                      goal_spec={"job_type": "generic", "objective": "t"})
        r = await eng.submit_external_event(job_id=jid, event_kind="context", dedupe_key=f"ctx:{i}", payload={},
                                            artifacts=spec("A"))
        assert r["accepted"] and not r["duplicate"]
        ids.append(jid)
    for jid in ids:
        await eng.submit_plan(jid, READ_PLAN)
    await eng.run_until_quiescent()
    for jid in ids:
        assert statuses(tmp, jid) == {"read_spec": "SUCCEEDED"}, jid
        assert (await eng.job_state(jid))["status"] == "SUCCEEDED"
        assert q(tmp, "SELECT COUNT(*) FROM artifacts WHERE kind='SOURCE_SPEC' AND job_id=?", jid) == [(1,)]
    # same bytes re-uploaded in the same job under a new event key: still one row for that job
    await eng.submit_external_event(job_id=ids[1], event_kind="context", dedupe_key="ctx:again", payload={},
                                    artifacts=spec("A"))
    assert q(tmp, "SELECT COUNT(*) FROM artifacts WHERE kind='SOURCE_SPEC' AND job_id=?", ids[1]) == [(1,)]
    assert q(tmp, "SELECT COUNT(*) FROM artifacts WHERE kind='SOURCE_SPEC'") == [(2,)]
    # blob stays content-addressed (one blob file for both jobs)
    assert len({r[0] for r in q(tmp, "SELECT uri FROM artifacts WHERE kind='SOURCE_SPEC'")}) == 1


async def test_reply_without_job_id_routes_by_references_when_in_reply_to_unknown(world):
    eng, tmp = world
    job_id, msg = await rfq_job(eng, tmp, "req-m6-ref-0001")
    for i, refs in enumerate(([msg], f"<other@x> {msg}")):
        r = await eng.submit_external_event(event_kind="vendor_email", dedupe_key=f"email:ref{i}",
                                            payload={"vendor_id": "V-A", "kind": "status_only", "message_id": f"<r{i}@v>",
                                                     "in_reply_to": "<unknown-intermediate@v>", "references": refs})
        assert r["job_id"] == job_id
    with pytest.raises(Exception, match="match no message"):
        await eng.submit_external_event(event_kind="vendor_email", dedupe_key="email:none",
                                        payload={"in_reply_to": "<nope@v>", "references": ["<nope2@v>"]})


async def test_s2_predecessor_found_for_scoped_second_job_row(world):
    from amber_harness.context import NodeContext
    eng, tmp = world
    ids = []
    for i in (1, 2):
        jid, _ = await eng.create_job(goal_text="m6", client_request_id=f"req-m6-pred-000{i}",
                                      goal_spec={"job_type": "generic", "objective": "t"})
        await eng.submit_external_event(job_id=jid, event_kind="context", dedupe_key=f"ctx:{i}", payload={},
                                        artifacts=spec("A"))
        ids.append(jid)
    first = q(tmp, "SELECT artifact_id FROM artifacts WHERE job_id=? AND kind='SOURCE_SPEC'", ids[1])[0][0]
    assert first.endswith("@" + ids[1])
    r = await eng.submit_external_event(job_id=ids[1], event_kind="context", dedupe_key="ctx:B", payload={},
                                        artifacts=spec("B"))
    assert r["superseded_artifacts"] == [first]
    ctx = NodeContext(eng, job_id=ids[1], node_id="n", node_type="artifact.read", params={}, attempt=1, span=None)
    b = await ctx.read_artifact("spec:26")
    assert b.revision == "B"
    assert await ctx.predecessor_id(b) == first
