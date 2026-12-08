"""mcp-email on REAL mail.db / erp.db files: idempotent sends, recipient refusal, inbound cursor, chaos 503."""
from __future__ import annotations

import email
import hashlib
import hashlib
import json
import sqlite3
from email import policy
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.protocols import LedgeredConnector
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client
from mcp_erp.seed import seed_database

from mcp_email import inbound
from mcp_email.guard import GuardedMail, RecipientPolicy
from mcp_email.server import SERVER, build_server
from mcp_email.store import EmailStore

pytestmark = pytest.mark.anyio
K = [hashlib.sha256(f"mail-{i}".encode()).hexdigest() for i in range(20)]
ROOT = Path(__file__).resolve().parents[3]
VA = "rfq@northline-electrical-supply.sandbox.invalid"
VB = "rfq@tarnhollow-power-systems.sandbox.invalid"
VX = "rfq@apex-gear-partners.sandbox.invalid"


async def call(c: Client, tool: str, args: dict, *, error: str | None = None) -> dict:
    r = await c.call_tool(tool, args)
    sc = r.structured_content
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error and r.is_error, sc
        return sc
    assert sc["status"] == "OK", sc
    return sc["result"]


def send_args(key: str, to: list[str], **kw) -> dict:
    return {"idempotency_key": key, "to_addrs": to, "subject": "RFQ SWG-480V-DC02", "body_text": "SYNTHETIC RFQ body",
            "mode": "COMMIT", **kw}


@pytest.fixture
def env(tmp_path: Path):
    erp = tmp_path / "erp.db"
    seed_database(erp)
    mail = tmp_path / "mail.db"
    chaos = tmp_path / "chaos.json"
    store = EmailStore(mail, blob_dir=tmp_path / "blobs", erp_db=erp, chaos_file=chaos)
    yield store, mail, erp, chaos, tmp_path
    store.close()


def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_sim_epoch_is_the_fixture_rfq_issue_date():
    sc = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
    assert inbound.SIM_EPOCH.isoformat() == sc["project"]["rfq_issue_date"]


async def test_send_is_idempotent_and_lookup_survives_restart(env):
    store, mail, erp, chaos, tmp = env
    async with Client(build_server(store)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER])
        first = await call(c, "send_email", send_args(K[0], [VA]))
        second = await call(c, "send_email", send_args(K[0], [VA]))
        assert first["status"] == "SENT" and second["status"] == "ALREADY_SENT"
        assert first["message_id"] == second["message_id"] == f"<{hashlib.sha256(K[0].encode()).hexdigest()}@amber.local>"
        assert rows(mail, "SELECT COUNT(*), MIN(delivered), MAX(direction) FROM mail_messages WHERE direction='OUTBOUND'") == [(1, 1, "OUTBOUND")]
        assert rows(mail, "SELECT idempotency_key, to_addrs FROM mail_messages") == [(K[0], json.dumps([VA]))]
        assert (await call(c, "lookup_send", {"idempotency_key": K[1]})) == {"found": False}
        draft = await call(c, "send_email", send_args(K[2], [VB], mode="DRAFT"))
        assert draft["status"] == "DRAFTED" and rows(mail, "SELECT delivered FROM mail_messages WHERE idempotency_key=?", K[2]) == [(0,)]
    store.close()  # simulated crash: a fresh store on the same file still finds the earlier send
    again = EmailStore(mail, blob_dir=tmp / "blobs", erp_db=erp)
    try:
        async with Client(build_server(again)) as c:
            found = await call(c, "lookup_send", {"idempotency_key": K[0]})
            assert found == {"found": True, "message_id": first["message_id"], "status": "SENT"}
            replay = await call(c, "send_email", send_args(K[0], [VA]))
            assert replay["status"] == "ALREADY_SENT" and replay["message_id"] == first["message_id"]
            assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(2,)]
    finally:
        again.close()


