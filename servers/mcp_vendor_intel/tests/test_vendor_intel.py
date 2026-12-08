"""mcp-vendor-intel on a REAL seeded erp.db: sourced records only, cited, unknown names refused."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client
from mcp_erp.seed import seed_database

from mcp_vendor_intel.server import SERVER, build_server
from mcp_vendor_intel.store import REGISTRY_PATH, VendorIntel, normalise

pytestmark = pytest.mark.anyio


async def call(c: Client, tool: str, args: dict, *, error: str | None = None) -> dict:
    r = await c.call_tool(tool, args)
    sc = r.structured_content
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error and r.is_error, sc
        return sc
    assert sc["status"] == "OK", sc
    return sc


@pytest.fixture
def intel(tmp_path: Path):
    erp = tmp_path / "erp.db"
    seed_database(erp)
    return VendorIntel(erp, blob_dir=tmp_path / "blobs"), tmp_path


def assert_citations_resolve(env: dict, blobs: Path, ids: list[str]) -> None:
    by_id = {c["citation_id"]: c for c in env["citations"]}
    assert set(ids) <= set(by_id) and len(by_id) == len(env["citations"])
    for cid in ids:
        c = by_id[cid]
        assert c["anchor_type"] == "DB_ROW" and c["verified"] is True and c["db_ref"].split(":")[0] in ("vendors", "registry")
        record = json.loads(BlobStore(blobs).get(c["artifact_id"]))  # the cited record is a real, re-hashable blob
        assert record


def test_registry_fixture_is_stamped_synthetic():
    doc = json.loads(REGISTRY_PATH.read_text())
    assert "SYNTHETIC" in doc["_stamp"] and all("SYNTHETIC" in e["source"] for e in doc["registry"])


async def test_vendor_history_comes_from_erp_and_unknown_ids_are_refused(intel):
    v, tmp = intel
    async with Client(build_server(v)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER])
        env = await call(c, "vendor_history", {"vendor_id": "V-A"})
        r = env["result"]
        assert (r["jobs_completed"], r["on_time_ratio"], r["mean_slip_weeks"]) == (7, 0.71, 3.1)
        assert_citations_resolve(env, tmp / "blobs", r["citation_ids"])
        assert env["citations"][0]["db_ref"] == "vendors:V-A"
        for unknown in ("V-X", "V-Z", "' OR 1=1 --"):
            e = await call(c, "vendor_history", {"vendor_id": unknown}, error="NOT_FOUND")
            assert e["result"] == {} and "generated" in e["error"]["message"]
        await call(c, "financial_flags", {"vendor_id": "V-X"}, error="NOT_FOUND")


async def test_registry_check_returns_sourced_matches_only(intel):
    v, tmp = intel
    async with Client(build_server(v)) as c:
        env = await call(c, "registry_check", {"legal_name": "Tarnhollow Power Systems"})
        assert env["result"]["found"] is True and [m["legal_name"] for m in env["result"]["matches"]] == ["Tarnhollow Power Systems (SYNTHETIC)"]
        assert_citations_resolve(env, tmp / "blobs", env["result"]["citation_ids"])
        # punctuation / case / the SYNTHETIC tag normalise away; everything else is NOT a match
        assert (await call(c, "registry_check", {"legal_name": "  TARNHOLLOW power-systems (synthetic) "}))["result"]["found"] is True
        for fake in ["Tarnhollow Power", "Tarnhollow Power Systems International", "Totally Invented Switchgear LLC", "", "Merldian Power Systems"]:
            env = await call(c, "registry_check", {"legal_name": fake})
            assert env["result"] == {"found": False, "matches": [], "citation_ids": []} and env["citations"] == [], fake
        # the unsolicited bidder exists in the registry fixture but NOT in the ERP: registry does not make it a vendor
        assert (await call(c, "registry_check", {"legal_name": "Apex Gear Partners"}))["result"]["found"] is True
        await call(c, "vendor_history", {"vendor_id": "V-X"}, error="NOT_FOUND")
    assert normalise("A.B. (SYNTHETIC) Co") == "a b co"


async def test_financial_flags_are_rule_derived_cited_and_deterministic(intel):
    v, tmp = intel
    async with Client(build_server(v)) as c:
        got = {}
        for vid in ("V-A", "V-B", "V-C", "V-D"):
            env = await call(c, "financial_flags", {"vendor_id": vid})
            got[vid] = {f["code"]: f["severity"] for f in env["result"]["flags"]}
            assert_citations_resolve(env, tmp / "blobs", [f["citation_id"] for f in env["result"]["flags"]])
            assert all(f["source"].startswith(f"erp.db vendors:{vid}") for f in env["result"]["flags"])
        assert got["V-A"] == {"ON_TIME_RATIO_BELOW_0_75": "MEDIUM", "MEAN_SLIP_AT_LEAST_3_WEEKS": "MEDIUM"}
        assert got["V-B"] == {} and got["V-C"] == {}
        assert got["V-D"] == {"ON_TIME_RATIO_BELOW_0_75": "HIGH", "MEAN_SLIP_AT_LEAST_3_WEEKS": "HIGH", "THIN_JOB_HISTORY": "LOW"}
        a1 = (await call(c, "financial_flags", {"vendor_id": "V-A"}))["result"]
        a2 = (await call(c, "financial_flags", {"vendor_id": "V-A"}))["result"]
        assert a1 == a2


async def test_status_changes_in_the_erp_surface_as_flags_and_the_db_is_never_written(intel):
    v, tmp = intel
    import sqlite3
    erp = tmp / "erp.db"
    conn = sqlite3.connect(erp)
    conn.execute("UPDATE vendors SET status='BLOCKED' WHERE vendor_id='V-B'")
    conn.commit()
    conn.close()
    before = erp.read_bytes()
    async with Client(build_server(v)) as c:
        flags = (await call(c, "financial_flags", {"vendor_id": "V-B"}))["result"]["flags"]
        assert [(f["code"], f["severity"]) for f in flags] == [("ERP_STATUS_BLOCKED", "HIGH")]
    assert erp.read_bytes() == before  # read-only


def test_missing_erp_db_fails_closed(tmp_path):
    with pytest.raises(FileNotFoundError):
        VendorIntel(tmp_path / "nope.db")
