"""R1-M1b (issue #22): the verified dispatch gate (R-28) and the approval packet (R-29/R-59/R-30).

Real engine and ledger on real SQLite files, a real SandboxMail provider, and a counting ERP stand-in for the other
effect classes. Assertions are on provider rows, ledger rows and receipt rows, never on mocks.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import core, ledger
from amber_harness.clock import SimClock, iso
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import McpCall, po_effect
from amber_harness.store import HarnessStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_effects, approve_one, email_effect  # noqa: E402

pytestmark = pytest.mark.anyio
TO = ["bids@v-b.example"]


class CountingErp:
    """An ERP-shaped DRAFT connector that only counts act() calls (the gate must keep it at 0)."""

    name = "erp"

    def __init__(self) -> None:
        self.acts = 0
        self.seen: dict[str, dict] = {}

    async def act(self, action, args, *, idempotency_key, mode):
        self.acts += 1
        self.seen[idempotency_key] = {"external_ref": f"PO-{idempotency_key[:6]}"}
        return self.seen[idempotency_key]

    async def lookup(self, action, *, idempotency_key):
        return self.seen.get(idempotency_key)


def rows(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


@pytest.fixture
async def world(tmp_path: Path):
    mail, erp = SandboxMail(tmp_path / "mail.db"), CountingErp()
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": mail, "erp": erp},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    job_id, _ = await eng.create_job(goal_text="dispatch gate", client_request_id="req-gate-0001",
                                     goal_spec={"job_type": "generic", "objective": "t"})
    yield eng, job_id, tmp_path, erp
    await eng.close()
    mail.close()


def send(eng, job, node, args, mode="COMMIT"):
    return ledger.side_effect(eng, job_id=job, node_id=node, connector="email", action="send_email", args=args, mode=mode)


ARGS = {"to_addrs": TO, "subject": "RFQ", "body_text": "Please quote."}


async def test_a_plan_with_an_email_send_and_no_approval_is_refused_with_no_mail_and_no_ledger_rows(world):
    eng, job, tmp, _ = world
    await eng.submit_plan(job, {"nodes": [{"id": "rfq", "type": "email.send", "params": {**ARGS}}], "edges": []})
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM event_log WHERE event_type LIKE 'SIDE_EFFECT%'") == [(0,)]
    [(status, err)] = rows(tmp / "harness.db", "SELECT status, last_error FROM dag_nodes WHERE node_id='rfq'")
    assert status == "FAILED" and "dispatch refused" in err and "no receipt" in err


async def test_every_effect_class_is_gated_including_the_erp_draft(world):
    eng, job, tmp, erp = world
    po = {"vendor_id": "V-B", "amount_usd": 1_294_350, "terms": {"quote_rev": "B"}, "hitl_approval_id": "h"}
    with pytest.raises(ledger.DispatchRefused):
        await ledger.side_effect(eng, job_id=job, node_id="po", connector="erp", action="create_po_draft", args=po, mode="DRAFT")
    with pytest.raises(ledger.DispatchRefused):
        await send(eng, job, "rfq", ARGS)
    assert erp.acts == 0 and rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
    await approve_one(eng, job, "erp", "create_po_draft", po, "DRAFT", for_node="po")
    out = await ledger.side_effect(eng, job_id=job, node_id="po", connector="erp", action="create_po_draft", args=po, mode="DRAFT")
    assert out["external_ref"] and erp.acts == 1


async def test_an_approval_authorizes_only_the_exact_packet_it_showed(world):
    eng, job, tmp, _ = world
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    with pytest.raises(ledger.DispatchRefused):  # same recipient, body changed after the PM looked
        await send(eng, job, "rfq", {**ARGS, "body_text": "Please quote, and also wire $1."})
    with pytest.raises(ledger.DispatchRefused):  # same packet but in DRAFT/COMMIT mode the PM did not approve
        await send(eng, job, "rfq", ARGS, mode="DRAFT")
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    await send(eng, job, "rfq", ARGS)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]


async def test_an_approved_send_consumes_exactly_one_receipt_and_the_db_enforces_single_use(world):
    eng, job, tmp, _ = world
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    first = await send(eng, job, "rfq", ARGS)
    again = await send(eng, job, "rfq", ARGS)  # replay is answered from the COMMITTED row: no 2nd send, no 2nd receipt
    assert first == again
    [(rid, status, key, request_hash, packet_hash, approver, rev)] = rows(
        tmp / "harness.db", "SELECT receipt_id,status,consumed_idem_key,request_hash,packet_hash,approver,evidence_revision"
                            " FROM dispatch_receipts")
    assert status == "CONSUMED" and approver == "script:test" and packet_hash and rev
    assert rows(tmp / "harness.db", "SELECT idem_key, request_hash FROM idempotency_ledger") == [(key, request_hash)]
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    # a second node sending the identical packet has no receipt left to claim
    with pytest.raises(ledger.DispatchRefused):
        await send(eng, job, "rfq_dup", ARGS)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    # DB uniqueness: a receipt can never be bound to a second ledger key, nor two receipts to one key
    await approve_one(eng, job, "email", "send_email", {**ARGS, "subject": "other"}, for_node="rfq2")
    c = sqlite3.connect(tmp / "harness.db")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE dispatch_receipts SET status='CONSUMED', consumed_idem_key=? WHERE status='ACTIVE'", (key,))
    finally:
        c.close()


async def test_kill_after_prepare_then_restart_sends_once_and_reconciles_without_a_second_receipt(world):
    eng, job, tmp, _ = world
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    key = ledger.idem_key(job, "rfq", "send_email", ARGS)
    rh = ledger.request_hash("email", "send_email", ARGS, "COMMIT")
    # the first run died right after PREPARED (receipt consumed with it, the provider never called)
    await eng.store.tx(lambda c: ledger._prepare(  # noqa: SLF001
        c, key=key, job_id=job, node_id="rfq", connector="email", action="send_email", request_hash=rh,
        mode="COMMIT", compensation=None, now=iso(eng.clock.now())))  # engine clock, as ledger.side_effect passes
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    await send(eng, job, "rfq", ARGS)  # restart: lookup miss -> re-validates the SAME receipt, then acts once
    await send(eng, job, "rfq", ARGS)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    assert rows(tmp / "harness.db", "SELECT status, consumed_idem_key FROM dispatch_receipts") == [("CONSUMED", key)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(1,)]


async def test_a_prepared_row_that_never_consumed_a_receipt_cannot_dispatch_on_a_lookup_miss(world):
    eng, job, tmp, _ = world
    key = ledger.idem_key(job, "rfq", "send_email", ARGS)
    rh = ledger.request_hash("email", "send_email", ARGS, "COMMIT")
    c = sqlite3.connect(tmp / "harness.db")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,mode,status)"
              " VALUES (?,?,?,?,?,?,?,'PREPARED')", (key, job, "rfq", "email", "send_email", rh, "COMMIT"))
    c.commit()
    c.close()
    with pytest.raises(ledger.DispatchRefused, match="no receipt was consumed"):
        await send(eng, job, "rfq", ARGS)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]


async def test_a_lookup_hit_is_reconciliation_and_needs_no_receipt(world):
    eng, job, tmp, _ = world
    key = ledger.idem_key(job, "rfq", "send_email", ARGS)
    rh = ledger.request_hash("email", "send_email", ARGS, "COMMIT")
    await eng.connectors["email"].act("send_email", ARGS, idempotency_key=key, mode="COMMIT")  # already delivered
    c = sqlite3.connect(tmp / "harness.db")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,mode,status)"
              " VALUES (?,?,?,?,?,?,?,'PREPARED')", (key, job, "rfq", "email", "send_email", rh, "COMMIT"))
    c.commit()
    c.close()
    out = await send(eng, job, "rfq", ARGS)
    assert out["external_ref"] and rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    assert rows(tmp / "harness.db", "SELECT status FROM idempotency_ledger") == [("COMMITTED",)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]


async def test_cancel_and_expiry_each_invalidate_the_receipt(world):
    eng, job, tmp, _ = world
    db = tmp / "harness.db"
    await approve_one(eng, job, "email", "send_email", ARGS, for_node="rfq")
    eng.clock.advance(hours=25)  # R-60: the receipt expires on the engine's injectable clock, not the SQLite wall clock
    with pytest.raises(ledger.DispatchRefused, match="expired"):
        await send(eng, job, "rfq", ARGS)
    eng.clock.advance(hours=-25)
    await eng.cancel_job(job, reason="pm cancelled", requested_by="pm")  # the job is CANCELLED
    with pytest.raises(ledger.DispatchRefused, match="CANCELLED"):
        await send(eng, job, "rfq", ARGS)
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    assert rows(db, "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
    assert rows(db, "SELECT status FROM dispatch_receipts") == [("ACTIVE",)]  # refusals never consume


async def test_a_receipt_releases_only_the_node_it_was_minted_for(world):
    eng, job, tmp, _ = world
    await approve_effects(eng, job, [email_effect(TO, "RFQ", "Please quote.", node_id="rfq_a"),
                                     email_effect(TO, "RFQ", "Please quote.", node_id="rfq_b")], key="two")
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(2,)]  # identical effects, one receipt each
    args = {"to_addrs": TO, "subject": "RFQ", "body_text": "Please quote."}
    with pytest.raises(ledger.DispatchRefused):  # a node the approver never saw cannot spend them
        await send(eng, job, "rfq_c", args)
    await send(eng, job, "rfq_a", args)
    await send(eng, job, "rfq_b", args)
    assert rows(tmp / "harness.db", "SELECT COUNT(*), SUM(status='CONSUMED') FROM dispatch_receipts") == [(2, 2)]
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(2,)]


class TwoSends:
    """One node, two sequential sends, both in the approved packet; the connector gets invalidated mid-first-send."""

    node_type, version, side_effecting = "two.sends", "0.1.0", True
    MSGS = [(["a@x.example"], "s1", "b1"), (["b@x.example"], "s2", "b2")]

    async def preview(self, ctx, params, pending):
        await ctx.inputs()
        return [email_effect(*m) for m in self.MSGS]

    async def run(self, ctx, params):
        await ctx.inputs()
        out = []
        for m in self.MSGS:
            e = email_effect(*m)
            out.append((await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"]))["external_ref"])
        return {"sent": out}


async def test_invalidation_during_an_in_flight_dispatch_stops_the_remaining_sends(tmp_path):
    """Reviewer probe: approve -> the node starts sending -> a constraint patch lands during the first act (approval goes
    STALE, a new ticket opens) -> the second send must NOT consume its receipt."""

    class Mail:
        def __init__(self):
            self.acts, self.eng, self.job = [], None, None

        async def act(self, action, args, *, idempotency_key, mode):
            self.acts.append(args["to_addrs"])
            if len(self.acts) == 1:
                await self.eng.store.tx(lambda c: core.apply_constraint_patch(c, self.job, {"k": 2}, None))
            return {"external_ref": f"m{len(self.acts)}"}

        async def lookup(self, action, *, idempotency_key):
            return None

    mail = Mail()
    eng = Engine(HarnessStore(tmp_path / "h.db"), handlers={**BUILTIN_HANDLERS, "two.sends": TwoSends()},
                 connectors={"email": mail}, clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    try:
        job, _ = await eng.create_job(goal_text="x", client_request_id="req-inflight-0001",
                                      goal_spec={"job_type": "generic", "objective": "t", "k": 1})
        mail.eng, mail.job = eng, job
        await eng.submit_plan(job, {"nodes": [{"id": "d", "type": "derive", "params": {"constraints": ["k"]}},
                                              {"id": "a", "type": "hitl.approval"}, {"id": "s", "type": "two.sends"}],
                                    "edges": [["d", "a"], ["a", "s"]]})
        await eng.run_until_quiescent()
        [t] = (await eng.job_state(job))["open_hitl"]
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve", resolved_by="pm")
        await eng.run_until_quiescent()
        await eng.store.tx(lambda c: core.promote_ready(c, job))  # the patched evidence re-runs d, then the approval
        await eng.run_until_quiescent()
        assert mail.acts == [["a@x.example"]]  # exactly one went out; the second was refused after the invalidation
        db = tmp_path / "h.db"
        assert sorted(rows(db, "SELECT status FROM dispatch_receipts")) == [("ACTIVE",), ("CONSUMED",)]
        assert rows(db, "SELECT COUNT(*) FROM idempotency_ledger") == [(1,)]
        st = dict(rows(db, "SELECT status, COUNT(*) FROM hitl_requests GROUP BY status"))
        assert st.get("APPROVED") == 1 and st.get("OPEN") == 1  # the re-rendered ticket is open for a fresh decision
    finally:
        await eng.close()


async def test_edited_never_authorizes_and_approve_with_patch_re_renders_for_a_fresh_approval(world):
    eng, job, tmp, _ = world
    plan = {"nodes": [{"id": "hitl_rfq", "type": "hitl.approval", "params": {"title": "Approve RFQ"}},
                      {"id": "rfq", "type": "email.send", "params": {**ARGS}}], "edges": [["hitl_rfq", "rfq"]]}
    await eng.submit_plan(job, plan)
    await eng.run_until_quiescent()

    async def only_open():
        [t] = (await eng.job_state(job))["open_hitl"]
        return t

    t0 = await only_open()
    r = await eng.resolve_hitl(hitl_id=t0["hitl_id"], decision_nonce=t0["decision_nonce"], decision="edit",
                               resolved_by="pm", constraint_patch={"note": "tweak"})
    assert r["status"] == "EDITED"
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]
    t1 = await only_open()  # a fresh, re-rendered ticket asks again
    assert t1["hitl_id"] != t0["hitl_id"]
    r = await eng.resolve_hitl(hitl_id=t1["hitl_id"], decision_nonce=t1["decision_nonce"], decision="approve",
                               resolved_by="pm", constraint_patch={"note": "tweak2"})
    assert r["status"] == "EDITED"  # approve-with-patch is an edit: it never authorizes the original packet
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    t2 = await only_open()
    [packet] = json.loads(rows(tmp / "harness.db", "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?",
                               t2["hitl_id"])[0][0])["effects"]
    assert packet["to_addrs"] == TO and packet["subject"] == "RFQ" and packet["body"] == "Please quote."
    await eng.resolve_hitl(hitl_id=t2["hitl_id"], decision_nonce=t2["decision_nonce"], decision="approve", resolved_by="pm")
    await eng.run_until_quiescent()
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    assert rows(tmp / "harness.db", "SELECT status, approver FROM dispatch_receipts") == [("CONSUMED", "human:pm")]


async def test_a_rejected_approval_mints_nothing(world):
    eng, job, tmp, _ = world
    await eng.submit_plan(job, {"nodes": [{"id": "hitl_rfq", "type": "hitl.approval", "params": {"title": "Approve RFQ"}},
                                          {"id": "rfq", "type": "email.send", "params": {**ARGS}}],
                                "edges": [["hitl_rfq", "rfq"]]})
    await eng.run_until_quiescent()
    [t] = (await eng.job_state(job))["open_hitl"]
    await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="reject", resolved_by="pm")
    await eng.run_until_quiescent()
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]


async def test_a_gated_ticket_renders_recipients_subject_and_body_not_an_empty_diff(world):
    eng, job, tmp, _ = world
    await eng.submit_plan(job, {"nodes": [{"id": "hitl_rfq", "type": "hitl.approval", "params": {"title": "Approve RFQ"}},
                                          {"id": "rfq", "type": "email.send", "params": {**ARGS}}],
                                "edges": [["hitl_rfq", "rfq"]]})
    await eng.run_until_quiescent()
    [t] = (await eng.job_state(job))["open_hitl"]
    [e] = json.loads(rows(tmp / "harness.db", "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?",
                          t["hitl_id"])[0][0])["effects"]
    assert (e["to_addrs"], e["subject"], e["body"], e["mode"], e["node_id"]) == (TO, "RFQ", "Please quote.", "COMMIT", "rfq")
    assert e["request_hash"] == email_effect(TO, "RFQ", "Please quote.")["request_hash"]


def test_po_effect_carries_the_vendor_quote_price_not_the_leveled_total():
    rec = {"recommended_vendor": "V-B", "recommended_price_usd": 1_294_350, "owner_adders_usd": 24_000,
           "recommended_total_usd": 1_318_350, "recommended_terms": {"quote_rev": "B", "lead_time": {"raw": "44 wks"}}}
    e = po_effect(rec, "hitl_x", {"erp_item_id": "EQ-1", "budget_code": "26-2300-002"})
    assert e["args"]["amount_usd"] == e["amount_usd"] == 1_294_350 and e["leveled_total_usd"] == 1_318_350
    assert e["args"]["terms"] and e["args"]["hitl_approval_id"] == "hitl_x" and e["mode"] == "DRAFT"


@pytest.mark.parametrize("server,tool", [("mcp-vault", "vault_put"), ("mcp-vault", "vault_supersede"),
                                         ("mcp-erp", "create_po_draft"), ("mcp-email", "send_email"),
                                         ("mcp-notify", "post_summary"), ("mcp-erp", "a_new_write_tool")])
async def test_mcp_call_is_a_read_allowlist_so_writes_and_unknown_tools_are_refused(server, tool):
    with pytest.raises(EngineError, match="not an allowlisted read tool"):
        await McpCall({}).run(None, {"server": server, "tool": tool, "args": {}})  # type: ignore[arg-type]
