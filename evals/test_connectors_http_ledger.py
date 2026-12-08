"""The engine-to-HTTP adapter mapping, EXECUTED: the real Wave 1 ledger (``ledger.side_effect``) drives ``mcp-email`` and
``mcp-erp`` SUBPROCESSES through a ``LedgeredConnector`` that speaks MCP over Streamable HTTP. This is the reference
mapping the coordinator's cross-server E2E (Issue #4) can lift; it is documented in ``servers/mcp_email/README.md`` and
``servers/mcp_erp/README.md``.

Mapping used here (and what it proves):
* email ``act``   -> tool ``send_email`` {idempotency_key, mode, ...args}; ``external_ref = result.message_id``
* email ``lookup``-> tool ``lookup_send`` {idempotency_key}; ``found=false`` -> ``None``
* tool ERROR with ``retryable=true`` -> ``ConnectorUnavailable`` (the ledger retries with the SAME key)
* erp ``act``     -> the same-named tool + ``idempotency_key``; ``external_ref`` = po_number / rfq_id / quote_id / submittal_id
* erp ``lookup``  -> ``lookup_effect``: reconcile uses the stored ERP effect after a subprocess restart.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from amber_connectors_sdk.protocols import ConnectorUnavailable, LedgeredConnector
from amber_harness import ledger
from amber_harness.clock import SimClock, iso
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from mcp import Client
from mcp_erp.seed import seed_database

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402
from test_connectors_harness import ROOT, ServerProc  # noqa: E402

sys.path.insert(0, str(ROOT))
from sim.chaos import EmailChaos  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]
SEND_ACTIONS = {"send_email", "send_rfq", "reminder", "clarify", "notify"}
ERP_REF = {"create_po_draft": "po_number", "void_po": "po_number", "create_rfq": "rfq_id", "record_quote": "quote_id",
           "update_submittal": "submittal_id"}


class HttpConnector:
    """Reference ``LedgeredConnector`` over Streamable HTTP (one short-lived client per call: survives server restarts)."""

    def __init__(self, name: str, proc: ServerProc, server: str) -> None:
        self.name, self.proc, self.server = name, proc, server
        self.calls = []

    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(tool)
        async with Client(self.proc.url) as c:
            r = await c.call_tool(tool, args, read_timeout_seconds=30)
        sc = r.structured_content
        assert sc is not None, r.content
        if sc["status"] == "ERROR":
            err = sc["error"]
            if err.get("retryable"):
                raise ConnectorUnavailable(err["message"])
            raise EngineError(err["code"], err["message"])
        return sc["result"]

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if self.name == "email":
            assert action in SEND_ACTIONS, action
            out = await self._call("send_email", {**args, "idempotency_key": idempotency_key, "mode": mode})
            return {**out, "external_ref": out["message_id"]}
        extra = {"mode": mode} if action == "update_submittal" else {}
        out = await self._call(action, {**args, **extra, "idempotency_key": idempotency_key})
        return {**out, "external_ref": out[ERP_REF[action]]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        if self.name != "email":
            out = await self._call("lookup_effect", {"action": action, "idempotency_key": idempotency_key})
            if not out["found"]:
                return None
            return {**out, ERP_REF[action]: out["external_ref"]}
        out = await self._call("lookup_send", {"idempotency_key": idempotency_key})
        return {**out, "external_ref": out["message_id"]} if out["found"] else None


async def prepared_then_acted(eng: Engine, job: str, node: str, conn: str, action: str, args: dict, mode: str) -> str:
    """The crash window: the provider already acted, the ledger only says PREPARED. Returns the idempotency key."""
    key = ledger.idem_key(job, node, action, args)
    rh = ledger.sha256_hex(ledger.canonical({"connector": conn, "action": action, "args": args, "mode": mode}))
    await approve_one(eng, job, conn, action, args, mode, for_node=node)  # the first dispatch needed (and consumed) an approved receipt
    await eng.connectors[conn].act(action, args, idempotency_key=key, mode=mode)
    await eng.store.tx(lambda c: ledger._prepare(c, key=key, job_id=job, node_id=node, connector=conn, action=action,  # noqa: SLF001
                                                 request_hash=rh, mode=mode, compensation=None, now=iso(eng.clock.now())))
    return key


def q(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def vias(tmp: Path) -> list[str]:
    return [json.loads(r[0])["via"] for r in q(tmp / "harness.db", "SELECT payload FROM event_log WHERE event_type='SIDE_EFFECT_COMMITTED' ORDER BY seq")]


@pytest.fixture
async def world(tmp_path: Path):
    erp_db, mail_db, blobs, chaos = tmp_path / "erp.db", tmp_path / "mail.db", tmp_path / "blobs", tmp_path / "chaos.json"
    seed_database(erp_db)
    mail = ServerProc("mcp_email", tmp_path, ["--db", str(mail_db), "--erp-db", str(erp_db), "--blob-dir", str(blobs), "--chaos-file", str(chaos)])
    erp = ServerProc("mcp_erp", tmp_path, ["--db", str(erp_db), "--blob-dir", str(blobs)])
    mail.start()
    erp.start()
    conns = {"email": HttpConnector("email", mail, "mcp-email"), "erp": HttpConnector("erp", erp, "mcp-erp")}
    assert all(isinstance(c, LedgeredConnector) for c in conns.values())
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors=conns, clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    job, _ = await eng.create_job(goal_text="http ledger contract", client_request_id="req-http-ledger-1", goal_spec={"job_type": "generic", "objective": "t"})
    yield eng, job, tmp_path, mail, erp, EmailChaos(chaos)
    await eng.close()
    mail.stop()
    erp.stop()


VB = "rfq@tarnhollow-power-systems.sandbox.invalid"
RFQ = {"to_addrs": [VB], "subject": "RFQ SWG-480V-DC02", "body_text": "SYNTHETIC RFQ"}
PO = {"vendor_id": "V-B", "erp_item_id": "EQ-26-2300-002", "budget_code": "26-2300-002", "amount_usd": 1_294_350, "terms": {},
      "hitl_approval_id": "hitl_award_1"}


async def test_email_over_http_through_the_real_ledger_incl_503_crash_and_refusal(world):
    eng, job, tmp, mail, erp, chaos = world
    await approve_one(eng, job, "email", "send_rfq", RFQ, for_node="rfq_send:V-B")
    await approve_one(eng, job, "email", "reminder", {**RFQ, "subject": "Reminder RFQ"}, for_node="reminder:V-B")
    await approve_one(eng, job, "email", "send_rfq", {**RFQ, "to_addrs": ["rfq@apex-gear-partners.sandbox.invalid"]},
                      for_node="rfq_send:V-X")
    a = await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=RFQ)
    b = await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=RFQ)
    assert a == b and a["external_ref"].startswith("<") and q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]

    # 503 on the first attempt: ConnectorUnavailable (retryable) leaves PREPARED; the retry reconciles (lookup: not found) then acts
    chaos.inject_503(1)
    args2 = {**RFQ, "subject": "Reminder RFQ"}
    with pytest.raises(ConnectorUnavailable):
        await ledger.side_effect(eng, job_id=job, node_id="reminder:V-B", connector="email", action="reminder", args=args2)
    assert q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    r = await ledger.side_effect(eng, job_id=job, node_id="reminder:V-B", connector="email", action="reminder", args=args2)
    assert r["status"] == "SENT" and q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(2,)]

    # crash window + a real SIGKILL/restart of the mail server: reconcile finds the send through lookup_send, act() is not repeated
    args3 = {**RFQ, "subject": "Clarification"}
    key = await prepared_then_acted(eng, job, "clarify:V-B", "email", "clarify", args3, "COMMIT")
    mail.kill9()
    mail.start()
    out = await ledger.side_effect(eng, job_id=job, node_id="clarify:V-B", connector="email", action="clarify", args=args3)
    assert out["external_ref"] == f"<{hashlib.sha256(key.encode()).hexdigest()}@amber.local>" and out["status"] == "SENT"
    assert vias(tmp)[-1] == "reconcile" and q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(3,)]

    # never invent vendors, through the ledger: refused (non-retryable), nothing sent, ledger entry never COMMITTED
    refused = {"job_id": job, "node_id": "rfq_send:V-X", "connector": "email", "action": "send_rfq",
               "args": {**RFQ, "to_addrs": ["rfq@apex-gear-partners.sandbox.invalid"]}}
    with pytest.raises(ledger.PermanentRefusal) as e:
        await ledger.side_effect(eng, **refused)
    assert e.value.code == "INVALID_INPUT" and "RECIPIENT_NOT_AN_ERP_VENDOR" in str(e.value)
    assert q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(3,)]
    [(status, response)] = q(tmp / "harness.db", "SELECT status, response_json FROM idempotency_ledger WHERE node_id='rfq_send:V-X'")
    assert status == "FAILED" and json.loads(response)["error"]["code"] == "INVALID_INPUT"
    calls = list(eng.connectors["email"].calls)
    with pytest.raises(ledger.PermanentRefusal, match="was refused earlier"):
        await ledger.side_effect(eng, **refused)
    assert eng.connectors["email"].calls == calls  # no lookup and no second send over HTTP
    assert q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(3,)]


async def test_erp_over_http_through_the_real_ledger_lookup_reconciles_without_replaying_create(world):
    eng, job, tmp, mail, erp, chaos = world
    await approve_one(eng, job, "erp", "create_po_draft", PO, "DRAFT", for_node="po_draft")
    await approve_one(eng, job, "erp", "create_po_draft", {**PO, "vendor_id": "V-X"}, "DRAFT", for_node="po_x")
    first = await ledger.side_effect(eng, job_id=job, node_id="po_draft", connector="erp", action="create_po_draft", args=PO, mode="DRAFT")
    assert first == await ledger.side_effect(eng, job_id=job, node_id="po_draft", connector="erp", action="create_po_draft", args=PO, mode="DRAFT")
    assert first["external_ref"] == "PO-DC02-000123" and first["status"] == "DRAFT"

    # crash window for a second award attempt (different node): PO exists, ledger PREPARED, ERP server killed and restarted.
    po2 = {**PO, "vendor_id": "V-C", "amount_usd": 1_329_000}
    await prepared_then_acted(eng, job, "po_draft2", "erp", "create_po_draft", po2, "DRAFT")
    erp.kill9()
    erp.start()
    out = await ledger.side_effect(eng, job_id=job, node_id="po_draft2", connector="erp", action="create_po_draft", args=po2, mode="DRAFT")
    assert out["external_ref"] == out["po_number"] == "PO-DC02-000124" and out["status"] == "DRAFT"
    assert eng.connectors["erp"].calls[-1] == "lookup_effect"
    assert q(tmp / "erp.db", "SELECT po_number, status FROM purchase_orders ORDER BY 1") == [("PO-DC02-000123", "DRAFT"), ("PO-DC02-000124", "DRAFT")]
    assert q(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders WHERE status='ISSUED'") == [(0,)]

    # a V-X award is refused by the ERP itself (typed, non-retryable) and leaves no row
    with pytest.raises(ledger.PermanentRefusal) as e:
        await ledger.side_effect(eng, job_id=job, node_id="po_x", connector="erp", action="create_po_draft",
                                 args={**PO, "vendor_id": "V-X"}, mode="DRAFT")
    assert e.value.code == "NOT_FOUND" and q(tmp / "erp.db", "SELECT COUNT(*) FROM purchase_orders") == [(2,)]


async def test_http_production_order_prepared_then_act_then_crash_then_lookup_hit(world):
    """#31 item 13: the ledger's real order over HTTP: PREPARED recorded first, the provider acts, the process crashes
    before COMMITTED, the restart finds the send through lookup_send (no second email)."""
    eng, job, tmp, mail, erp, chaos = world
    args = {**RFQ, "subject": "Production order"}
    await approve_one(eng, job, "email", "send_rfq", args, for_node="rfq_send:V-B")
    real = eng.connectors["email"]
    orig_act, armed, seen = real.act, [True], []

    async def crashing_act(action, a, *, idempotency_key, mode):
        seen.append(q(tmp / "harness.db", "SELECT status FROM idempotency_ledger WHERE idem_key=?", idempotency_key))
        out = await orig_act(action, a, idempotency_key=idempotency_key, mode=mode)
        if armed[0]:
            raise RuntimeError("simulated crash after the provider acted, before COMMITTED")
        return out
    real.act = crashing_act
    with pytest.raises(RuntimeError, match="simulated crash"):
        await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=args)
    assert seen == [[("PREPARED",)]]  # PREPARED was durable BEFORE the provider acted
    assert q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    armed[0] = False
    out = await ledger.side_effect(eng, job_id=job, node_id="rfq_send:V-B", connector="email", action="send_rfq", args=args)
    assert out["status"] == "SENT" and vias(tmp) == ["reconcile"]
    assert q(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    assert q(tmp / "harness.db", "SELECT status FROM idempotency_ledger") == [("COMMITTED",)]