async def test_recipients_must_resolve_to_an_erp_vendor(env):
    store, mail, erp, chaos, tmp = env
    async with Client(build_server(store)) as c:
        for i, to in enumerate([[VX], ["someone@example.invalid"], [VA, VX], ["rfq@northline-electrical-supply.sandbox.invalid.evil"],
                                [VA.replace("northline", "northlyne")]]):
            e = await call(c, "send_email", send_args(K[i], to), error="INVALID_INPUT")
            assert "RECIPIENT_NOT_AN_ERP_VENDOR" in e["error"]["message"]
            assert e["error"]["retryable"] is False
        assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(0,)]  # refusals wrote nothing
        assert (await call(c, "lookup_send", {"idempotency_key": K[0]})) == {"found": False}
        # case-insensitive match of a real vendor address is fine
        ok = await call(c, "send_email", send_args(K[10], [VA.upper()]))
        assert ok["status"] == "SENT"
        # a vendor that is no longer ACTIVE in the ERP is not contactable either
        conn = sqlite3.connect(erp)
        conn.execute("UPDATE vendors SET status='BLOCKED' WHERE vendor_id='V-B'")
        conn.commit()
        conn.close()
        await call(c, "send_email", send_args(K[11], [VB]), error="INVALID_INPUT")
        assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(1,)]


async def test_attachments_resolve_through_the_blob_store(env):
    store, mail, erp, chaos, tmp = env
    aid, _ = BlobStore(tmp / "blobs").put_bytes(b"SYNTHETIC drawing")
    async with Client(build_server(store)) as c:
        await call(c, "send_email", send_args(K[0], [VA], attachment_artifact_ids=["sha256:" + "a" * 64]), error="NOT_FOUND")
        assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        await call(c, "send_email", send_args(K[0], [VA], attachment_artifact_ids=[aid]))
        assert json.loads(rows(mail, "SELECT attachments FROM mail_messages")[0][0]) == [{"artifact_id": aid}]


async def test_chaos_503_is_retryable_and_writes_nothing_until_it_clears(env):
    store, mail, erp, chaos, tmp = env
    chaos.write_text(json.dumps({"fail_next": 2}))
    async with Client(build_server(store)) as c:
        for _ in range(2):
            e = await call(c, "send_email", send_args(K[0], [VA]), error="UPSTREAM_ERROR")
            assert e["error"]["retryable"] is True
            assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        ok = await call(c, "send_email", send_args(K[0], [VA]))  # SAME key after the outage
        assert ok["status"] == "SENT"
        assert (await call(c, "send_email", send_args(K[0], [VA])))["status"] == "ALREADY_SENT"
    assert json.loads(chaos.read_text())["fail_next"] == 0
    assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(1,)]


