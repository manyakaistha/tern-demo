"""Each Wave 2 connector adapter driven by the REAL Wave 1 side-effect ledger (``amber_harness.ledger.side_effect``) on real
SQLite files: ``act`` once per key, replay short-circuits, a crash between act and COMMIT reconciles through ``lookup`` (no
second effect), and cancel never dispatches (drafts stay in place, never COMPENSATED). No mocks; assertions are on DB rows and events."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.protocols import LedgeredConnector
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness import ledger
from amber_harness.clock import SimClock, iso
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from mcp_email.guard import GuardedMail, RecipientPolicy
from mcp_erp.connector import ErpConnector
from mcp_erp.seed import seed_database as seed_erp
from mcp_erp.store import ErpStore
from mcp_schedule.connector import ScheduleConnector
from mcp_schedule.seed import seed_database as seed_schedule
from mcp_schedule.store import ScheduleStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402

pytestmark = pytest.mark.anyio
VB = "rfq@tarnhollow-power-systems.sandbox.invalid"
CIT = "cit_" + "0123456789abcdef"


@pytest.fixture
async def world(tmp_path: Path):
    seed_erp(tmp_path / "erp.db")
    seed_schedule(tmp_path / "schedule.db")
    mail = GuardedMail(SandboxMail(tmp_path / "mail.db"), RecipientPolicy(tmp_path / "erp.db"))
    erp = ErpConnector(ErpStore(tmp_path / "erp.db", blob_dir=tmp_path / "blobs"))
    sched = ScheduleConnector(ScheduleStore(tmp_path / "schedule.db", blob_dir=tmp_path / "blobs"))
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS,
                 connectors={"email": mail, "erp": erp, "schedule": sched}, clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    job_id, _ = await eng.create_job(goal_text="connector ledger contract", client_request_id="req-connectors-0001",
                                     goal_spec={"job_type": "generic", "objective": "t"})
    yield eng, job_id, tmp_path
    await eng.close()
    for c in (mail, erp, sched):
        c.close()


def count(db: Path, sql: str, *a) -> int:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchone()[0]
    finally:
        c.close()


def ledger_rows(tmp: Path) -> list[tuple]:
    c = sqlite3.connect(tmp / "harness.db")
    try:
        return c.execute("SELECT node_id, connector, action, mode, status, external_ref FROM idempotency_ledger ORDER BY rowid").fetchall()
    finally:
        c.close()


def commit_vias(tmp: Path) -> list[str]:
    c = sqlite3.connect(tmp / "harness.db")
    try:
        return [json.loads(r[0])["via"] for r in c.execute("SELECT payload FROM event_log WHERE event_type='SIDE_EFFECT_COMMITTED' ORDER BY seq")]
    finally:
        c.close()


def test_adapters_satisfy_the_frozen_protocol(tmp_path):
    seed_erp(tmp_path / "erp.db")
    seed_schedule(tmp_path / "schedule.db")
    erp = ErpConnector(ErpStore(tmp_path / "erp.db", blob_dir=tmp_path / "b"))
    sched = ScheduleConnector(ScheduleStore(tmp_path / "schedule.db", blob_dir=tmp_path / "b"))
    mail = GuardedMail(SandboxMail(tmp_path / "mail.db"), RecipientPolicy(tmp_path / "erp.db"))
    try:
        for c in (erp, sched, mail):
            assert isinstance(c, LedgeredConnector) and c.name in {"erp", "schedule", "email"}
    finally:
        for c in (erp, sched, mail):
            c.close()


async def test_replay_is_one_effect_per_connector_and_the_ledger_stores_the_external_ref(world):
    eng, job, tmp = world
    rfq = {"to_addrs": [VB], "subject": "RFQ SWG-480V-DC02", "body_text": "SYNTHETIC"}
    po = {"vendor_id": "V-B", "erp_item_id": "EQ-26-2300-002", "budget_code": "26-2300-002", "amount_usd": 1_294_350,
          "terms": {}, "hitl_approval_id": "hitl_award_1"}
    prop = {"task_code": "PR-SWGR-2A-DLV", "proposed_finish": "2027-12-13", "basis": "forecast", "citation_ids": [CIT]}
    first = {}
    for conn, node, action, args, mode in [("email", "rfq_send:V-B", "send_rfq", rfq, "COMMIT"),
                                           ("erp", "po_draft", "create_po_draft", po, "DRAFT"),
                                           ("schedule", "schedule_proposal", "propose_update", prop, "DRAFT")]:
        await approve_one(eng, job, conn, action, args, mode, for_node=node)  # every first dispatch needs an approved packet (R-28)
        a = await ledger.side_effect(eng, job_id=job, node_id=node, connector=conn, action=action, args=args, mode=mode)
        b = await ledger.side_effect(eng, job_id=job, node_id=node, connector=conn, action=action, args=args, mode=mode)
        assert a == b and a["external_ref"]  # the second call is answered from the COMMITTED ledger row, no provider call
        first[conn] = a["external_ref"]
    assert count(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == 1
    assert count(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders") == 1
    assert count(tmp / "schedule.db", "SELECT COUNT(*) FROM schedule_proposals") == 1
    assert first["email"].startswith("<") and first["erp"] == "PO-DC02-000123" and first["schedule"].startswith("PROP-")
    assert [r[4] for r in ledger_rows(tmp)] == ["COMMITTED"] * 3
    assert [r[5] for r in ledger_rows(tmp)] == [first["email"], first["erp"], first["schedule"]]


async def test_crash_between_act_and_commit_reconciles_through_lookup_without_a_second_effect(world):
    eng, job, tmp = world
    rfq = {"to_addrs": [VB], "subject": "RFQ", "body_text": "SYNTHETIC"}
    po = {"vendor_id": "V-C", "erp_item_id": "EQ-26-2300-002", "budget_code": "26-2300-002", "amount_usd": 1_329_000,
          "terms": {}, "hitl_approval_id": "hitl_award_1"}
    prop = {"task_code": "PR-SWGR-2A-DLV", "proposed_finish": "2027-12-20", "basis": "forecast", "citation_ids": [CIT]}
    for conn, node, action, args, mode in [("email", "rfq_send:V-B", "send_rfq", rfq, "COMMIT"),
                                           ("erp", "po_draft", "create_po_draft", po, "DRAFT"),
                                           ("schedule", "schedule_proposal", "propose_update", prop, "DRAFT")]:
        key = ledger.idem_key(job, node, action, args)
        rh = ledger.sha256_hex(ledger.canonical({"connector": conn, "action": action, "args": args, "mode": mode}))
        # the crash window: the provider already acted, the ledger only says PREPARED
        await approve_one(eng, job, conn, action, args, mode, for_node=node)
        await eng.connectors[conn].act(action, args, idempotency_key=key, mode=mode)
        await eng.store.tx(lambda c, key=key, node=node, conn=conn, action=action, rh=rh, mode=mode: ledger._prepare(  # noqa: SLF001
            c, key=key, job_id=job, node_id=node, connector=conn, action=action, request_hash=rh, mode=mode, compensation=None, now=iso(eng.clock.now())))
        assert await eng.connectors[conn].lookup(action, idempotency_key=key) is not None
        out = await ledger.side_effect(eng, job_id=job, node_id=node, connector=conn, action=action, args=args, mode=mode)
        assert out["external_ref"]
    assert commit_vias(tmp) == ["reconcile"] * 3  # found by lookup(key); act() was NOT called again
    assert count(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == 1
    assert count(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders") == 1
    assert count(tmp / "schedule.db", "SELECT COUNT(*) FROM schedule_proposals") == 1
    assert [r[4] for r in ledger_rows(tmp)] == ["COMMITTED"] * 3


async def test_cancel_never_dispatches_and_leaves_the_draft_po_in_place(world):
    """R-33/R-32: cancel makes no provider call. The draft PO stays DRAFT (not VOID) and the ledger never says COMPENSATED."""
    eng, job, tmp = world
    po = {"vendor_id": "V-B", "erp_item_id": "EQ-26-2300-002", "budget_code": "26-2300-002", "amount_usd": 1_294_350,
          "terms": {}, "hitl_approval_id": "hitl_award_1"}
    key = ledger.idem_key(job, "po_draft", "create_po_draft", po)
    comp = {"connector": "erp", "action": "void_po", "args": {"create_idempotency_key": key, "reason": "job cancelled"}}
    await approve_one(eng, job, "erp", "create_po_draft", po, "DRAFT", for_node="po_draft")
    out = await ledger.side_effect(eng, job_id=job, node_id="po_draft", connector="erp", action="create_po_draft", args=po,
                                   mode="DRAFT", compensation=comp)
    assert count(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders WHERE status='DRAFT'") == 1
    res = await eng.cancel_job(job, reason="PM cancelled", requested_by="pm")
    assert res["status"] == "CANCELLED" and res["drafts_voided"] == [] and res["compensations_run"] == []
    assert res["drafts_left_in_place"] == [out["external_ref"]] and res["drafts_discarded_local"] == []
    assert count(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders WHERE status='DRAFT'") == 1
    assert count(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders WHERE status IN ('VOID','ISSUED')") == 0
    assert [r[4] for r in ledger_rows(tmp)] == ["COMMITTED"]


async def test_a_non_vendor_recipient_is_refused_before_any_mail_row_or_ledger_commit(world):
    eng, job, tmp = world
    bad = {"to_addrs": ["rfq@apex-gear-partners.sandbox.invalid"], "subject": "RFQ", "body_text": "x"}
    await approve_one(eng, job, "email", "send_rfq", bad, for_node="rfq_send:V-X")  # approved, but the provider guard still refuses
    with pytest.raises(ToolFailure, match="RECIPIENT_NOT_AN_ERP_VENDOR"):
        await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-X", connector="email", action="send_rfq", args=bad)
    assert count(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == 0
    assert all(r[4] != "COMMITTED" for r in ledger_rows(tmp))


class CrashAfterAct:
    """Production-order crash: the REAL provider acts under the key the ledger already recorded as PREPARED, then the
    process 'dies' before COMMITTED (a non-EngineError escapes ``ledger.side_effect`` and leaves the row PREPARED)."""

    def __init__(self, inner) -> None:
        self.inner, self.name = inner, inner.name
        self.armed = True

    async def act(self, action, args, *, idempotency_key, mode):
        out = await self.inner.act(action, args, idempotency_key=idempotency_key, mode=mode)
        if self.armed:
            raise RuntimeError("simulated crash after the provider acted, before COMMITTED")
        return out

    async def lookup(self, action, *, idempotency_key):
        return await self.inner.lookup(action, idempotency_key=idempotency_key)


async def test_production_order_prepared_then_act_then_crash_then_lookup_hit_reconciles(world):
    """#31 item 13: unlike the hand-built fixtures above (provider first, PREPARED second), this runs the ledger in its
    real order: PREPARED (+ receipt claim) is recorded BEFORE the provider acts, then the crash, then a lookup hit."""
    eng, job, tmp = world
    rfq = {"to_addrs": [VB], "subject": "RFQ production order", "body_text": "SYNTHETIC"}
    await approve_one(eng, job, "email", "send_rfq", rfq, for_node="rfq_send:V-B")
    real = eng.connectors["email"]
    eng.connectors["email"] = crashing = CrashAfterAct(real)
    seen_prepared = []
    orig_act = real.act

    async def spy(action, args, *, idempotency_key, mode):  # PREPARED must already be durable when the provider acts
        seen_prepared.append(ledger_rows(tmp)[-1][4])
        return await orig_act(action, args, idempotency_key=idempotency_key, mode=mode)
    real.act = spy
    with pytest.raises(RuntimeError, match="simulated crash"):
        await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=rfq)
    assert seen_prepared == ["PREPARED"]
    assert [r[4] for r in ledger_rows(tmp)] == ["PREPARED"] and count(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == 1
    crashing.armed = False
    out = await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=rfq)
    assert out["external_ref"] and commit_vias(tmp) == ["reconcile"]  # lookup hit: no second send
    assert count(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == 1
    assert [r[4] for r in ledger_rows(tmp)] == ["COMMITTED"]
