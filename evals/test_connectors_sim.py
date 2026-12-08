"""sim/vendor_bot.py and sim/chaos.py against a REAL mail.db: scripted replies on a sim clock, threading onto the RFQ the
mail system actually recorded, webhook re-delivery of a Message-ID, and the chaos control file."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sandbox_mail import SandboxMail

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sim.chaos import EmailChaos  # noqa: E402
from sim.vendor_bot import VendorBot  # noqa: E402

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]
SC = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
K = [f"{i:02d}".ljust(64, "a") for i in range(10)]


def q(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_script_is_derived_from_the_fixture_events(tmp_path):
    bot = VendorBot(SC, tmp_path / "mail.db", blob_dir=tmp_path / "b")
    events = [e for e in SC["events"] if e["type"] in ("VENDOR_EMAIL", "VENDOR_EMAIL_DUPLICATE")]
    assert [(s.sim_day, s.vendor_id, s.duplicate) for s in bot.script] == sorted(
        [(float(e["sim_day"]), e["vendor_id"], e["type"] == "VENDOR_EMAIL_DUPLICATE") for e in events], key=lambda t: t[0])
    dup = next(s for s in bot.script if s.duplicate)
    orig = next(s for s in bot.script if not s.duplicate and s.vendor_id == dup.vendor_id and s.sim_day == dup.sim_day)
    assert dup.message_id == orig.message_id  # a re-delivery carries the SAME Message-ID
    assert len({s.message_id for s in bot.script}) == len(bot.script) - 1


async def test_replies_arrive_on_the_sim_clock_threaded_onto_the_real_rfq(tmp_path):
    mail = SandboxMail(tmp_path / "mail.db")
    try:
        rfq = await mail.send_email(idempotency_key=K[0], to_addrs=["rfq@northline-electrical-supply.sandbox.invalid"],
                                    subject="RFQ", body_text="SYNTHETIC", mode="COMMIT")
        bot = VendorBot(SC, tmp_path / "mail.db", blob_dir=tmp_path / "blobs")
        assert bot.advance_to(2) == [] and q(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages WHERE direction='INBOUND'") == [(0,)]
        assert [m.split("-")[0] for m in bot.advance_to(5)] == ["<v", "<v"] and bot.clock.day == 5  # V-D (day 3) then V-A (day 5)
        va = q(tmp_path / "mail.db", "SELECT thread_id, in_reply_to, from_addr, delivered FROM mail_messages WHERE from_addr LIKE '%northline%'")
        assert va == [(rfq["thread_id"], rfq["message_id"], "rfq@northline-electrical-supply.sandbox.invalid", 1)]
        vd = q(tmp_path / "mail.db", "SELECT thread_id, in_reply_to FROM mail_messages WHERE from_addr LIKE '%ridgeway%'")
        assert vd[0][1] is None and vd[0][0].startswith("<v-d-d03")  # no RFQ went to V-D here: its own thread, not a forged reply
        before = q(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages")
        assert bot.advance_to(5) == [] and q(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == before  # idempotent
        with pytest.raises(ValueError):
            bot.advance_to(4)
        bot.advance_to(6)  # V-B quote + the duplicate delivery of it
        assert bot.duplicates_sent == 1
        assert q(tmp_path / "mail.db", "SELECT COUNT(*), MAX(webhook_attempts) FROM mail_messages WHERE from_addr LIKE '%tarnhollow%'") == [(1, 2)]
        for aid, in q(tmp_path / "mail.db", "SELECT eml_artifact_id FROM mail_inbound"):
            assert BlobStore(tmp_path / "blobs").exists(aid)
        bot.advance_to(13)
        inbound = q(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages WHERE direction='INBOUND' AND delivered=1")[0][0]
        assert inbound == sum(1 for e in SC["events"] if e["type"] == "VENDOR_EMAIL")
    finally:
        mail.close()


def test_chaos_control_file_roundtrip(tmp_path):
    c = EmailChaos(tmp_path / "chaos.json")
    assert c.remaining() == 0
    c.inject_503(3)
    assert c.remaining() == 3
    c.clear()
    assert c.remaining() == 0
