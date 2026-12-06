"""mcp-schedule on a REAL schedule.db: seed, CPM-filled floats, cited need_date, immutable schedule_ref, DRAFT proposals."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.protocols import LedgeredConnector
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

from mcp_schedule import cpm
from mcp_schedule.connector import ScheduleConnector
from mcp_schedule.seed import dump_sha256, seed_database
from mcp_schedule.server import SERVER, build_server
from mcp_schedule.store import ScheduleStore

pytestmark = pytest.mark.anyio
K = [hashlib.sha256(f"sched-{i}".encode()).hexdigest() for i in range(12)]
CIT = "cit_" + "0123456789abcdef"
CIT2 = "cit_" + "fedcba9876543210"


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
def sched(tmp_path: Path):
    db = tmp_path / "schedule.db"
    seed_database(db)
    store = ScheduleStore(db, blob_dir=tmp_path / "blobs")
    yield store, db, tmp_path
    store.close()


def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_seed_is_byte_identical_and_has_60_p6_tasks(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    assert seed_database(a) and seed_database(b) and not seed_database(a)
    assert dump_sha256(a) == dump_sha256(b)
    assert a.read_bytes() == b.read_bytes()
    assert rows(a, "SELECT COUNT(*) FROM sched_tasks") == [(60,)]
    assert rows(a, "SELECT constraint_type, constraint_date, duration_days, total_float_days FROM sched_tasks"
                   " WHERE task_code='PR-SWGR-2A-DLV'") == [("FINISH_ON_OR_BEFORE", "2027-12-01", 3, 0)]
    # successors of delivery: set, terminate, energize
    assert rows(a, "SELECT succ_task_code FROM sched_relationships WHERE pred_task_code='PR-SWGR-2A-DLV'") == [("PR-SWGR-2A-SET",)]
    chain = ["PR-SWGR-2A-SET", "PR-SWGR-2A-TRM", "PR-SWGR-2A-ENR"]
    for p, s in zip(["PR-SWGR-2A-DLV", *chain[:-1]], chain, strict=True):
        assert rows(a, "SELECT 1 FROM sched_relationships WHERE pred_task_code=? AND succ_task_code=?", p, s)
    assert all(r[0] is not None for r in rows(a, "SELECT total_float_days FROM sched_tasks"))  # CPM-filled, never typed in
    assert rows(a, "SELECT COUNT(*) FROM sched_tasks WHERE total_float_days < 0") == [(0,)]


def test_stored_floats_equal_a_fresh_cpm_pass(sched):
    store, db, _ = sched
    from mcp_schedule import network
    tasks = network.task_dicts("2027-12-01")
    fresh = cpm.compute(tasks, network.rel_dicts(), __import__("datetime").date(2026, 12, 1))
    stored = {r[0]: r[1:] for r in rows(db, "SELECT task_code, early_start, early_finish, late_start, late_finish,"
                                            " total_float_days FROM sched_tasks")}
    assert stored == {c: (v["early_start"], v["early_finish"], v["late_start"], v["late_finish"], v["total_float_days"])
                      for c, v in fresh.items()}
    assert fresh["PR-SWGR-2A-DLV"]["early_finish"] == "2027-12-01" and fresh["PR-SWGR-2A-AWD"]["early_finish"] == "2027-01-11"


def test_cpm_detects_cycles_and_handles_relationship_types():
    import datetime as dt
    t = {c: {"duration_days": d} for c, d in {"A": 5, "B": 5, "C": 5}.items()}
    with pytest.raises(ValueError, match="cycle"):
        cpm.compute(t, [{"pred": "A", "succ": "B"}, {"pred": "B", "succ": "A"}], dt.date(2027, 1, 1))
    r = cpm.compute(t, [{"pred": "A", "succ": "B", "rel_type": "SS", "lag_days": 2},
                        {"pred": "A", "succ": "C", "rel_type": "FF", "lag_days": 3}], dt.date(2027, 1, 1))
    assert r["B"]["early_start"] == "2027-01-03"          # SS+2
    assert r["C"]["early_finish"] == "2027-01-09"          # FF+3: EF_c >= EF_a + 3 = 01-09 (> its own 01-06)


async def test_tools_get_task_need_date_and_aliases(sched):
    store, db, tmp = sched
    async with Client(build_server(store)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER])
        t = (await call(c, "get_task", {"task_code": "PR-SWGR-2A-DLV"}))["result"]
        assert t["constraint_type"] == "FINISH_ON_OR_BEFORE" and t["constraint_date"] == "2027-12-01"
        assert t["total_float_days"] == 0 and t["is_long_lead"] is True
        free = (await call(c, "get_task", {"task_code": "PR-DUCT-UG"}))["result"]
        assert free["constraint_type"] is None and free["constraint_date"] is None and free["is_long_lead"] is False
        await call(c, "get_task", {"task_code": "NOPE"}, error="NOT_FOUND")

        env = await call(c, "need_date", {"package_id": "SWG-480V-DC02"})
        r = env["result"]
        assert (r["task_code"], r["need_date"], r["constraint_type"]) == ("PR-SWGR-2A-DLV", "2027-12-01", "FINISH_ON_OR_BEFORE")
        (cit,) = env["citations"]
        assert cit["citation_id"] == r["citation_id"] and cit["anchor_type"] == "SCHEDULE_TASK"
        assert cit["schedule_task_id"] == "PR-SWGR-2A-DLV" and cit["verified"] is True
        assert BlobStore(tmp / "blobs").exists(cit["artifact_id"])  # the cited snapshot resolves through the BlobStore
        # every source-system alias of the same package resolves; the Phase-3 distractor does NOT
        for alias in ["SWGR-2A", "Item #26-04", "Main Switchgear 2A", "EQ-26-2300-002", "PR-SWGR-2A-DLV"]:
            assert (await call(c, "need_date", {"package_id": alias}))["result"]["task_code"] == "PR-SWGR-2A-DLV"
        await call(c, "need_date", {"package_id": "SWGR-2B"}, error="NOT_FOUND")
        await call(c, "need_date", {"package_id": "SWG-480V-DC99"}, error="NOT_FOUND")


async def test_get_schedule_ref_is_an_immutable_deterministic_snapshot(sched, tmp_path):
    store, db, tmp = sched
    async with Client(build_server(store)) as c:
        one = (await call(c, "get_schedule", {}))["result"]
        two = (await call(c, "get_schedule", {}))["result"]
        assert one == two and one["task_count"] == 60 and one["data_date"] == "2026-12-01"
        snap = json.loads(BlobStore(tmp / "blobs").get(one["schedule_ref"]))
        assert snap["schema"] == "amber.schedule/1" and len(snap["tasks"]) == 60 and len(snap["relationships"]) == 77
        assert "total_float_days" not in snap["tasks"][0]  # inputs only: CPM is derived, never stored in the snapshot
    other_db = tmp_path / "other" / "schedule.db"
    seed_database(other_db)
    other = ScheduleStore(other_db, blob_dir=tmp_path / "other" / "blobs")
    try:
        assert (await other.get_schedule())["schedule_ref"] == one["schedule_ref"]  # same seed -> same ref
    finally:
        other.close()


async def test_propose_update_is_draft_only_and_idempotent_per_task_and_forecast(sched):
    store, db, tmp = sched
    before = dump_sha256(db)
    args = {"idempotency_key": K[0], "task_code": "PR-SWGR-2A-DLV", "proposed_finish": "2027-12-13",
            "basis": "P80 arrival from forecast_delivery V-A", "citation_ids": [CIT, CIT2]}
    async with Client(build_server(store)) as c:
        a = (await call(c, "propose_update", args))["result"]
        b = (await call(c, "propose_update", args))["result"]
        assert a == b and a["status"] == "DRAFT" and a["proposal_id"].startswith("PROP-")
        assert rows(db, "SELECT COUNT(*) FROM schedule_proposals") == [(1,)]
        # a NEW key for the SAME (task, forecast): no second proposal row, same proposal id
        again = (await call(c, "propose_update", {**args, "idempotency_key": K[1], "citation_ids": [CIT2, CIT]}))["result"]
        assert again == a and rows(db, "SELECT COUNT(*) FROM schedule_proposals") == [(1,)]
        assert rows(db, "SELECT COUNT(*) FROM proposal_keys") == [(2,)]
        # a different forecast for the same task is a different proposal
        other = (await call(c, "propose_update", {**args, "idempotency_key": K[2], "proposed_finish": "2027-12-20"}))["result"]
        assert other["proposal_id"] != a["proposal_id"] and rows(db, "SELECT COUNT(*) FROM schedule_proposals") == [(2,)]
        # the same key with different content is refused
        await call(c, "propose_update", {**args, "proposed_finish": "2028-01-01"}, error="CONFLICT")
        await call(c, "propose_update", {**args, "idempotency_key": K[3], "task_code": "NOPE"}, error="NOT_FOUND")
        await call(c, "propose_update", {**args, "idempotency_key": K[3], "proposed_finish": "2027-13-45"}, error="INVALID_INPUT")
        assert rows(db, "SELECT status FROM schedule_proposals") == [("DRAFT",), ("DRAFT",)]
    # the schedule itself is untouched: proposals are the only thing written
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM proposal_keys")
    conn.execute("DELETE FROM schedule_proposals")
    conn.commit()
    conn.close()
    assert dump_sha256(db) == before


async def test_ledgered_connector_act_then_lookup_survives_restart(tmp_path):
    db = tmp_path / "schedule.db"
    seed_database(db)
    conn = ScheduleConnector(ScheduleStore(db, blob_dir=tmp_path / "blobs"))
    assert isinstance(conn, LedgeredConnector)
    args = {"task_code": "PR-SWGR-2A-DLV", "proposed_finish": "2027-12-13", "basis": "forecast", "citation_ids": [CIT]}
    assert await conn.lookup("propose_update", idempotency_key=K[0]) is None
    out = await conn.act("propose_update", args, idempotency_key=K[0], mode="DRAFT")
    again = await conn.act("propose_update", args, idempotency_key=K[0], mode="COMMIT")  # mode cannot upgrade a proposal
    assert out["external_ref"] == again["external_ref"] and again["status"] == "DRAFT"
    assert rows(db, "SELECT COUNT(*) FROM schedule_proposals") == [(1,)]
    conn.close()
    fresh = ScheduleConnector(ScheduleStore(db, blob_dir=tmp_path / "blobs"))
    try:
        found = await fresh.lookup("propose_update", idempotency_key=K[0])
        assert found == {"proposal_id": out["proposal_id"], "status": "DRAFT", "external_ref": out["proposal_id"]}
        assert await fresh.lookup("propose_update", idempotency_key=K[5]) is None
        with pytest.raises(ValueError):
            await fresh.act("apply_now", args, idempotency_key=K[1], mode="COMMIT")
    finally:
        fresh.close()
