"""Exercise diagnostics against real persisted engine state and a faulting local provider."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.supervision import JobSupervision

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e5_world import make_world  # noqa: E402

pytestmark = pytest.mark.anyio


class Broken:
    node_type = "test.broken"
    version = "1"
    side_effecting = False

    async def run(self, ctx, params):
        raise ValueError("supplier file corrupt")


async def test_wait_failed_node_and_ack_persist_without_mutating_job(tmp_path):
    clock = SimClock()
    store = HarnessStore(tmp_path / "engine.db")
    engine = Engine(store, handlers={**BUILTIN_HANDLERS, "test.broken": Broken()}, clock=clock)
    await engine.start()
    try:
        job, _ = await engine.create_job(goal_text="Monitor supplier", client_request_id="one",
                                          goal_spec={"job_type": "generic", "objective": "Monitor"})
        await engine.submit_plan(job, {"nodes": [{"id": "clock", "type": "wait.timer", "params": {"after": {"days": 1}}},
                                                   {"id": "bad", "type": "test.broken", "params": {}, "max_attempts": 1}],
                                       "edges": []})
        await engine.run_until_quiescent()
        clock.advance(days=2)  # inspect before allowing the scheduler to wake this persisted wait
        sup = JobSupervision(engine, tmp_path / "incidents.db")
        before = await engine.job_state(job)
        state = await sup.inspect(job)
        kinds = {i["kind"]: i for i in state["incidents"]}
        assert {"failed_node", "overdue_wait"} <= kinds.keys()
        incident = kinds["failed_node"]
        assert incident["source_id"] == "bad" and "supplier file corrupt" in incident["summary"]
        assert kinds["overdue_wait"]["age_seconds"] == 86400
        with pytest.raises(ValueError):
            await sup.acknowledge(job, incident["incident_id"], " ", "")
        ack = await sup.acknowledge(job, incident["incident_id"], "ops:alice", "Investigating")
        assert ack["acknowledged_by"] == "ops:alice"
        after = await engine.job_state(job)
        assert before["last_event_seq"] == after["last_event_seq"]
        await engine.close()
        engine = Engine(HarnessStore(tmp_path / "engine.db"), handlers={**BUILTIN_HANDLERS, "test.broken": Broken()}, clock=clock)
        await engine.start()
        again = JobSupervision(engine, tmp_path / "incidents.db")
        saved = next(i for i in (await again.inspect(job))["incidents"] if i["incident_id"] == incident["incident_id"])
        assert saved["acknowledged_by"] == "ops:alice" and saved["acknowledgement_comment"] == "Investigating"
        other, _ = await engine.create_job(goal_text="Other", client_request_id="two",
                                            goal_spec={"job_type": "generic", "objective": "Other"})
        with pytest.raises(KeyError):
            await again.acknowledge(other, incident["incident_id"], "ops:alice", "")
        await engine.submit_plan(other, {"nodes": [{"id": "approval", "type": "hitl.approval", "params": {}}], "edges": []})
        await engine.run_until_quiescent()
        decision = next(i for i in (await again.inspect(other))["incidents"] if i["kind"] == "open_decision")
        assert decision["source_id"].startswith("hitl_") and decision["clock_basis"] == "wall"
    finally:
        await engine.close()


async def test_unknown_delivery_and_open_human_decision(tmp_path):
    world = await make_world(tmp_path, timeout=0.15)
    try:
        packet = world.packet("mail")
        await world.approve("mail", packet)
        world.mock.faults.append("hang_after")
        world.mock.index_visible = False
        from amber_harness.ledger import UnknownOutcome
        with pytest.raises(UnknownOutcome):
            await world.send("mail", packet)
        sup = JobSupervision(world.eng, tmp_path / "incidents.db")
        found = await sup.inspect(world.job)
        unknown = next(i for i in found["incidents"] if i["kind"] == "unknown_outcome")
        assert unknown["severity"] == "CRITICAL" and "do not resend" in unknown["next_action"].lower()
        assert len(world.mock.sent) == 1
        await sup.acknowledge(world.job, unknown["incident_id"], "ops:bob", "Checking provider")
        assert len(world.mock.sent) == 1 and world.ledger_rows()[0][1] == "UNKNOWN_OUTCOME"
    finally:
        await world.close()


async def test_expired_receipt_is_visible_until_fresh_approval(tmp_path):
    world = await make_world(tmp_path)
    try:
        plan = {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {}},
                          {"id": "mail", "type": "mail.send", "params": {"to_addrs": ["buyer@vendor.example"],
                                                                           "subject": "RFQ", "body_text": "Please quote."}}],
                "edges": [["gate", "mail"]]}
        await world.eng.submit_plan(world.job, plan)
        await world.eng.run_until_quiescent()
        ticket = (await world.eng.job_state(world.job))["open_hitl"][0]
        await world.eng.resolve_hitl(hitl_id=ticket["hitl_id"], decision_nonce=ticket["decision_nonce"],
                                     decision="approve", option_id="approve", resolved_by="user:reviewer")
        world.eng.clock.advance(hours=25)
        sup = JobSupervision(world.eng, tmp_path / "incidents.db")
        incident = next(i for i in (await sup.inspect(world.job))["incidents"] if i["kind"] == "stale_receipt")
        assert "expired" in incident["summary"] and incident["clock_basis"] == "engine"
        assert not world.mock.sent
    finally:
        await world.close()