async def test_inbound_cursor_follows_delivery_order_and_dedupes_redelivery(env):
    store, mail, erp, chaos, tmp = env
    blobs = tmp / "blobs"
    sent = await store.send_email(send_args(K[0], [VA]))
    common = {"from_addr": VA, "to_addr": "procurement@amber.local"}
    # scheduled out of order: m_late is inserted FIRST but becomes deliverable AFTER m_early
    inbound.schedule_inbound(mail, message_id="<late@v-a>", subject="RE: RFQ", body_text="SYNTHETIC late reply",
                             in_reply_to=sent["message_id"], deliver_at_sim_day=5, blob_dir=blobs,
                             attachments=[{"filename": "quote.txt", "mime": "text/plain", "data": b"SYNTHETIC quote"}], **common)
    inbound.schedule_inbound(mail, message_id="<early@v-a>", subject="RE: RFQ", body_text="SYNTHETIC early reply",
                             in_reply_to=sent["message_id"], deliver_at_sim_day=3, blob_dir=blobs, **common)
    async with Client(build_server(store)) as c:
        assert (await call(c, "list_inbound", {})) == {"messages": [], "next_cursor": None}  # nothing delivered yet
        assert inbound.release_due(mail, 3, blob_dir=blobs) == ["<early@v-a>"]
        p1 = await call(c, "list_inbound", {})
        assert [m["message_id"] for m in p1["messages"]] == ["<early@v-a>"]
        m = p1["messages"][0]
        assert m["thread_id"] == sent["thread_id"] and m["in_reply_to"] == sent["message_id"]
        assert m["received_at"] == "2026-12-04T09:00:00Z"
        # the later-delivered, earlier-inserted message must NOT be skipped by a client already past the first one
        assert inbound.release_due(mail, 5, blob_dir=blobs) == ["<late@v-a>"]
        p2 = await call(c, "list_inbound", {"since_cursor": p1["next_cursor"]})
        assert [x["message_id"] for x in p2["messages"]] == ["<late@v-a>"]
        assert (await call(c, "list_inbound", {"since_cursor": p2["next_cursor"]}))["messages"] == []
        assert [x["message_id"] for x in (await call(c, "list_inbound", {"limit": 1}))["messages"]] == ["<early@v-a>"]
        assert len((await call(c, "list_inbound", {"thread_id": sent["thread_id"]}))["messages"]) == 2
        assert (await call(c, "list_inbound", {"thread_id": "<other>"}))["messages"] == []
        await call(c, "list_inbound", {"since_cursor": "not-a-cursor"}, error="INVALID_INPUT")
        # the .eml artifact is real, parseable, and round-trips the headers
        for msg in p2["messages"]:
            eml = email.message_from_bytes(BlobStore(blobs).get(msg["eml_artifact_id"]), policy=policy.default)
            assert eml["Message-ID"] == msg["message_id"] and eml["In-Reply-To"] == sent["message_id"]
            assert [p.get_filename() for p in eml.iter_attachments()] == ["quote.txt"]
        # webhook re-delivery of a known Message-ID: no new row, no new delivery, attempts bumped
        dup = inbound.deliver_inbound(mail, blob_dir=blobs, sim_day=6, message_id="<early@v-a>", subject="RE: RFQ",
                                      body_text="SYNTHETIC early reply", in_reply_to=sent["message_id"], **common)
        assert dup["duplicate"] is True
        assert rows(mail, "SELECT COUNT(*) FROM mail_messages WHERE message_id='<early@v-a>'") == [(1,)]
        assert rows(mail, "SELECT webhook_attempts FROM mail_messages WHERE message_id='<early@v-a>'") == [(2,)]
        assert rows(mail, "SELECT COUNT(*) FROM mail_inbound") == [(2,)]
        assert len((await call(c, "list_inbound", {}))["messages"]) == 2


def test_eml_bytes_are_deterministic():
    kw = dict(message_id="<x@v-a>", from_addr=VA, to_addrs=["procurement@amber.local"], subject="s", body_text="b",
              in_reply_to="<y@amber.local>", received_at="2026-12-04T09:00:00Z",
              attachments=[{"filename": "a.bin", "mime": "application/octet-stream", "data": b"\x00\x01"}])
    assert inbound.build_eml(**kw) == inbound.build_eml(**kw)


async def test_guarded_mail_is_a_ledgered_connector_act_then_lookup(env):
    store, mail, erp, chaos, tmp = env
    g = store.guarded
    assert isinstance(g, LedgeredConnector) and isinstance(g.mail, SandboxMail)
    assert await g.lookup("send_rfq", idempotency_key=K[0]) is None
    args = {"to_addrs": [VA], "subject": "RFQ", "body_text": "SYNTHETIC"}
    out = await g.act("send_rfq", args, idempotency_key=K[0], mode="COMMIT")
    again = await g.act("send_rfq", args, idempotency_key=K[0], mode="COMMIT")
    assert out["external_ref"] == again["external_ref"] == f"<{hashlib.sha256(K[0].encode()).hexdigest()}@amber.local>" and again["status"] == "ALREADY_SENT"
    found = await g.lookup("send_rfq", idempotency_key=K[0])
    assert found == {"message_id": out["message_id"], "status": "SENT", "external_ref": out["message_id"]}
    from amber_connectors_sdk.tools import ToolFailure
    with pytest.raises(ToolFailure):
        await g.act("send_rfq", {**args, "to_addrs": [VX]}, idempotency_key=K[1], mode="COMMIT")
    with pytest.raises(ValueError):
        await g.act("award", args, idempotency_key=K[2], mode="COMMIT")
    assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(1,)]


def test_open_policy_and_missing_erp_db(tmp_path):
    assert RecipientPolicy(None).check(["anyone@example.invalid"]) == []
    with pytest.raises(FileNotFoundError):
        RecipientPolicy(tmp_path / "missing.db")
    assert isinstance(GuardedMail(SandboxMail(tmp_path / "m.db"), RecipientPolicy(None)), LedgeredConnector)
