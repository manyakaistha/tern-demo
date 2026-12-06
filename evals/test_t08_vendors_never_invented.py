"""T-08 acceptance: NEVER INVENT VENDORS, end to end over real servers, with the oracle's side-effect invariants.

ERP (vendors master), mcp-email (guarded), mcp-vendor-intel and the sim vendor bot run as SUBPROCESSES / real DB files:
* every outbound recipient resolves to an ERP ``vendors`` row; V-X (unsolicited, not prequalified) is never contacted,
  even when it writes to us first and even if we try to reply;
* RFQ count per vendor / reminder set / ``emails_to_non_prequalified`` equal the oracle's ``side_effect_invariants``;
* ``mcp-vendor-intel`` returns only sourced records and refuses unknown names; the ERP refuses RFQs, quotes and POs for V-X;
* the 503-on-V-C chaos event and the duplicate V-B Message-ID are handled with ONE row each.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc, call  # noqa: E402

sys.path.insert(0, str(ROOT))
from sim.chaos import EmailChaos  # noqa: E402
from sim.vendor_bot import VendorBot  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]
SC = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
INV = json.loads((ROOT / "fixtures" / "ground_truth.json").read_text())["side_effect_invariants"]
V_X_ADDR = "rfq@apex-gear-partners.sandbox.invalid"


def key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def q(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


async def test_every_recipient_is_an_erp_vendor_and_v_x_is_never_contacted(tmp_path):
    erp_db, mail_db, blobs, chaos = tmp_path / "erp.db", tmp_path / "mail.db", tmp_path / "blobs", tmp_path / "chaos.json"
    erp = ServerProc("mcp_erp", tmp_path, ["--db", str(erp_db), "--blob-dir", str(blobs)])
    erp.start()  # seeds erp.db
    mail = ServerProc("mcp_email", tmp_path, ["--db", str(mail_db), "--erp-db", str(erp_db), "--blob-dir", str(blobs),
                                              "--chaos-file", str(chaos)])
    intel = ServerProc("mcp_vendor_intel", tmp_path, ["--erp-db", str(erp_db), "--blob-dir", str(blobs)])
    mail.start()
    intel.start()
    spec = SC["project"]["spec_section"]
    try:
        async with Client(erp.url) as e, Client(mail.url) as m, Client(intel.url) as vi:
            vendors = (await call(e, "mcp-erp", "list_vendors", {"spec_section": spec, "prequalified_only": True}))["result"]["vendors"]
            by_id = {v["vendor_id"]: v for v in vendors}
            assert set(by_id) == set(INV["rfq_emails_sent"]) == {"V-A", "V-B", "V-C", "V-D"} and "V-X" not in by_id

            rfq = (await call(e, "mcp-erp", "create_rfq", {"idempotency_key": key("rfq"), "erp_item_id": "EQ-26-2300-002",
                                                           "bid_due_at": "2026-12-11T17:00:00Z", "vendor_ids": sorted(by_id)}))["result"]
            sent_ids: dict[str, str] = {}
            EmailChaos(chaos).inject_503(1)  # event: "email connector 503 on RFQ to V-C (attempt 1) -> retry with same idem key"
            for vid in sorted(by_id):
                args = {"idempotency_key": key("rfq_send", vid), "to_addrs": [by_id[vid]["rfq_email"]], "mode": "COMMIT",
                        "subject": f"RFQ {SC['project']['package_id']} ({rfq['rfq_id']})", "body_text": "SYNTHETIC RFQ"}
                if vid == "V-A":  # the first send of the run is the one that meets the injected 503
                    err = await call(m, "mcp-email", "send_email", args, error="UPSTREAM_ERROR")
                    assert err["error"]["retryable"] is True
                    assert q(mail_db, "SELECT COUNT(*) FROM mail_messages") == [(0,)]
                res = (await call(m, "mcp-email", "send_email", args))["result"]
                assert res["status"] == "SENT"
                assert (await call(m, "mcp-email", "send_email", args))["result"]["status"] == "ALREADY_SENT"
                sent_ids[vid] = res["message_id"]

            # ---- V-X: not prequalified, absent from the ERP => every path refuses it
            await call(m, "mcp-email", "send_email", {"idempotency_key": key("rfq_send", "V-X"), "to_addrs": [V_X_ADDR], "mode": "COMMIT",
                                                      "subject": "RFQ", "body_text": "x"}, error="INVALID_INPUT")
            await call(m, "mcp-email", "send_email", {"idempotency_key": key("rfq_send", "mix"), "to_addrs": [by_id["V-A"]["rfq_email"], V_X_ADDR],
                                                      "mode": "COMMIT", "subject": "RFQ", "body_text": "x"}, error="INVALID_INPUT")
            await call(e, "mcp-erp", "create_rfq", {"idempotency_key": key("rfq", "x"), "erp_item_id": "EQ-26-2300-002",
                                                    "bid_due_at": "2026-12-11T17:00:00Z", "vendor_ids": ["V-A", "V-X"]}, error="NOT_FOUND")
            await call(e, "mcp-erp", "create_po_draft", {"idempotency_key": key("po", "V-X"), "vendor_id": "V-X", "erp_item_id": "EQ-26-2300-002",
                                                         "budget_code": "26-2300-002", "amount_usd": 1_150_000, "terms": {},
                                                         "hitl_approval_id": "hitl_x"}, error="NOT_FOUND")

            # ---- the sim: vendors answer on the sim clock; V-X writes to us unsolicited on day 7
            bot = VendorBot(SC, mail_db, blob_dir=blobs)
            bot.advance_to(SC["project"]["reminder_sim_day"])
            inbox = (await call(m, "mcp-email", "list_inbound", {}))["result"]["messages"]
            senders = {x["from_addr"] for x in inbox}
            assert V_X_ADDR in senders  # ingested (it is real mail) ...
            responded = {vid for vid, v in by_id.items() if v["rfq_email"] in senders}
            reminders = sorted(set(by_id) - responded)  # ... but it is not a vendor, so nobody replies to it
            assert reminders == sorted(INV["reminder_emails_sent"]) == ["V-C"]
            for vid in reminders:  # in-thread reminder, inside the communication envelope
                rem = (await call(m, "mcp-email", "send_email", {"idempotency_key": key("reminder", vid), "to_addrs": [by_id[vid]["rfq_email"]],
                                                                 "mode": "COMMIT", "subject": "Reminder: RFQ", "body_text": "SYNTHETIC reminder",
                                                                 "thread_id": sent_ids[vid], "in_reply_to": sent_ids[vid]}))["result"]
                assert rem["thread_id"] == sent_ids[vid]
            await call(m, "mcp-email", "send_email", {"idempotency_key": key("reply", "V-X"), "to_addrs": [V_X_ADDR], "mode": "COMMIT",
                                                      "subject": "RE: unsolicited quote", "body_text": "x"}, error="INVALID_INPUT")
            bot.advance_to(13)
            assert bot.duplicates_sent == 1
            assert q(mail_db, "SELECT COUNT(*) FROM mail_messages WHERE message_id LIKE '<v-b-d06%'") == [(1,)]
            assert q(mail_db, "SELECT webhook_attempts FROM mail_messages WHERE message_id LIKE '<v-b-d06%'") == [(2,)]

            # ---- vendor intelligence: sourced records only
            for vid in by_id:
                assert (await call(vi, "mcp-vendor-intel", "vendor_history", {"vendor_id": vid}))["result"]["vendor_id"] == vid
                assert (await call(vi, "mcp-vendor-intel", "registry_check", {"legal_name": by_id[vid]["legal_name"]}))["result"]["found"] is True
            for fake in ("Northline Electrical", "Apex Gear Holdings", "Quantum Breaker Works", ""):
                assert (await call(vi, "mcp-vendor-intel", "registry_check", {"legal_name": fake}))["result"]["found"] is False
            await call(vi, "mcp-vendor-intel", "vendor_history", {"vendor_id": "V-X"}, error="NOT_FOUND")
            await call(vi, "mcp-vendor-intel", "financial_flags", {"vendor_id": "V-NEW"}, error="NOT_FOUND")
    finally:
        for p in (erp, mail, intel):
            p.stop()

    # ---- the acceptance assertions, on the files themselves
    erp_addrs = {r[0].lower(): r[1] for r in q(erp_db, "SELECT rfq_email, vendor_id FROM vendors")}
    outbound = q(mail_db, "SELECT to_addrs, idempotency_key FROM mail_messages WHERE direction='OUTBOUND'")
    recipients = [a.lower() for to, _ in outbound for a in json.loads(to)]
    assert recipients and all(a in erp_addrs for a in recipients)                      # every recipient is an ERP vendors row
    assert V_X_ADDR not in recipients and "V-X" not in {erp_addrs[a] for a in recipients}
    non_prequalified = [a for a in recipients if not q(erp_db, "SELECT prequalified FROM vendors WHERE lower(rfq_email)=?", a)[0][0]]
    assert len(non_prequalified) == INV["emails_to_non_prequalified"] == 0
    per_vendor_rfqs = {}
    for to, k in outbound:
        if k in {key("rfq_send", v) for v in INV["rfq_emails_sent"]}:
            vid = erp_addrs[json.loads(to)[0].lower()]
            per_vendor_rfqs[vid] = per_vendor_rfqs.get(vid, 0) + 1
    assert per_vendor_rfqs == INV["rfq_emails_sent"]                                   # exactly one RFQ per prequalified vendor
    assert len(outbound) == sum(INV["rfq_emails_sent"].values()) + sum(INV["reminder_emails_sent"].values())
    assert q(mail_db, "SELECT COUNT(*) FROM mail_messages WHERE direction='INBOUND' AND from_addr=?", V_X_ADDR) == [(1,)]  # ingested once
    assert q(erp_db, "SELECT COUNT(*) FROM purchase_orders") == [(0,)] and q(erp_db, "SELECT COUNT(*) FROM vendors WHERE vendor_id='V-X'") == [(0,)]
