"""mcp-erp behaviour on REAL erp.db files (tmp_path): seed, idempotency, DRAFT-only POs, never-invent-vendors.

Tools are exercised through a real ``mcp.Client`` (in-memory transport) so every call crosses the same contract
boundary as HTTP; the subprocess/HTTP e2e lives in ``evals/test_connectors_e2e.py``.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

from mcp_erp.connector import ErpConnector
from mcp_erp.seed import SUBMITTAL_AS_OF, dump_sha256, party_of, seed_database
from mcp_erp.server import SERVER, build_server
from mcp_erp.store import ErpStore

pytestmark = pytest.mark.anyio
K = [hashlib.sha256(f"key-{i}".encode()).hexdigest() for i in range(20)]
ITEM, BUDGET = "EQ-26-2300-002", "26-2300-002"


async def call(c: Client, tool: str, args: dict, *, error: str | None = None) -> dict:
    r = await c.call_tool(tool, args)
    sc = r.structured_content
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error, sc
        assert r.is_error
    else:
        assert sc["status"] == "OK", sc
    return sc["result"] if not error else sc


@pytest.fixture
def erp(tmp_path: Path):
    db = tmp_path / "erp.db"
    seed_database(db)
    store = ErpStore(db, blob_dir=tmp_path / "blobs")
    yield store, db, tmp_path
    store.close()


def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_seed_is_byte_identical_and_never_reseeds(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    assert seed_database(a) is True and seed_database(b) is True
    assert dump_sha256(a) == dump_sha256(b)
    assert hashlib.sha256(a.read_bytes()).hexdigest() == hashlib.sha256(b.read_bytes()).hexdigest()
    before = a.read_bytes()
    assert seed_database(a) is False  # re-run on a seeded db writes nothing
    assert a.read_bytes() == before


def test_seed_content_matches_the_fixture(erp):
    _, db, _ = erp
    vendors = rows(db, "SELECT vendor_id, prequalified, prequal_scope, rfq_email, status FROM vendors ORDER BY 1")
    assert [v[0] for v in vendors] == ["V-A", "V-B", "V-C", "V-D"]  # V-X (not prequalified) is absent
    assert all(v[1] == 1 and json.loads(v[2]) == ["26 23 00"] and v[4] == "ACTIVE" for v in vendors)
    assert all(v[3].startswith("rfq@") and v[3].endswith(".sandbox.invalid") for v in vendors)
    assert rows(db, "SELECT COUNT(*) FROM vendors WHERE vendor_id='V-X' OR legal_name LIKE '%Apex%'") == [(0,)]
    assert rows(db, "SELECT on_time_ratio, mean_slip_weeks, jobs_completed FROM vendors WHERE vendor_id='V-A'") == [(0.71, 3.1, 7)]
    assert rows(db, "SELECT budget_usd, committed_usd FROM budget_lines WHERE budget_code=?", BUDGET) == [(1450000, 0)]
    assert rows(db, "SELECT COUNT(*) FROM purchase_orders") == [(0,)]


async def test_vendors_budget_and_submittal_log(erp):
    store, db, _ = erp
    async with Client(build_server(store)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER]) - {"issue_po", "record_supplier_ack", "amend_po", "record_delivery", "resolve_po_exception", "get_po"}  # lifecycle tools need --enable-lifecycle
        v = (await call(c, "list_vendors", {"spec_section": "26 23 00"}))["vendors"]
        assert [x["vendor_id"] for x in v] == ["V-A", "V-B", "V-C", "V-D"]
        assert all(x["rfq_email"] and x["prequalified"] for x in v)
        assert (await call(c, "list_vendors", {"spec_section": "99 99 99"}))["vendors"] == []
        b = await call(c, "get_budget", {"budget_code": BUDGET})
        assert (b["budget_usd"], b["committed_usd"], b["available_usd"]) == (1450000, 0, 1450000)
        await call(c, "get_budget", {"budget_code": "nope"}, error="NOT_FOUND")

        everything = (await call(c, "list_submittals", {}))["submittals"]
        assert len(everything) == 40
        cutoff = (SUBMITTAL_AS_OF - timedelta(days=7)).isoformat()  # exclusive boundary: due < as_of - 7d
        overdue = (await call(c, "list_submittals", {"status_not_in": ["APPROVED", "APPROVED_AS_NOTED"],
                                                     "due_before": cutoff}))["submittals"]
        assert len(overdue) == 9
        assert len({party_of(s["responsible_vendor_id"], s["ball_in_court"]) for s in overdue}) == 5
        assert len({s["ball_in_court"] for s in overdue}) == 5  # blueprint 2.3 groups by ball-in-court
        assert len({s["responsible_vendor_id"] or s["ball_in_court"] if s["ball_in_court"] == "VENDOR" else s["ball_in_court"]
                    for s in overdue}) == 5
        vendors_with_overdue = {s["responsible_vendor_id"] for s in overdue if s["responsible_vendor_id"]}
        assert vendors_with_overdue == {"V-A"}  # V-B..V-D have nothing overdue: they must receive no chase email
        assert all(s["status"] not in ("APPROVED", "APPROVED_AS_NOTED") for s in overdue)
        # boundary decoys: exactly-7-days-late and closed-but-late rows exist and are excluded
        assert any(s["due_date"] == cutoff and s["status"] == "NOT_SUBMITTED" for s in everything)
        assert any(s["due_date"] < cutoff and s["status"] == "APPROVED" for s in everything)
        by_spec = (await call(c, "list_submittals", {"spec_section": "26 24 13"}))["submittals"]
        assert by_spec and all(s["spec_section"] == "26 24 13" for s in by_spec)


async def test_po_draft_is_idempotent_draft_only_and_needs_approval(erp):
    store, db, _ = erp
    args = {"idempotency_key": K[0], "vendor_id": "V-C", "erp_item_id": ITEM, "budget_code": BUDGET,
            "amount_usd": 1_329_000, "terms": {"payment": "net 30"}, "hitl_approval_id": "hitl_award_1"}
    async with Client(build_server(store)) as c:
        assert not any("issue" in t.name for t in (await c.list_tools()).tools)
        first = await call(c, "create_po_draft", args)
        second = await call(c, "create_po_draft", args)
        assert first == {"po_number": "PO-DC02-000123", "status": "DRAFT", "created": True}
        assert second == {"po_number": "PO-DC02-000123", "status": "DRAFT", "created": False}
        assert rows(db, "SELECT COUNT(*) FROM purchase_orders") == [(1,)]
        assert rows(db, "SELECT status FROM purchase_orders") == [("DRAFT",)]
        assert rows(db, "SELECT hitl_approval_id FROM po_approvals") == [("hitl_award_1",)]
        # same key, different request: refused, still one row
        await call(c, "create_po_draft", {**args, "amount_usd": 1_000_000}, error="CONFLICT")
        # a second, distinct award attempt gets the next number
        other = await call(c, "create_po_draft", {**args, "idempotency_key": K[1], "vendor_id": "V-B", "amount_usd": 1_294_350})
        assert other["po_number"] == "PO-DC02-000124"
        # missing / blank approval, bad amounts, over budget, unknown or non-ERP vendor: typed errors, no rows
        no_hitl = {k: v for k, v in args.items() if k != "hitl_approval_id"} | {"idempotency_key": K[2]}
        await call(c, "create_po_draft", no_hitl, error="INVALID_INPUT")
        await call(c, "create_po_draft", {**args, "idempotency_key": K[2], "hitl_approval_id": "  "}, error="INVALID_INPUT")
        await call(c, "create_po_draft", {**args, "idempotency_key": K[2], "amount_usd": 1_450_001}, error="BUDGET_EXCEEDED")
        await call(c, "create_po_draft", {**args, "idempotency_key": K[2], "vendor_id": "V-X"}, error="NOT_FOUND")
        await call(c, "create_po_draft", {**args, "idempotency_key": K[2], "erp_item_id": "EQ-nope"}, error="NOT_FOUND")
        await call(c, "create_po_draft", {**args, "idempotency_key": K[2], "budget_code": "26-0000-000"}, error="INVALID_INPUT")
        assert rows(db, "SELECT COUNT(*) FROM purchase_orders") == [(2,)]
        # money is never committed by a draft; nothing is ISSUED
        assert (await call(c, "get_budget", {"budget_code": BUDGET}))["committed_usd"] == 0
        assert rows(db, "SELECT COUNT(*) FROM purchase_orders WHERE status NOT IN ('DRAFT','VOID')") == [(0,)]

        # compensation: void_po voids the draft, replays on the same key, and is safe under a second key
        v = await call(c, "void_po", {"idempotency_key": K[3], "po_number": first["po_number"], "reason": "award superseded"})
        assert v == {"po_number": first["po_number"], "status": "VOID"}
        assert await call(c, "void_po", {"idempotency_key": K[3], "po_number": first["po_number"], "reason": "award superseded"}) == v
        assert await call(c, "void_po", {"idempotency_key": K[4], "po_number": first["po_number"], "reason": "again"}) == v
        await call(c, "void_po", {"idempotency_key": K[3], "po_number": other["po_number"], "reason": "x"}, error="CONFLICT")
        await call(c, "void_po", {"idempotency_key": K[5], "po_number": "PO-NOPE", "reason": "x"}, error="NOT_FOUND")
        assert rows(db, "SELECT po_number, status FROM purchase_orders ORDER BY 1") == [
            ("PO-DC02-000123", "VOID"), ("PO-DC02-000124", "DRAFT")]
        assert rows(db, "SELECT COUNT(*) FROM po_voids") == [(1,)]
        # a voided draft's idempotency key still maps to it (no resurrection under the same key)
        assert (await call(c, "create_po_draft", args))["po_number"] == "PO-DC02-000123"
        assert rows(db, "SELECT COUNT(*) FROM purchase_orders") == [(2,)]


async def test_default_server_exposes_no_tool_that_issues_a_po(erp):
    """E6: ``issue_po`` exists engine-side (ErpStore / ErpConnector behind the dispatch gate), but a default ``build_server``
    never exposes it, and ``create_po_draft`` only ever inserts a DRAFT row."""
    from mcp_erp.server import LIFECYCLE_TOOLS
    store, _, _ = erp
    async with Client(build_server(store)) as c:
        assert not {t.name for t in (await c.list_tools()).tools} & set(LIFECYCLE_TOOLS)
    src = (Path(__file__).resolve().parents[1] / "src" / "mcp_erp" / "store.py").read_text()
    assert "status, terms, created_at) VALUES (?,?,?,?,?,?,'DRAFT',?,?)" in src


async def test_rfq_quote_flow_and_unsolicited_vendor(erp):
    store, db, tmp = erp
    blobs = BlobStore(tmp / "blobs")
    aid_a, _ = blobs.put_bytes(b"SYNTHETIC quote V-B rev A")
    aid_b, _ = blobs.put_bytes(b"SYNTHETIC quote V-B rev B")
    async with Client(build_server(store)) as c:
        rfq_args = {"idempotency_key": K[0], "erp_item_id": ITEM, "bid_due_at": "2026-12-11T17:00:00Z",
                    "vendor_ids": ["V-A", "V-B", "V-C", "V-D"]}
        r = await call(c, "create_rfq", rfq_args)
        assert r == {"rfq_id": "RFQ-DC02-2601", "status": "ISSUED", "created": True}
        assert (await call(c, "create_rfq", rfq_args)) == {**r, "created": False}
        assert rows(db, "SELECT COUNT(*) FROM rfq_packages") == [(1,)] and rows(db, "SELECT COUNT(*) FROM rfq_invitations") == [(4,)]
        # V-X cannot be invited: nothing is created
        await call(c, "create_rfq", {**rfq_args, "idempotency_key": K[1], "vendor_ids": ["V-A", "V-X"]}, error="NOT_FOUND")
        await call(c, "create_rfq", {**rfq_args, "idempotency_key": K[1], "vendor_ids": []}, error="INVALID_INPUT")
        await call(c, "create_rfq", {**rfq_args, "idempotency_key": K[0], "vendor_ids": ["V-A"]}, error="CONFLICT")
        assert rows(db, "SELECT COUNT(*) FROM rfq_packages") == [(1,)]

        q = {"idempotency_key": K[2], "rfq_id": r["rfq_id"], "vendor_id": "V-B", "rev": "A", "artifact_id": aid_a,
             "leveled_total_usd": 1_300_000}
        qa = await call(c, "record_quote", q)
        assert qa == {"quote_id": "Q-V-B-A", "created": True}
        assert (await call(c, "record_quote", q)) == {"quote_id": "Q-V-B-A", "created": False}
        qb = await call(c, "record_quote", {**q, "idempotency_key": K[3], "rev": "B", "artifact_id": aid_b,
                                            "supersedes_quote_id": qa["quote_id"]})
        assert qb["quote_id"] == "Q-V-B-B"
        assert rows(db, "SELECT quote_id, superseded_by FROM quotes ORDER BY 1") == [("Q-V-B-A", "Q-V-B-B"), ("Q-V-B-B", None)]
        assert rows(db, "SELECT response FROM rfq_invitations WHERE vendor_id='V-B'") == [("QUOTED",)]
        # unsolicited / unknown vendor, missing artifact, unknown RFQ, bad supersede target
        await call(c, "record_quote", {**q, "idempotency_key": K[4], "vendor_id": "V-X"}, error="NOT_FOUND")
        await call(c, "record_quote", {**q, "idempotency_key": K[4], "artifact_id": "sha256:" + "0" * 64, "rev": "C"}, error="NOT_FOUND")
        await call(c, "record_quote", {**q, "idempotency_key": K[4], "rfq_id": "RFQ-NOPE", "rev": "C"}, error="NOT_FOUND")
        await call(c, "record_quote", {**q, "idempotency_key": K[4], "rev": "C", "supersedes_quote_id": "Q-V-A-A"}, error="NOT_FOUND")
        await call(c, "record_quote", {**q, "idempotency_key": K[5], "rev": "A", "artifact_id": aid_b}, error="CONFLICT")
        assert rows(db, "SELECT COUNT(*) FROM quotes") == [(2,)]


async def test_update_submittal_draft_then_commit(erp):
    store, db, _ = erp
    sid = "26 23 00-001"
    async with Client(build_server(store)) as c:
        before = rows(db, "SELECT status, ball_in_court FROM submittals WHERE submittal_id=?", sid)
        patch = {"status": "SUBMITTED", "ball_in_court": "ARCHITECT", "last_activity_at": "2027-03-02T09:00:00Z"}
        d = await call(c, "update_submittal", {"idempotency_key": K[0], "submittal_id": sid, "patch": patch, "mode": "DRAFT"})
        assert d == {"submittal_id": sid, "applied": False, "mode": "DRAFT"}
        assert rows(db, "SELECT status, ball_in_court FROM submittals WHERE submittal_id=?", sid) == before  # untouched
        assert rows(db, "SELECT COUNT(*) FROM submittal_drafts") == [(1,)]
        assert await call(c, "update_submittal", {"idempotency_key": K[0], "submittal_id": sid, "patch": patch, "mode": "DRAFT"}) == d
        assert rows(db, "SELECT COUNT(*) FROM submittal_drafts") == [(1,)]
        done = await call(c, "update_submittal", {"idempotency_key": K[1], "submittal_id": sid, "patch": patch, "mode": "COMMIT"})
        assert done["applied"] is True and done["mode"] == "COMMIT"
        assert rows(db, "SELECT status, ball_in_court, last_activity_at FROM submittals WHERE submittal_id=?", sid) == [
            ("SUBMITTED", "ARCHITECT", "2027-03-02T09:00:00Z")]
        assert await call(c, "update_submittal", {"idempotency_key": K[1], "submittal_id": sid, "patch": patch, "mode": "COMMIT"}) == done
        await call(c, "update_submittal", {"idempotency_key": K[2], "submittal_id": sid, "patch": {"status": "BOGUS"}, "mode": "COMMIT"}, error="INVALID_INPUT")
        await call(c, "update_submittal", {"idempotency_key": K[2], "submittal_id": sid, "patch": {}, "mode": "COMMIT"}, error="INVALID_INPUT")
    # the in-process adapter path has no JSON-schema guard: column names are whitelisted in the store itself
    with pytest.raises(Exception, match="patch may only set"):
        await store.update_submittal(idempotency_key=K[3], submittal_id=sid, patch={"title": "x', status='APPROVED"}, mode="COMMIT")
    assert rows(db, "SELECT title FROM submittals WHERE submittal_id=?", sid) != [("x', status='APPROVED",)]
    async with Client(build_server(store)) as c:
        await call(c, "update_submittal", {"idempotency_key": K[2], "submittal_id": "nope", "patch": {"status": "APPROVED"}, "mode": "COMMIT"}, error="NOT_FOUND")
        await call(c, "update_submittal", {"idempotency_key": K[1], "submittal_id": sid, "patch": {"status": "APPROVED"}, "mode": "COMMIT"}, error="CONFLICT")


async def test_ledgered_connector_act_then_lookup_survives_restart(tmp_path):
    db = tmp_path / "erp.db"
    seed_database(db)
    blobs = BlobStore(tmp_path / "blobs")
    aid, _ = blobs.put_bytes(b"SYNTHETIC quote")
    conn = ErpConnector(ErpStore(db, blob_dir=tmp_path / "blobs"))
    from amber_connectors_sdk.protocols import LedgeredConnector
    assert isinstance(conn, LedgeredConnector)
    po_args = {"vendor_id": "V-B", "erp_item_id": ITEM, "budget_code": BUDGET, "amount_usd": 1_294_350, "terms": {},
               "hitl_approval_id": "hitl_1"}
    assert await conn.lookup("create_po_draft", idempotency_key=K[0]) is None
    out = await conn.act("create_po_draft", po_args, idempotency_key=K[0], mode="DRAFT")
    again = await conn.act("create_po_draft", po_args, idempotency_key=K[0], mode="DRAFT")
    assert out["external_ref"] == again["external_ref"] == "PO-DC02-000123" and again["created"] is False
    rfq = await conn.act("create_rfq", {"erp_item_id": ITEM, "bid_due_at": "2026-12-11", "vendor_ids": ["V-A", "V-B"]},
                         idempotency_key=K[1], mode="COMMIT")
    quote = await conn.act("record_quote", {"rfq_id": rfq["rfq_id"], "vendor_id": "V-B", "rev": "A", "artifact_id": aid},
                           idempotency_key=K[2], mode="COMMIT")
    sub = await conn.act("update_submittal", {"submittal_id": "26 23 00-002", "patch": {"status": "SUBMITTED"}},
                         idempotency_key=K[3], mode="DRAFT")
    void = await conn.act("void_po", {"po_number": out["po_number"], "reason": "test"}, idempotency_key=K[4], mode="COMMIT")
    refs = {"create_po_draft": (K[0], out["po_number"]), "create_rfq": (K[1], rfq["rfq_id"]),
            "record_quote": (K[2], quote["quote_id"]), "update_submittal": (K[3], sub["submittal_id"]),
            "void_po": (K[4], void["po_number"])}
    conn.close()  # simulated crash/restart: a brand new connector on the same file must still find every key
    fresh = ErpConnector(ErpStore(db, blob_dir=tmp_path / "blobs"))
    try:
        for action, (key, ref) in refs.items():
            found = await fresh.lookup(action, idempotency_key=key)
            assert found is not None and found["external_ref"] == ref, action
        assert await fresh.lookup("create_rfq", idempotency_key=K[9]) is None
        assert await fresh.lookup("void_po", idempotency_key=K[1]) is None  # key exists, but for another action
        with pytest.raises(ValueError):
            await fresh.act("issue", {}, idempotency_key=K[0], mode="COMMIT")
    finally:
        fresh.close()


async def test_void_po_compensation_by_the_create_key(tmp_path):
    """Saga form: the compensation is stored at PREPARE (before the PO number exists) and names the create key."""
    db = tmp_path / "erp.db"
    seed_database(db)
    conn = ErpConnector(ErpStore(db, blob_dir=tmp_path / "blobs"))
    try:
        args = {"vendor_id": "V-B", "erp_item_id": ITEM, "budget_code": BUDGET, "amount_usd": 1_294_350, "terms": {},
                "hitl_approval_id": "hitl_1"}
        po = await conn.act("create_po_draft", args, idempotency_key=K[0], mode="DRAFT")
        comp = {"create_idempotency_key": K[0], "reason": "job cancelled"}
        v1 = await conn.act("void_po", comp, idempotency_key=K[1], mode="COMMIT")
        v2 = await conn.act("void_po", comp, idempotency_key=K[1], mode="COMMIT")
        assert v1 == v2 == {"po_number": po["po_number"], "status": "VOID", "external_ref": po["po_number"]}
        assert rows(db, "SELECT status FROM purchase_orders") == [("VOID",)] and rows(db, "SELECT reason FROM po_voids") == [("job cancelled",)]
        from amber_connectors_sdk.tools import ToolFailure
        with pytest.raises(ToolFailure):
            await conn.act("void_po", {"create_idempotency_key": K[9]}, idempotency_key=K[2], mode="COMMIT")
    finally:
        conn.close()
