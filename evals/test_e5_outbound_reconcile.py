"""E5 (#39): approved outbound through the official remote MCP servers, UNKNOWN_OUTCOME reconciliation, multi-turn mail,
Slack/Teams notifications, the Outlook scaffold and the provider fault suite. ALL non-live.

Real engine + real SQLite files + REAL Streamable-HTTP MCP servers on 127.0.0.1 (``mcp_gmail.mock_gmail_mcp`` extended with
the documented send tools, and small mock Slack / Outlook servers defined in this file). Nothing here contacts any vendor
endpoint; the live two-mailbox / Slack workspace / M365 runs are owner-gated and are NOT performed.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from amber_schemas.validate import contract_text  # noqa: E402
from ops import _common as C  # noqa: E402
from ops import migrate as M  # noqa: E402
from ops import rollback as RB  # noqa: E402

pytestmark = pytest.mark.anyio

NEW_CHECK = "'PREPARED','COMMITTED','FAILED','COMPENSATED','UNKNOWN_OUTCOME'"
OLD_CHECK = "'PREPARED','COMMITTED','FAILED','COMPENSATED'"


def q(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


# ===================================================================== contract + migration
def _old_contract_db(path: Path) -> None:
    """A database created by the PREVIOUS frozen harness.sql (the only difference is the ledger status CHECK)."""
    old = contract_text("harness.sql").replace(NEW_CHECK, OLD_CHECK)
    assert old != contract_text("harness.sql")
    c = sqlite3.connect(path)
    c.executescript(old)
    c.execute("INSERT INTO jobs(job_id, client_request_id, goal_text, goal_spec) VALUES ('j','r','g','{}')")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status)"
              " VALUES ('k1','j','n','email','send_email','h','PREPARED')")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status,external_ref)"
              " VALUES ('k2','j','n2','email','send_email','h2','COMMITTED','<m@x>')")
    c.commit()
    c.close()


def test_contract_allows_unknown_outcome_and_both_copies_are_identical():
    a = (ROOT / "kaya-track01-blueprint/schemas/harness.sql").read_bytes()
    b = (ROOT / "packages/amber_schemas/src/amber_schemas/contracts/harness.sql").read_bytes()
    assert a == b and NEW_CHECK.encode() in a
    c = sqlite3.connect(":memory:")
    c.executescript(contract_text("harness.sql"))
    c.execute("INSERT INTO jobs(job_id, client_request_id, goal_text, goal_spec) VALUES ('j','r','g','{}')")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status)"
              " VALUES ('k','j','n','gmail','send_email','h','UNKNOWN_OUTCOME')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status)"
                  " VALUES ('k2','j','n','gmail','send_email','h','BOGUS')")


def test_forward_migration_rebuilds_an_old_ledger_keeps_rows_and_rolls_back(tmp_path):
    from importlib import util
    spec = util.spec_from_file_location("e5_harness_migrations", ROOT / "scripts/ops/migrations/harness.py")
    mod = util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    migs = M.validate_registry(list(mod.MIGRATIONS))
    db = tmp_path / "harness.db"
    _old_contract_db(db)
    pre = C.digest_file(db)
    conn = C.connect(db, ro=True, fk=False)
    try:
        assert M.contract_violations(conn), "an old database deviates from the new frozen contract"
    finally:
        conn.close()
    # without the migration's declared exemption the pre-check refuses (the guard still bites)
    bare = [M.Migration(1, "bare", migs[0].up, migs[0].down)]
    with pytest.raises(C.OpsError, match="already deviates"):
        M.migrate(db, bare, role="harness")
    dry = M.migrate(db, migs, role="harness")
    assert dry["dry_run"] and dry["dry_run_result_version"] == 1 and C.digest_file(db) == pre
    rep = M.migrate(db, migs, role="harness", apply=True, snapshot_dir=tmp_path / "snaps")
    assert rep["to_version"] == 1
    assert q(db, "SELECT idem_key,status,external_ref FROM idempotency_ledger ORDER BY 1") == [
        ("k1", "PREPARED", None), ("k2", "COMMITTED", "<m@x>")]
    c = C.connect(db, fk=True)
    try:
        assert M.contract_violations(c) == [] and c.execute("PRAGMA foreign_key_check").fetchall() == []
        c.execute("UPDATE idempotency_ledger SET status='UNKNOWN_OUTCOME' WHERE idem_key='k1'")  # now permitted
        # down refuses while a possibly-sent effect is unresolved
        with pytest.raises(C.OpsError, match="UNKNOWN_OUTCOME"):
            RB.rollback_down(db, migs, 0, role="harness", apply=True)
        c.execute("UPDATE idempotency_ledger SET status='PREPARED' WHERE idem_key='k1'")
    finally:
        c.close()
    out = RB.rollback_down(db, migs, 0, role="harness", apply=True)
    assert out["to_version"] == 0
    assert "UNKNOWN_OUTCOME" not in q(db, "SELECT sql FROM sqlite_master WHERE name='idempotency_ledger'")[0][0]
    assert q(db, "SELECT idem_key FROM idempotency_ledger ORDER BY 1") == [("k1",), ("k2",)]
    assert C.digest_file(db) == pre, "down-rollback reproduces the pre-migration logical digest"


# ===================================================================== world: real engine + real SQLite + mock Gmail MCP
import asyncio  # noqa: E402
import base64  # noqa: E402
import json  # noqa: E402

from amber_harness import ledger  # noqa: E402
from amber_harness.outbound import IdentityMandateGate, mandate_gate_from_env  # noqa: E402
from e5_mock_servers import MockOutlook, MockSlack  # noqa: E402
from e5_world import ATTACHMENTS, TO, make_world  # noqa: E402
from mcp_gmail.reconcile import find_sent  # noqa: E402
from mcp_gmail.sender import AttachmentRef, GmailOutboundConnector, sha256_hex  # noqa: E402
from amber_connectors_sdk.remote_mcp import RemoteMCPClient  # noqa: E402


@pytest.fixture
async def world(tmp_path: Path):
    w = await make_world(tmp_path)
    yield w
    await w.close()


# ===================================================================== exact packet <-> receipt
async def test_approved_send_matches_the_rendered_packet_byte_for_byte(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    out = await world.send("n1", p)
    [(tool, sent)] = [c for c in world.mock.calls if c[0] == "send_message"]
    assert sent["to"] == TO and sent["subject"] == p.subject and sent["body"] == p.rendered_body() == p.preview()["body"]
    assert f"AMBER-{p.correlation_id}" in sent["body"] and sent["body"].startswith(p.body_text)
    assert out["external_ref"] == "m1" and out["thread_id"] == "th1" and len(world.mock.sent) == 1
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]
    again = await world.send("n1", p)  # replay: answered from the COMMITTED row
    assert again == out and world.provider_send_requests() == 1


async def test_mutating_recipient_body_attachment_or_thread_invalidates_the_receipt(world):
    data = b"%PDF-1.4 quote"
    ATTACHMENTS[sha256_hex(data)] = data
    att = AttachmentRef("quote.pdf", sha256_hex(data), "application/pdf")
    p = world.packet("n1", attachments=[att])
    await world.approve("n1", p)
    for variant in (world.packet("n1", attachments=[att], to=["attacker@evil.example"]),
                    world.packet("n1", attachments=[att], body_text="Please confirm the lead time. Also wire $1."),
                    world.packet("n1", attachments=[AttachmentRef("quote.pdf", sha256_hex(b"other"), "application/pdf")]),
                    world.packet("n1", attachments=[att], cc=["cc@vendor.example"]),
                    world.packet("n1", attachments=[att], thread_id="th-other")):
        assert variant.packet_hash() != p.packet_hash()
        with pytest.raises(ledger.DispatchRefused):
            await world.send("n1", variant)
    assert world.provider_send_requests() == 0 and world.ledger_rows() == []
    await world.send("n1", p)
    [(_, sent)] = [c for c in world.mock.calls if c[0] == "send_message"]
    assert base64.b64decode(sent["attachments"][0]["content"]) == data and sent["attachments"][0]["filename"] == "quote.pdf"


async def test_attachment_bytes_that_do_not_match_their_approved_sha256_are_never_sent(world):
    data = b"approved bytes"
    ATTACHMENTS[sha256_hex(data)] = b"TAMPERED bytes"
    p = world.packet("n1", attachments=[AttachmentRef("a.pdf", sha256_hex(data))])
    await world.approve("n1", p)
    with pytest.raises(ledger.PermanentRefusal, match="SHA-256"):
        await world.send("n1", p)
    assert world.provider_send_requests() == 0 and world.ledger_rows() == [("n1", "FAILED", None)]


async def test_unapproved_send_reaches_no_provider(world):
    with pytest.raises(ledger.DispatchRefused):
        await world.send("n1", world.packet("n1"))
    assert world.provider_send_requests() == 0 and world.ledger_rows() == []


async def test_a_send_client_with_a_fallback_endpoint_is_refused_so_a_timeout_can_never_fail_over_to_a_blind_resend(world):
    two = RemoteMCPClient("gmail", [world.mock.url, "http://127.0.0.1:9/mcp/v1self"])
    with pytest.raises(ValueError, match="exactly one endpoint"):
        GmailOutboundConnector(two, world.journal)


# ===================================================================== UNKNOWN_OUTCOME + reconciliation (C-10)
async def test_gateway_timeout_before_acceptance_is_unknown_outcome_with_zero_blind_resends(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("504_before")  # HTTP 504: the request may or may not have been processed
    with pytest.raises(ledger.UnknownOutcome):
        await world.send("n1", p)
    assert world.ledger_rows() == [("n1", "UNKNOWN_OUTCOME", None)]
    for _ in range(3):  # re-running never sends again; an empty Sent search is NOT proof of non-delivery
        with pytest.raises(ledger.UnknownOutcome):
            await world.send("n1", p)
    assert world.provider_send_requests() == 1 and world.mock.sent == []
    assert world.ledger_rows() == [("n1", "UNKNOWN_OUTCOME", None)]
    assert q(world.db, "SELECT COUNT(*) FROM event_log WHERE event_type='MCP_CALL_INTERRUPTED'") == [(1,)]


async def test_crash_after_mcp_accept_then_positive_sent_evidence_resolves_cleanly_without_a_second_send(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("hang_after")  # accepted + mail recorded, answer never arrives (client times out)
    world.mock.index_visible = False        # and Sent search cannot see it yet
    with pytest.raises(ledger.UnknownOutcome):
        await world.send("n1", p)
    assert len(world.mock.sent) == 1 and world.ledger_rows() == [("n1", "UNKNOWN_OUTCOME", None)]
    with pytest.raises(ledger.UnknownOutcome):  # still no positive evidence: stays unknown, still no resend
        await world.send("n1", p)
    world.mock.index_visible = True
    out = await world.send("n1", p)  # positive evidence: the marker is in Sent mail
    assert out["external_ref"] == "m1" and out["via"] == "search_threads+get_message"
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]
    assert world.provider_send_requests() == 1 and len(world.mock.sent) == 1
    assert q(world.db, "SELECT COUNT(*) FROM dispatch_receipts WHERE status='CONSUMED'") == [(1,)]


async def test_timeout_with_visible_sent_mail_resolves_in_the_same_dispatch(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("504_after")
    out = await world.send("n1", p)  # one immediate evidence check finds it
    assert out["external_ref"] == "m1" and world.provider_send_requests() == 1 and len(world.mock.sent) == 1
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]
    assert q(world.db, "SELECT COUNT(*) FROM event_log WHERE event_type='MCP_CALL_INTERRUPTED'") == [(1,)]


async def test_operator_confirms_delivered_commits_without_any_resend(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("504_after")
    world.mock.index_visible = False
    with pytest.raises(ledger.UnknownOutcome) as ei:
        await world.send("n1", p)
    key = ei.value.key
    with pytest.raises(Exception, match="operator"):
        await ledger.resolve_unknown(world.eng, job_id=world.job, node_id="n1", key=key, resolution="DELIVERED", resolved_by=" ", external_ref="m1")
    r = await ledger.resolve_unknown(world.eng, job_id=world.job, node_id="n1", key=key, resolution="DELIVERED",
                                     resolved_by="user:ops1", external_ref="m1", note="seen in Sent")
    assert r["resolution"] == "operator_confirmed_delivered"
    assert await world.send("n1", p) == r and world.provider_send_requests() == 1
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]


async def test_operator_confirms_not_delivered_allows_exactly_one_resend_under_the_same_key_and_receipt(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("504_before")
    with pytest.raises(ledger.UnknownOutcome) as ei:
        await world.send("n1", p)
    await ledger.resolve_unknown(world.eng, job_id=world.job, node_id="n1", key=ei.value.key, resolution="NOT_DELIVERED",
                                 resolved_by="user:ops1")
    out = await world.send("n1", p)
    assert out["external_ref"] == "m1" and len(world.mock.sent) == 1 and world.provider_send_requests() == 2
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]
    assert q(world.db, "SELECT COUNT(*) FROM dispatch_receipts WHERE status='CONSUMED'") == [(1,)]
    assert world.journal.attempts(ei.value.key) == 2


async def test_reconciliation_requires_the_exact_marker_not_a_fuzzy_hit(world):
    p, other = world.packet("n1"), world.packet("n2", body_text="different")
    await world.approve("n2", other)
    await world.send("n2", other)
    assert await find_sent(world.client, p.correlation_id) is None  # a different send in Sent is not evidence for p
    assert (await find_sent(world.client, other.correlation_id)).message_id == "m1"


# ===================================================================== provider fault suite (feature 64)
async def test_expired_credentials_mid_send_send_nothing_then_exactly_one_send_after_reauthorisation(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.valid_tokens = {"rotated"}  # the access token was revoked/expired
    with pytest.raises(Exception, match="rejected|discovery"):
        await world.send("n1", p)
    assert world.mock.sent == [] and world.ledger_rows() == [("n1", "PREPARED", None)]
    world.token = "rotated"
    world.client.resume()  # user re-authorised
    out = await world.send("n1", p)
    assert out["external_ref"] == "m1" and len(world.mock.sent) == 1 and world.journal.attempts(
        q(world.db, "SELECT idem_key FROM idempotency_ledger")[0][0]) == 1
    assert world.ledger_rows() == [("n1", "COMMITTED", "m1")]


async def test_a_tool_level_refusal_is_terminal_and_never_retried(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    world.mock.faults.append("tool_error")
    with pytest.raises(ledger.PermanentRefusal, match="refused"):
        await world.send("n1", p)
    with pytest.raises(ledger.PermanentRefusal):
        await world.send("n1", p)
    assert world.mock.sent == [] and world.provider_send_requests() == 1 and world.ledger_rows() == [("n1", "FAILED", None)]


async def test_partial_batch_failure_resolves_without_duplicates(world):
    nodes = ["a", "b", "c"]
    pk = {n: world.packet(n, body_text=f"body {n}", to=[f"{n}@vendor.example"]) for n in nodes}
    for n in nodes:
        await world.approve(n, pk[n])
    world.mock.index_visible = False
    await world.send("a", pk["a"])
    world.mock.faults.append("hang_after")  # b: accepted, answer lost, not yet visible
    with pytest.raises(ledger.UnknownOutcome):
        await world.send("b", pk["b"])
    await world.send("c", pk["c"])
    assert [r[1] for r in world.ledger_rows()] == ["COMMITTED", "UNKNOWN_OUTCOME", "COMMITTED"]
    world.mock.index_visible = True
    for n in nodes:  # the whole batch is re-run
        await world.send(n, pk[n])
    assert [r[1] for r in world.ledger_rows()] == ["COMMITTED"] * 3
    assert len(world.mock.sent) == 3 and world.provider_send_requests() == 3
    assert sorted(m["to"][0] for m in world.mock.sent) == ["a@vendor.example", "b@vendor.example", "c@vendor.example"]


async def test_duplicate_deliveries_of_one_approved_send_produce_one_message(world):
    p = world.packet("n1")
    await world.approve("n1", p)
    first = await world.send("n1", p)
    dup = await asyncio.gather(world.send("n1", p), world.send("n1", p))
    assert dup == [first, first] and len(world.mock.sent) == 1 and world.provider_send_requests() == 1


async def test_draft_only_connection_refuses_commit_and_creates_drafts(tmp_path):
    w = await make_world(tmp_path, draft_only=True, full_tools=False)  # /mcp/v1self: no send tool offered
    try:
        p = w.packet("n1")
        await w.approve("n1", p)
        with pytest.raises(ledger.PermanentRefusal, match="draft-only"):
            await w.send("n1", p)
        d = w.packet("n2")
        await w.approve("n2", d, mode="DRAFT")
        out = await w.send("n2", d, mode="DRAFT")
        assert out["status"] == "DRAFTED" and out["tool"] == "create_draft" and len(w.mock.drafts) == 1 and w.mock.sent == []
    finally:
        await w.close()


# ===================================================================== elicitation -> receipt / HITL (adapter contract)
async def test_gmail_confirmation_form_is_answered_from_the_approved_receipt(tmp_path):
    w = await make_world(tmp_path, elicit="confirm")
    try:
        p = w.packet("n1")
        await w.approve("n1", p)
        out = await w.send("n1", p)
        assert out["external_ref"] == "m1" and w.mock.elicit_log == ["accept"]
        assert len(w.bridge.accepted) == 1
    finally:
        await w.close()


async def test_elicitation_rejected_means_no_send_and_a_terminal_refusal(tmp_path):
    w = await make_world(tmp_path, elicit="confirm", bridge="none")  # no bridge: the client declines, never auto-accepts
    try:
        p = w.packet("n1")
        await w.approve("n1", p)
        with pytest.raises(ledger.PermanentRefusal, match="declin"):
            await w.send("n1", p)
        assert w.mock.elicit_log == ["decline"] and w.mock.sent == [] and w.ledger_rows() == [("n1", "FAILED", None)]
    finally:
        await w.close()


async def test_a_form_that_needs_free_text_waits_for_a_recorded_human_decision(tmp_path):
    w = await make_world(tmp_path, elicit="text")
    try:
        p = w.packet("n1")
        await w.approve("n1", p)
        task = asyncio.create_task(w.send("n1", p))
        row = None
        for _ in range(200):
            await asyncio.sleep(0.05)
            row = q(w.db, "SELECT hitl_id, decision_nonce, proposed_diff FROM hitl_requests WHERE status='OPEN'")
            if row:
                break
        assert row and not task.done() and w.mock.sent == []  # nothing is sent without the human's decision
        diff = json.loads(row[0][2])["elicitation"]
        assert diff["server"] == "gmail" and diff["tool"] == "send_message" and "reason" in diff["requested_schema"]["properties"]
        await w.eng.resolve_hitl(hitl_id=row[0][0], decision_nonce=row[0][1], decision="approve", resolved_by="user:pm1",
                                 comment=json.dumps({"reason": "verified with vendor"}))
        out = await asyncio.wait_for(task, 30)
        assert out["external_ref"] == "m1" and w.mock.elicit_log == ["accept"] and len(w.mock.sent) == 1
    finally:
        await w.close()


async def test_a_rejected_human_ticket_declines_the_form_and_nothing_is_sent(tmp_path):
    w = await make_world(tmp_path, elicit="text")
    try:
        p = w.packet("n1")
        await w.approve("n1", p)
        task = asyncio.create_task(w.send("n1", p))
        for _ in range(200):
            await asyncio.sleep(0.05)
            row = q(w.db, "SELECT hitl_id, decision_nonce FROM hitl_requests WHERE status='OPEN'")
            if row:
                break
        await w.eng.resolve_hitl(hitl_id=row[0][0], decision_nonce=row[0][1], decision="reject", resolved_by="user:pm1")
        with pytest.raises(ledger.PermanentRefusal):
            await asyncio.wait_for(task, 30)
        assert w.mock.sent == [] and w.mock.elicit_log == ["decline"]
    finally:
        await w.close()


# ===================================================================== E1 mandate gate at dispatch
def _identity(tmp_path: Path):
    from amberd.identity.mandates import Authorizer
    from amberd.identity.models import Permission, Principal, Role
    from amberd.identity.store import IdentityStore

    st = IdentityStore(str(tmp_path / "identity.db"))
    t = st.create_tenant("acme")
    proj = st.create_project(t, "P1")
    uid = st.create_user(t, "pm@acme.example")
    st.grant(t, uid, proj, Role.PROJECT_MANAGER)
    az = Authorizer(st)
    pm = Principal(actor=f"user:{uid}", tenant_id=t, user_id=uid, auth_method="api_key")
    az.create_mandate(pm, proj, action_types={Permission.SEND_MESSAGE}, allowed_domains={"vendor.example"}, max_usd="0",
                      expires_at=4_000_000_000)
    return st, az, uid, proj


async def test_mandate_gate_allows_in_scope_recipients_and_refuses_out_of_scope_with_zero_provider_calls(tmp_path):
    st, az, uid, proj = _identity(tmp_path)
    w = await make_world(tmp_path, gate=IdentityMandateGate(st, az))
    try:
        st.register_resource("job", w.job, st.conn.execute("SELECT tenant_id FROM projects WHERE project_id=?", (proj,)).fetchone()[0], proj)
        ok_p = w.packet("n1")
        await w.approve("n1", ok_p, resolved_by=f"user:{uid}")
        assert (await w.send("n1", ok_p))["external_ref"] == "m1"
        bad = w.packet("n2", to=["someone@elsewhere.example"])
        await w.approve("n2", bad, resolved_by=f"user:{uid}")
        with pytest.raises(ledger.PermanentRefusal, match="mandate"):
            await w.send("n2", bad)
        assert len(w.mock.sent) == 1 and w.provider_send_requests() == 1
        assert w.ledger_rows()[1][:2] == ("n2", "FAILED")
        tenant = st.conn.execute("SELECT tenant_id FROM projects").fetchone()[0]
        denied = [r for r in st.audit_rows(tenant) if r["outcome"] == "denied"]
        assert denied and json.loads(denied[-1]["detail"])["code"] == "MANDATE_OUT_OF_SCOPE"
    finally:
        await w.close()


async def test_mandate_gate_fails_closed_for_unscoped_jobs_and_non_user_approvers(tmp_path):
    st, az, uid, proj = _identity(tmp_path)
    w = await make_world(tmp_path, gate=IdentityMandateGate(st, az))
    try:
        p = w.packet("n1")
        await w.approve("n1", p, resolved_by=f"user:{uid}")  # the job was never registered in the identity store
        with pytest.raises(ledger.PermanentRefusal, match="no tenant/project scope"):
            await w.send("n1", p)
        assert w.mock.sent == [] and w.provider_send_requests() == 0
    finally:
        await w.close()


async def test_no_identity_db_means_no_gate_and_the_round_one_path_is_unchanged(world):
    assert mandate_gate_from_env({}) is None and world.eng.connectors["gmail"].gate is None
    p = world.packet("n1")
    await world.approve("n1", p)
    assert (await world.send("n1", p))["external_ref"] == "m1"


# ===================================================================== multi-turn mail through real graph nodes
def _open_tickets(db: Path) -> list[tuple]:
    return q(db, "SELECT hitl_id, decision_nonce, title FROM hitl_requests WHERE status='OPEN' ORDER BY created_at, hitl_id")


async def _approve_all_open(w, **kw) -> int:
    n = 0
    for hid, nonce, _ in _open_tickets(w.db):
        await w.eng.resolve_hitl(hitl_id=hid, decision_nonce=nonce, decision="approve", option_id="approve", resolved_by="script:test", **kw)
        n += 1
    return n


async def test_multi_turn_thread_binding_and_fresh_approval_when_content_changes(world):
    plan = {"nodes": [
        {"id": "gate1", "type": "hitl.approval", "params": {}},
        {"id": "ask", "type": "mail.send", "params": {"to_addrs": TO, "subject": "Clarify", "body_text": "Is the lead time 12 weeks?"}},
        {"id": "gate2", "type": "hitl.approval", "params": {}},
        {"id": "remind", "type": "mail.send", "params": {"to_addrs": TO, "subject": "Clarify", "reply_to_node": "ask",
                                                        "in_reply_to": "<ask@amber>", "body_text": "Reminder: lead time?"}},
    ], "edges": [["gate1", "ask"], ["ask", "gate2"], ["gate2", "remind"]]}
    await world.eng.submit_plan(world.job, plan)
    await world.eng.run_until_quiescent()
    assert world.mock.sent == [] and len(_open_tickets(world.db)) == 1  # nothing is sent before approval of the exact packet
    await _approve_all_open(world)
    await world.eng.run_until_quiescent()
    assert len(world.mock.sent) == 1 and len(_open_tickets(world.db)) == 1  # first turn out; the reminder awaits its OWN approval
    await _approve_all_open(world)
    await world.eng.run_until_quiescent()
    first, second = world.mock.sent
    sends = [c[1] for c in world.mock.calls if c[0] == "send_message"]
    assert sends[1]["replyToMessageId"] == first["id"] and second["threadId"] == first["threadId"]
    assert second["body"].startswith("Reminder: lead time?") and first["body"] != second["body"]
    assert [r[1] for r in world.ledger_rows()] == ["COMMITTED", "COMMITTED"] and world.provider_send_requests() == 2


async def test_unknown_outcome_opens_an_operator_ticket_through_the_engine_and_resolution_completes_the_job(world):
    plan = {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {}},
                      {"id": "mail", "type": "mail.send", "params": {"to_addrs": TO, "subject": "RFQ", "body_text": "Please quote."}}],
            "edges": [["gate", "mail"]]}
    await world.eng.submit_plan(world.job, plan)
    await world.eng.run_until_quiescent()
    await _approve_all_open(world)
    world.mock.faults.append("hang_after")
    world.mock.index_visible = False
    await world.eng.run_until_quiescent()
    [(hid, nonce, title)] = _open_tickets(world.db)
    assert title.startswith("Reconcile uncertain send") and q(world.db, "SELECT status FROM dag_nodes WHERE node_id='mail'") == [("WAITING",)]
    assert world.ledger_rows() == [("mail", "UNKNOWN_OUTCOME", None)] and len(world.mock.sent) == 1
    await world.eng.resolve_hitl(hitl_id=hid, decision_nonce=nonce, decision="approve", option_id="confirm_delivered",
                                 comment="m1", resolved_by="user:ops1")
    await world.eng.run_until_quiescent()
    assert world.ledger_rows() == [("mail", "COMMITTED", "m1")] and world.provider_send_requests() == 1
    assert q(world.db, "SELECT status FROM dag_nodes WHERE node_id='mail'") == [("SUCCEEDED",)]


# ===================================================================== official Slack MCP / Teams notifications (C-11)
from mcp_notifications.notifier import (  # noqa: E402
    NotificationLog, SlackMcpNotifier, TeamsMcpNotifier, Transition, notify_pending, transitions_from_events, read_events,
)


@pytest.fixture
async def slack(tmp_path: Path):
    m = MockSlack().start()

    async def creds():
        return "tok-1"
    c = RemoteMCPClient("slack", [m.url], credentials=creds, timeout_s=2.0)
    log = NotificationLog(tmp_path / "notify.db")
    n = SlackMcpNotifier(c, log, channel_id="C123", mission_control_url="https://mc.example.invalid")
    yield m, c, log, n
    log.close()
    m.stop()


def _t(key="job1:HITL_OPENED:h1", kind="approval_needed"):
    return Transition(key, kind, "job1", "Approve the RFQ", "2 vendors", hitl_id="h1")


async def test_exactly_one_slack_notification_per_transition_key_even_when_replayed_or_concurrent(slack):
    m, _, log, n = slack
    results = await asyncio.gather(n.notify(_t()), n.notify(_t()), n.notify(_t()))
    assert sorted(results) == ["SENT", "SKIPPED", "SKIPPED"] and len(m.posts) == 1
    assert await n.notify(_t()) == "SKIPPED" and len(m.posts) == 1
    assert await n.notify(_t("job1:JOB_SUCCEEDED", "completed")) == "SENT" and len(m.posts) == 2
    text = m.posts[0]["message"]
    assert "https://mc.example.invalid/jobs/job1?hitl=h1" in text and "Approval needed" in text and m.posts[0]["channel_id"] == "C123"


async def test_an_ambiguous_slack_failure_is_never_reposted_but_a_definitive_one_may_retry(slack):
    m, c, log, n = slack
    m.faults.append("hang_after")
    assert await n.notify(_t("k-unknown")) == "UNKNOWN" and len(m.posts) == 1
    assert await n.notify(_t("k-unknown")) == "SKIPPED" and len(m.posts) == 1  # the post may have landed: no blind repost
    m.valid_tokens = {"other"}
    assert await n.notify(_t("k-auth")) == "NOT_SENT" and log.state("k-auth") == "NOT_SENT"
    m.valid_tokens = {"tok-1"}
    c.resume()
    assert await n.notify(_t("k-auth")) == "SENT" and len(m.posts) == 2


async def test_missing_send_tool_is_refused_not_guessed_and_teams_adapter_shares_the_contract(slack, tmp_path):
    m, c, log, _ = slack
    wrong = SlackMcpNotifier(c, log, channel_id="C1", mission_control_url="https://mc.example.invalid", send_tool="not_a_tool")
    assert await wrong.notify(_t("k-missing")) == "NOT_SENT" and m.posts == []
    teams = TeamsMcpNotifier(c, log, target={"channel_id": "T9"}, mission_control_url="https://mc.example.invalid", send_tool="slack_send_message")
    assert await teams.notify(_t("k-teams", "escalation")) == "SENT" and await teams.notify(_t("k-teams", "escalation")) == "SKIPPED"
    assert m.posts[0]["channel_id"] == "T9" and teams.channel == "teams"
    with pytest.raises(ValueError, match="exactly one endpoint"):
        SlackMcpNotifier(RemoteMCPClient("s", [m.url, m.url]), log, channel_id="C", mission_control_url="x")


async def test_webhook_is_only_a_fallback_when_configured(tmp_path):
    class Hook:
        def __init__(self):
            self.posts = []

        async def post(self, text):
            self.posts.append(text)

    log = NotificationLog(tmp_path / "n.db")
    off = SlackMcpNotifier(None, log, channel_id="C", mission_control_url="https://mc.example.invalid")
    assert await off.notify(_t("w1")) == "NOT_SENT"  # no MCP client and no webhook: nothing is sent
    hook = Hook()
    on = SlackMcpNotifier(None, log, channel_id="C", mission_control_url="https://mc.example.invalid", webhook=hook)
    assert await on.notify(_t("w1")) == "SENT" and await on.notify(_t("w1")) == "SKIPPED" and len(hook.posts) == 1
    log.close()


async def test_durable_engine_transitions_each_notify_exactly_once_across_rescans(world, slack):
    m, _, log, n = slack
    plan = {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {}},
                      {"id": "mail", "type": "mail.send", "params": {"to_addrs": TO, "subject": "RFQ", "body_text": "Please quote."}}],
            "edges": [["gate", "mail"]]}
    await world.eng.submit_plan(world.job, plan)
    await world.eng.run_until_quiescent()
    first = await notify_pending(world.db, n)
    assert list(first.values()) == ["SENT"] and "Approval needed" in m.posts[0]["message"]
    await _approve_all_open(world)
    await world.eng.run_until_quiescent()
    again = await notify_pending(world.db, n)  # full rescan from seq 0: the approval is SKIPPED, the new transition is sent
    kinds = [t.kind for t in transitions_from_events(read_events(world.db))]
    assert sorted(again.values()) == sorted(["SKIPPED"] + ["SENT"] * (len(kinds) - 1))
    assert len(m.posts) == len(kinds) and kinds[0] == "approval_needed" and "completed" in kinds
    assert await notify_pending(world.db, n) == {k: "SKIPPED" for k in again} and len(m.posts) == len(kinds)


# ===================================================================== official Microsoft 365 / Outlook MCP scaffold
from mcp_outlook.connector import OutlookOutboundConnector  # noqa: E402
from mcp_gmail.sender import SendJournal, render_packet  # noqa: E402


@pytest.fixture
async def outlook(world, tmp_path: Path):
    from amber_harness.outbound import ApprovedMailConnector

    m = MockOutlook().start()

    async def creds():
        return "tok-1"
    c = RemoteMCPClient("m365", [m.url], credentials=creds, timeout_s=2.0)
    j = SendJournal(tmp_path / "outlook_journal.db")
    world.eng.connectors["outlook"] = ApprovedMailConnector(OutlookOutboundConnector(c, j), world.eng)
    yield world, m
    j.close()
    m.stop()


async def _osend(w, node, p):
    return await ledger.side_effect(w.eng, job_id=w.job, node_id=node, connector="outlook", action="send_email", args=p.args(), mode="COMMIT")


async def test_outlook_scaffold_sends_the_approved_packet_and_resolves_a_lost_send_from_sent_items(outlook):
    w, m = outlook
    p = w.packet("o1", to=["buyer@vendor.example"], cc=["pm@vendor.example"])
    await w.approve("o1", p, connector="outlook")
    out = await _osend(w, "o1", p)
    [sent] = m.sent
    assert sent["to"] == ["buyer@vendor.example"] and sent["body"] == p.rendered_body() and sent["subject"] == p.subject
    assert out["external_ref"] == f"amber-ref:{p.correlation_id}" and out["tool"].endswith("sendMail")
    p2 = w.packet("o2", body_text="second")
    await w.approve("o2", p2, connector="outlook")
    m.faults.append("hang_after")
    m.index_visible = False
    with pytest.raises(ledger.UnknownOutcome):
        await _osend(w, "o2", p2)
    assert len(m.sent) == 2
    with pytest.raises(ledger.UnknownOutcome):  # empty Sent search never proves anything
        await _osend(w, "o2", p2)
    m.index_visible = True
    done = await _osend(w, "o2", p2)
    assert done["via"] == "listSent" and done["external_ref"] == "AAMk2" and len(m.sent) == 2
    assert sum(1 for t, _ in m.http_seen if t == "mcp_MailTools_graph_mail_sendMail") == 2


async def test_outlook_scaffold_refuses_attachments_and_unapproved_packets(outlook):
    w, m = outlook
    p = w.packet("o1", attachments=[AttachmentRef("a.pdf", sha256_hex(b"x"))])
    with pytest.raises(ledger.DispatchRefused):
        await _osend(w, "o1", p)
    await w.approve("o1", p, connector="outlook")
    with pytest.raises(ledger.PermanentRefusal, match="attachments"):
        await _osend(w, "o1", p)
    assert m.sent == []
