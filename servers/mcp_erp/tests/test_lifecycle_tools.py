"""E6 PO lifecycle MCP tools over a real MCP client; every envelope passes ``validate_boundary``.

The six tools are in the promoted tools.schema.json (coordinator merge, #40); the server exposes them only with
``--enable-lifecycle``.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import validate_boundary
from mcp import Client

from mcp_erp.seed import seed_database
from mcp_erp.server import LIFECYCLE_TOOLS, SERVER, build_server, contract_defines
from mcp_erp.store import ErpStore

pytestmark = pytest.mark.anyio
K = [hashlib.sha256(f"lc-{i}".encode()).hexdigest() for i in range(30)]
ITEM, BUDGET = "EQ-26-2300-002", "26-2300-002"


@pytest.fixture(autouse=True)
def contract():
    assert all(contract_defines(t) for t in LIFECYCLE_TOOLS)  # promoted into tools.schema.json (#40)
    yield


@pytest.fixture
def store(tmp_path: Path):
    seed_database(tmp_path / "erp.db")
    s = ErpStore(tmp_path / "erp.db")
    yield s
    s.close()


async def call(c: Client, tool: str, args: dict, *, error: str | None = None) -> dict:
    r = await c.call_tool(tool, args)
    sc = r.structured_content
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error, sc
        return sc
    assert sc["status"] == "OK", sc
    return sc["result"]


async def test_default_server_exposes_none_and_the_enabled_server_registers_all_six(store):
    async with Client(build_server(store)) as c:
        assert not {t.name for t in (await c.list_tools()).tools} & set(LIFECYCLE_TOOLS)
    async with Client(build_server(store, enable_lifecycle=True)) as c:
        assert set(LIFECYCLE_TOOLS) <= {t.name for t in (await c.list_tools()).tools}


async def test_issue_ack_delivery_amend_and_get_po_round_trip_through_the_contract(store):
    issue = dict(version=1, ordered_qty=4, as_of_date="2027-03-01", order_by_date="2027-03-15", required_on_site="2027-09-01",
                 lead_time_days=154)
    async with Client(build_server(store, enable_lifecycle=True)) as c:
        po = (await call(c, "create_po_draft", {"idempotency_key": K[0], "vendor_id": "V-B", "erp_item_id": ITEM, "budget_code": BUDGET,
                                                 "amount_usd": 500_000, "terms": {}, "hitl_approval_id": "award-1"}))["po_number"]
        await call(c, "issue_po", {"idempotency_key": K[1], "po_number": po, "hitl_approval_id": "award-1", **issue}, error="CONFLICT")
        r = await call(c, "issue_po", {"idempotency_key": K[2], "po_number": po, "hitl_approval_id": "issue-1", **issue})
        assert r["status"] == "ISSUED" and r["amount_usd"] == 500_000
        assert (await call(c, "get_po", {"po_number": po}))["state"] == "ISSUED"
        bad = await call(c, "record_supplier_ack", {"idempotency_key": K[3], "po_number": po, "acked_version": 1,
                                                    "acked_amount": "512500.00", "acked_qty": 4, "acked_delivery_date": "2027-08-15"})
        assert bad["status"] == "DISCREPANT" and bad["discrepancies"][0]["field"] == "price"
        good = await call(c, "record_supplier_ack", {"idempotency_key": K[4], "po_number": po, "acked_version": 1,
                                                     "acked_amount": "500000", "acked_qty": 4, "acked_delivery_date": "2027-08-15"})
        assert good["status"] == "ACCEPTED"
        d = await call(c, "record_delivery", {"idempotency_key": K[5], "po_number": po, "received_qty": 3, "damaged_qty": 1,
                                              "received_on": "2027-08-20", "note": "1 cracked"})
        assert d["state"] == "PARTIALLY_DELIVERED" and d["shortage_qty"] == 2 and d["open_exceptions"][0]["kind"] == "DAMAGE"
        got = await call(c, "get_po", {"po_number": po})
        assert got["state"] == "PARTIALLY_DELIVERED" and got["shortage_qty"] == 2
        r = await call(c, "resolve_po_exception", {"idempotency_key": K[6], "exception_id": d["open_exceptions"][0]["exception_id"],
                                                    "resolution": "replacement counted"})
        assert r["status"] == "RESOLVED"
        await call(c, "amend_po", {"idempotency_key": K[7], "po_number": po, "expected_version": 1, "reason": "x", "amount_usd": 1},
                   error="CONFLICT")  # deliveries exist


async def test_amend_before_issue_and_reissue_validate_against_the_contract(store):
    async with Client(build_server(store, enable_lifecycle=True)) as c:
        po = (await call(c, "create_po_draft", {"idempotency_key": K[10], "vendor_id": "V-B", "erp_item_id": ITEM, "budget_code": BUDGET,
                                                 "amount_usd": 500_000, "terms": {}, "hitl_approval_id": "award-2"}))["po_number"]
        r = await call(c, "amend_po", {"idempotency_key": K[11], "po_number": po, "expected_version": 1, "reason": "scope",
                                       "amount_usd": 450_000, "terms": {"rev": "C"}})
        assert r["version"] == 2 and r["status"] == "DRAFT" and r["amount_usd"] == 450_000
        assert (await call(c, "get_po", {"po_number": po}))["state"] == "DRAFTED"
        await call(c, "issue_po", {"idempotency_key": K[12], "po_number": po, "version": 2, "hitl_approval_id": "issue-2",
                                   "ordered_qty": 2, "as_of_date": "2027-03-01"})
        assert (await call(c, "get_po", {"po_number": po}))["amount_usd"] == 450_000
