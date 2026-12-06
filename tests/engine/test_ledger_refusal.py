"""Issue #6: a connector that PERMANENTLY refuses an action (non-retryable error, e.g. mcp-email refusing a
recipient that is not an ERP vendor) must leave a terminal FAILED ledger row, fail the node without retry,
and never be re-sent on restart. Real harness.db + real sandbox mail.db."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import ledger
from amber_harness.clock import SystemClock
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
from gate_helpers import approve_effects, email_effect  # noqa: E402

pytestmark = pytest.mark.anyio
ALLOWED = {"rfq@northline.sandbox.invalid"}


class GuardedMail:
    """Real SandboxMail behind the same recipient guard mcp-email applies (refuses unknown recipients)."""

    name = "email"

    def __init__(self, mail: SandboxMail) -> None:
        self.mail, self.acts = mail, 0

    async def act(self, action, args, *, idempotency_key, mode):
        self.acts += 1
        bad = [a for a in args["to_addrs"] if a not in ALLOWED]
        if bad:
            raise EngineError("NOT_FOUND", f"recipient {bad} is not an ERP vendor", retryable=False)
        return await self.mail.act(action, args, idempotency_key=idempotency_key, mode=mode)

    async def lookup(self, action, *, idempotency_key):
        return await self.mail.lookup(action, idempotency_key=idempotency_key)


async def test_permanent_refusal_marks_ledger_failed_and_is_never_resent(tmp_path):
    mail = SandboxMail(tmp_path / "mail.db")
    guard = GuardedMail(mail)
    plan = {"nodes": [
        {"id": "rfq_send:V-X", "type": "email.send",
         "params": {"to_addrs": ["sales@apex-gear.example"], "subject": "RFQ", "action": "send_rfq"}},
        {"id": "rfq_send:V-A", "type": "email.send",
         "params": {"to_addrs": ["rfq@northline.sandbox.invalid"], "subject": "RFQ", "action": "send_rfq"}}]}
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": guard},
                 clock=SystemClock(), retry_base_seconds=0.01)
    await eng.start()
    try:
        job_id, _ = await eng.create_job(goal_text="ledger refusal regression", client_request_id="req-refusal-0001",
                                         goal_spec={"job_type": "generic", "objective": "t"})
        await eng.submit_plan(job_id, plan)
        await approve_effects(eng, job_id, [email_effect(["sales@apex-gear.example"], "RFQ", "", action="send_rfq",
                                         node_id="rfq_send:V-X"),
                                            email_effect(["rfq@northline.sandbox.invalid"], "RFQ", "", action="send_rfq",
                                         node_id="rfq_send:V-A")])
        await eng.run_until_quiescent()
    finally:
        await eng.close()
    c = sqlite3.connect(tmp_path / "harness.db")
    rows = dict(c.execute("SELECT node_id, status FROM idempotency_ledger").fetchall())
    assert rows == {"rfq_send:V-X": "FAILED", "rfq_send:V-A": "COMMITTED"}, rows
    err = c.execute("SELECT response_json FROM idempotency_ledger WHERE node_id='rfq_send:V-X'").fetchone()[0]
    assert "NOT_FOUND" in err
    node = c.execute("SELECT status FROM dag_nodes WHERE job_id=? AND node_id='rfq_send:V-X'", (job_id,)).fetchone()[0]
    assert node == "FAILED"
    assert c.execute("SELECT COUNT(*) FROM event_log WHERE job_id=? AND node_id='rfq_send:V-X'"
                     " AND event_type='NODE_RETRY_SCHEDULED'", (job_id,)).fetchone()[0] == 0
    assert guard.acts == 2  # V-X refused exactly once (no retry loop), V-A sent once
    sent = sqlite3.connect(tmp_path / "mail.db").execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0]
    assert sent == 1

    # restart: the FAILED key is terminal; nothing is looked up or re-sent
    eng2 = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": guard},
                  clock=SystemClock(), retry_base_seconds=0.01)
    await eng2.start()
    try:
        await eng2.run_until_quiescent()
        with pytest.raises(ledger.PermanentRefusal, match="was refused earlier"):
            await ledger.side_effect(eng2, job_id=job_id, node_id="rfq_send:V-X", connector="email",
                                     action="send_rfq", args={"to_addrs": ["sales@apex-gear.example"], "subject": "RFQ",
                                                              "body_text": ""})
    finally:
        await eng2.close()
        mail.close()
    assert guard.acts == 2
    assert sqlite3.connect(tmp_path / "harness.db").execute(
        "SELECT status FROM idempotency_ledger WHERE node_id='rfq_send:V-X'").fetchone()[0] == "FAILED"
