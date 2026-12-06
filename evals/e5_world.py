"""TEST SUPPORT for evals/test_e5_outbound_reconcile.py: a real engine + real SQLite + mock Gmail MCP world."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from amber_connectors_sdk.remote_mcp import RemoteMCPClient
from amber_harness import ledger
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import ApprovedMailConnector, HitlElicitationBridge, MailSend, ReceiptElicitationBridge
from amber_harness.receipts import effect_record
from amber_harness.store import HarnessStore
from mcp_gmail.sender import GmailOutboundConnector, SendJournal, render_packet

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e5_mock_servers import MockGmailSend  # noqa: E402
from gate_helpers import approve_effects  # noqa: E402

TO = ["buyer@vendor.example"]
ATTACHMENTS: dict[str, bytes] = {}


def q(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


class World:
    def __init__(self, tmp: Path, mock: MockGmailSend, eng: Engine, client: RemoteMCPClient, journal: SendJournal,
                 conn: GmailOutboundConnector, bridge) -> None:
        self.tmp, self.mock, self.eng, self.client, self.journal, self.conn, self.bridge = tmp, mock, eng, client, journal, conn, bridge
        self.job = ""
        self.token = "tok-1"

    @property
    def db(self) -> Path:
        return self.tmp / "harness.db"

    def ledger_rows(self) -> list[tuple]:
        return q(self.db, "SELECT node_id, status, external_ref FROM idempotency_ledger ORDER BY node_id")

    def packet(self, node: str, **kw):
        kw.setdefault("to", TO)
        kw.setdefault("subject", "Quote clarification")
        kw.setdefault("body_text", "Please confirm the lead time.")
        return render_packet(self.job, node, **kw)

    async def approve(self, node: str, p, mode: str = "COMMIT", connector: str = "gmail", resolved_by: str = "script:test"):
        return await approve_effects(self.eng, self.job, [effect_record(connector, "send_email", p.args(), mode)], for_node=node,
                                     key=f"ap-{node}-{p.correlation_id[:6]}", resolved_by=resolved_by)

    async def send(self, node: str, p, mode: str = "COMMIT"):
        return await ledger.side_effect(self.eng, job_id=self.job, node_id=node, connector="gmail", action="send_email",
                                        args=p.args(), mode=mode)

    def provider_send_requests(self) -> int:
        return sum(1 for t, _ in self.mock.http_seen if t == "send_message")

    async def close(self) -> None:
        await self.eng.close()
        self.journal.close()
        self.mock.stop()


async def make_world(tmp: Path, *, elicit: str | None = None, bridge: str = "receipt", timeout: float = 2.0, gate=None,
                     draft_only: bool = False, full_tools: bool = True) -> World:
    MockGmailSend.full_tools = full_tools
    try:
        mock = MockGmailSend()
    finally:
        MockGmailSend.full_tools = True
    mock.elicit = elicit
    mock.start()
    eng = Engine(HarnessStore(tmp / "harness.db"), handlers={**BUILTIN_HANDLERS, "mail.send": MailSend()}, connectors={},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    holder: dict = {}

    async def creds():
        return holder["w"].token

    hitl = HitlElicitationBridge(eng, timeout_s=20, poll_s=0.05)
    br = ReceiptElicitationBridge(eng, fallback=hitl) if bridge == "receipt" else (hitl if bridge == "hitl" else None)
    client = RemoteMCPClient("gmail", [mock.url], credentials=creds, elicitation=br, timeout_s=timeout, mode="legacy")
    journal = SendJournal(tmp / "send_journal.db")
    conn = GmailOutboundConnector(client, journal, attachment_source=lambda sha: ATTACHMENTS[sha], draft_only=draft_only)
    eng.connectors["gmail"] = ApprovedMailConnector(conn, eng, gate)
    job_id, _ = await eng.create_job(goal_text="e5", client_request_id="req-e5-0001",
                                     goal_spec={"job_type": "generic", "objective": "t"})
    w = World(tmp, mock, eng, client, journal, conn, br)
    w.job = job_id
    holder["w"] = w
    return w
