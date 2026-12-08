"""Wave 2 / brief 3 e2e: a REAL ``mcp.Client`` over Streamable HTTP against a SUBPROCESS of each connector server
(harness: ``test_connectors_harness.py``). Oracle comparisons live in ``test_t09_schedule_*`` / ``test_t08_vendors_*``."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import KEY, ROOT, ServerProc, assert_contract_schemas, call, rows  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


# =============================================================================================== mcp-erp
async def test_erp_over_http_survives_sigkill(tmp_path):
    db, blobs = tmp_path / "erp.db", tmp_path / "blobs"
    srv = ServerProc("mcp_erp", tmp_path, ["--db", str(db), "--blob-dir", str(blobs)])
    srv.start()
    po = {"idempotency_key": KEY[0], "vendor_id": "V-B", "erp_item_id": "EQ-26-2300-002", "budget_code": "26-2300-002",
          "amount_usd": 1_294_350, "terms": {"basis": "SYNTHETIC"}, "hitl_approval_id": "hitl_award_001"}
    try:
        async with Client(srv.url) as c:
            await assert_contract_schemas(c, "mcp-erp")
            v = (await call(c, "mcp-erp", "list_vendors", {"spec_section": "26 23 00"}))["result"]["vendors"]
            assert [x["vendor_id"] for x in v] == ["V-A", "V-B", "V-C", "V-D"] and all(x["rfq_email"] for x in v)
            lookup = {"action": "create_po_draft", "idempotency_key": KEY[0]}
            assert (await call(c, "mcp-erp", "lookup_effect", lookup))["result"] == {"found": False}
            await call(c, "mcp-erp", "create_po_draft", {k: v for k, v in po.items() if k != "hitl_approval_id"},
                       error="INVALID_INPUT")
            first = (await call(c, "mcp-erp", "create_po_draft", po))["result"]
            again = (await call(c, "mcp-erp", "create_po_draft", po))["result"]
            assert first["created"] is True and again == {**first, "created": False}
            await call(c, "mcp-erp", "create_po_draft", {**po, "idempotency_key": KEY[1], "vendor_id": "V-X"}, error="NOT_FOUND")
            assert (await call(c, "mcp-erp", "get_budget", {"budget_code": "26-2300-002"}))["result"]["committed_usd"] == 0
        srv.kill9()
        srv.start()  # restart on the same files: seed must not wipe the PO
        async with Client(srv.url) as c:
            replay = (await call(c, "mcp-erp", "create_po_draft", po))["result"]
            assert replay == {**first, "created": False}
            voided = (await call(c, "mcp-erp", "void_po", {"idempotency_key": KEY[2], "create_idempotency_key": KEY[0],
                                                          "reason": "award superseded"}))["result"]
            assert voided == {"po_number": first["po_number"], "status": "VOID"}
            assert (await call(c, "mcp-erp", "lookup_effect", lookup))["result"] == {
                "found": True, "external_ref": first["po_number"], "status": "VOID"}
            sub = (await call(c, "mcp-erp", "list_submittals", {"status_not_in": ["APPROVED", "APPROVED_AS_NOTED"],
                                                               "due_before": "2027-02-22"}))["result"]["submittals"]
            assert len(sub) == 9
            await call(c, "mcp-erp", "get_budget", {"budget_code": "nope"}, error="NOT_FOUND")
    finally:
        srv.stop()
    assert rows(db, "SELECT po_number, status, COUNT(*) FROM purchase_orders") == [(first["po_number"], "VOID", 1)]


# =============================================================================================== mcp-email
async def test_email_over_http_idempotent_guarded_and_crash_safe(tmp_path):
    from mcp_erp.seed import seed_database

    sys.path.insert(0, str(ROOT))
    from sim.chaos import EmailChaos
    from sim.vendor_bot import VendorBot

    erp, mail, blobs, chaos_file = tmp_path / "erp.db", tmp_path / "mail.db", tmp_path / "blobs", tmp_path / "chaos.json"
    seed_database(erp)
    vb = rows(erp, "SELECT rfq_email FROM vendors WHERE vendor_id='V-B'")[0][0]
    same_prefix_key = KEY[0][:32] + KEY[3][32:]
    send = {"idempotency_key": KEY[0], "to_addrs": [vb], "subject": "RFQ SWG-480V-DC02", "body_text": "SYNTHETIC RFQ",
            "mode": "COMMIT"}
    srv = ServerProc("mcp_email", tmp_path, ["--db", str(mail), "--erp-db", str(erp), "--blob-dir", str(blobs),
                                             "--chaos-file", str(chaos_file)])
    srv.start()
    try:
        async with Client(srv.url) as c:
            await assert_contract_schemas(c, "mcp-email")
            first = (await call(c, "mcp-email", "send_email", send))["result"]
            again = (await call(c, "mcp-email", "send_email", send))["result"]
            assert (first["status"], again["status"]) == ("SENT", "ALREADY_SENT") and first["message_id"] == again["message_id"]
            e = await call(c, "mcp-email", "send_email", {**send, "idempotency_key": KEY[1], "to_addrs": ["rfq@apex-gear-partners.sandbox.invalid"]},
                           error="INVALID_INPUT")
            assert "RECIPIENT_NOT_AN_ERP_VENDOR" in e["error"]["message"]
            assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(1,)]
            assert (await call(c, "mcp-email", "lookup_send", {"idempotency_key": KEY[2]}))["result"] == {"found": False}
            # chaos: 503 twice, then the SAME key succeeds exactly once
            EmailChaos(chaos_file).inject_503(2)
            for _ in range(2):
                err = await call(c, "mcp-email", "send_email", {**send, "idempotency_key": same_prefix_key}, error="UPSTREAM_ERROR")
                assert err["error"]["retryable"] is True
            assert rows(mail, "SELECT COUNT(*) FROM mail_messages") == [(1,)]
            ok = (await call(c, "mcp-email", "send_email", {**send, "idempotency_key": same_prefix_key}))["result"]
            assert ok["status"] == "SENT" and ok["message_id"] != first["message_id"]
        srv.kill9()
        srv.start()  # crash: lookup must find the pre-crash send, and a replay must not duplicate it
        async with Client(srv.url) as c:
            found = (await call(c, "mcp-email", "lookup_send", {"idempotency_key": KEY[0]}))["result"]
            assert found == {"found": True, "message_id": first["message_id"], "status": "SENT"}
            replay = (await call(c, "mcp-email", "send_email", send))["result"]
            assert replay["status"] == "ALREADY_SENT" and replay["message_id"] == first["message_id"]
            # vendor replies arrive through the sim clock; the cursor pages them in delivery order
            bot = VendorBot(__import__("json").loads((ROOT / "fixtures" / "scenario_alpha.json").read_text()), mail, blob_dir=blobs)
            bot.advance_to(6)
            page = (await call(c, "mcp-email", "list_inbound", {}))["result"]
            assert [m["from_addr"] for m in page["messages"]] == [
                "rfq@ridgeway-electric-mfg.sandbox.invalid", "rfq@northline-electrical-supply.sandbox.invalid",
                "rfq@tarnhollow-power-systems.sandbox.invalid"]  # V-D (day 3), V-A (day 5), V-B (day 6)
            assert bot.duplicates_sent == 1 and len(page["messages"]) == 3  # the day-6 duplicate delivery added nothing
            bot.advance_to(13)
            more = (await call(c, "mcp-email", "list_inbound", {"since_cursor": page["next_cursor"]}))["result"]
            assert len(more["messages"]) == 5 and more["messages"][0]["received_at"] > page["messages"][-1]["received_at"]
    finally:
        srv.stop()
    assert rows(mail, "SELECT COUNT(*) FROM mail_messages WHERE direction='OUTBOUND'") == [(2,)]


# =============================================================================================== mcp-vault
async def test_vault_over_http_keeps_the_supersedes_chain_across_sigkill(tmp_path):
    import base64
    import hashlib

    db, blobs = tmp_path / "vault.db", tmp_path / "blobs"
    srv = ServerProc("mcp_vault", tmp_path, ["--db", str(db), "--blob-dir", str(blobs)])
    srv.start()
    revs = [b"SYNTHETIC quote V-B rev A", b"SYNTHETIC quote V-B rev B"]
    ids = ["sha256:" + hashlib.sha256(r).hexdigest() for r in revs]
    try:
        async with Client(srv.url) as c:
            await assert_contract_schemas(c, "mcp-vault")
            for r, aid in zip(revs, ids, strict=True):
                put = (await call(c, "mcp-vault", "vault_put", {"content_b64": base64.b64encode(r).decode(), "mime_type": "application/pdf",
                                                              "logical_name": "quote:V-B"}))["result"]
                assert put == {"artifact_id": aid, "created": True, "byte_size": len(r)}
            await call(c, "mcp-vault", "vault_supersede", {"old_artifact_id": ids[0], "new_artifact_id": ids[1], "reason": "Rev B"})
            await call(c, "mcp-vault", "vault_get", {"artifact_id": "sha256:" + "0" * 64}, error="NOT_FOUND")
        srv.kill9()
        srv.start()
        async with Client(srv.url) as c:
            v = (await call(c, "mcp-vault", "vault_versions", {"logical_name": "quote:V-B"}))["result"]["versions"]
            assert [(x["artifact_id"], x["revision"], x["supersedes"]) for x in v] == [(ids[0], "A", None), (ids[1], "B", ids[0])]
            got = (await call(c, "mcp-vault", "vault_get", {"artifact_id": ids[1]}))["result"]
            assert got["revision"] == "B" and got["byte_size"] == len(revs[1])
    finally:
        srv.stop()
    hx = ids[0].removeprefix("sha256:")
    assert (blobs / hx[:2] / hx).read_bytes() == revs[0]  # the shared BlobStore layout


# =============================================================================================== mcp-schedule + mcp-schedule-risk
async def test_schedule_and_schedule_risk_over_http_share_one_immutable_schedule_ref(tmp_path):
    sdb, blobs = tmp_path / "schedule.db", tmp_path / "blobs"
    sched = ServerProc("mcp_schedule", tmp_path, ["--db", str(sdb), "--blob-dir", str(blobs)])
    risk = ServerProc("mcp_schedule_risk", tmp_path, ["--blob-dir", str(blobs)])
    sched.start()
    risk.start()
    cit = "cit_" + "ab12cd34ef56ab78"
    try:
        async with Client(sched.url) as s, Client(risk.url) as r:
            await assert_contract_schemas(s, "mcp-schedule")
            await assert_contract_schemas(r, "mcp-schedule-risk")
            nd = await call(s, "mcp-schedule", "need_date", {"package_id": "SWG-480V-DC02"})
            assert nd["result"]["need_date"] == "2027-12-01" and nd["citations"][0]["citation_id"] == nd["result"]["citation_id"]
            ref = (await call(s, "mcp-schedule", "get_schedule", {}))["result"]
            assert ref["task_count"] == 60
            cp = (await call(r, "mcp-schedule-risk", "critical_path", {"schedule_ref": ref["schedule_ref"]}))["result"]
            by = {t["task_code"]: t for t in cp["tasks"]}
            stored = {x[0]: x[1:] for x in rows(sdb, "SELECT task_code, early_finish, total_float_days FROM sched_tasks")}
            assert {c: (t["early_finish"], t["total_float_days"]) for c, t in by.items()} == stored
            assert by["PR-SWGR-2A-DLV"]["critical"] and cp["critical_path"][-1] == "PR-CX-COMPLETE"
            fc = (await call(r, "mcp-schedule-risk", "forecast_delivery", {
                "vendor_id": "V-A", "lead_time": {"basis": "ARO_AFTER_APPROVED_SUBMITTALS", "lo_weeks": 34, "hi_weeks": 38},
                "award_date": "2027-01-11", "need_date": nd["result"]["need_date"]}))["result"]
            imp = (await call(r, "mcp-schedule-risk", "impact_on_successors", {
                "schedule_ref": ref["schedule_ref"], "task_code": "PR-SWGR-2A-DLV", "new_finish_date": fc["dates"]["P80"]}))["result"]
            assert imp["project_finish_delta_days"] == -fc["float_at_p80_days"] == 12
            prop = {"idempotency_key": KEY[0], "task_code": "PR-SWGR-2A-DLV", "proposed_finish": fc["dates"]["P80"],
                    "basis": "P80 arrival, forecast_delivery V-A", "citation_ids": [nd["result"]["citation_id"], cit]}
            lookup = {"idempotency_key": KEY[0]}
            assert (await call(s, "mcp-schedule", "lookup_proposal", lookup))["result"] == {"found": False}
            p1 = (await call(s, "mcp-schedule", "propose_update", prop))["result"]
            p2 = (await call(s, "mcp-schedule", "propose_update", prop))["result"]
            assert p1 == p2 and p1["status"] == "DRAFT"
        sched.kill9()
        sched.start()
        async with Client(sched.url) as s:
            assert (await call(s, "mcp-schedule", "lookup_proposal", lookup))["result"] == {
                "found": True, "external_ref": p1["proposal_id"]}
            assert (await call(s, "mcp-schedule", "get_schedule", {}))["result"] == ref        # same immutable ref
    finally:
        sched.stop()
        risk.stop()
    assert rows(sdb, "SELECT COUNT(*), MIN(status) FROM schedule_proposals") == [(1, "DRAFT")]
    assert rows(sdb, "SELECT constraint_date FROM sched_tasks WHERE task_code='PR-SWGR-2A-DLV'") == [("2027-12-01",)]  # untouched


# =============================================================================================== mcp-vendor-intel
async def test_vendor_intel_over_http_returns_only_sourced_records(tmp_path):
    from mcp_erp.seed import seed_database

    erp, blobs = tmp_path / "erp.db", tmp_path / "blobs"
    seed_database(erp)
    srv = ServerProc("mcp_vendor_intel", tmp_path, ["--erp-db", str(erp), "--blob-dir", str(blobs)])
    srv.start()
    try:
        async with Client(srv.url) as c:
            await assert_contract_schemas(c, "mcp-vendor-intel")
            h = await call(c, "mcp-vendor-intel", "vendor_history", {"vendor_id": "V-D"})
            assert (h["result"]["jobs_completed"], h["result"]["on_time_ratio"], h["result"]["mean_slip_weeks"]) == (3, 0.67, 4.0)
            assert h["citations"][0]["db_ref"] == "vendors:V-D" and BlobStoreExists(blobs, h["citations"][0]["artifact_id"])
            flags = (await call(c, "mcp-vendor-intel", "financial_flags", {"vendor_id": "V-D"}))["result"]["flags"]
            assert {f["code"] for f in flags} == {"ON_TIME_RATIO_BELOW_0_75", "MEAN_SLIP_AT_LEAST_3_WEEKS", "THIN_JOB_HISTORY"}
            assert (await call(c, "mcp-vendor-intel", "registry_check", {"legal_name": "Cobalt Switchgear Co."}))["result"]["found"] is True
            nope = await call(c, "mcp-vendor-intel", "registry_check", {"legal_name": "Imaginary Switchgear Holdings"})
            assert nope["result"] == {"found": False, "matches": [], "citation_ids": []} and nope["citations"] == []
            await call(c, "mcp-vendor-intel", "vendor_history", {"vendor_id": "V-X"}, error="NOT_FOUND")
    finally:
        srv.stop()


def BlobStoreExists(blobs: Path, artifact_id: str) -> bool:  # noqa: N802 - tiny local helper
    from amber_connectors_sdk.blobs import BlobStore
    return BlobStore(blobs).exists(artifact_id)


# =============================================================================================== seeds via each server's own CLI
@pytest.mark.parametrize("module,extra", [("mcp_erp", []), ("mcp_schedule", []), ("mcp_vault", [])])
def test_seed_cli_is_byte_identical_and_a_noop_on_rerun(tmp_path, module, extra):
    import hashlib
    import subprocess

    def seed(db: Path) -> str:
        out = subprocess.run([sys.executable, "-m", module, "seed", "--db", str(db), *extra], capture_output=True, text=True, check=True)
        return out.stderr.strip()
    a, b = tmp_path / "a" / "x.db", tmp_path / "b" / "x.db"
    assert seed(a) == "seeded=True" and seed(b) == "seeded=True"
    h = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b)]
    assert h[0] == h[1]
    assert seed(a) == "seeded=False" and hashlib.sha256(a.read_bytes()).hexdigest() == h[0]
