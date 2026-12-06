"""mcp-schedule-risk: Monte Carlo determinism/branching and CPM on a REAL mcp-schedule snapshot (cross-checked against the
independent pure-Python CPM that fills the stored floats). Oracle comparisons live in ``evals/test_t09_schedule_*.py``."""
from __future__ import annotations

import datetime as dt
import json
import random
import sqlite3
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client
from mcp_schedule import cpm as pure_cpm
from mcp_schedule.seed import seed_database
from mcp_schedule.store import ScheduleStore

from mcp_schedule_risk import cpm, montecarlo
from mcp_schedule_risk.fixture import load_scenario
from mcp_schedule_risk.server import SERVER, build_server

pytestmark = pytest.mark.anyio
ARO_A = {"basis": "ARO_AFTER_APPROVED_SUBMITTALS", "lo_weeks": 34, "hi_weeks": 38}
FIXED_C = {"basis": "FIXED_SHIP_DATE_CONDITIONAL", "ship_date": "2027-10-15", "approval_deadline": "2027-03-05"}
BASE = {"award_date": "2027-01-11", "need_date": "2027-12-01"}


async def forecast_env(c: Client, args: dict) -> dict:
    """The whole envelope of a forecast_delivery that is allowed to be flagged (status != ERROR), contract-checked."""
    r = await c.call_tool("forecast_delivery", args)
    sc = r.structured_content
    validate_boundary(SERVER, "forecast_delivery", sc)
    assert unexpected_nulls(sc) == [] and sc["status"] != "ERROR" and not r.is_error, sc
    return sc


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


@pytest.fixture
async def world(tmp_path: Path):
    blobs = tmp_path / "blobs"
    db = tmp_path / "schedule.db"
    seed_database(db)
    store = ScheduleStore(db, blob_dir=blobs)
    ref = (await store.get_schedule())["schedule_ref"]
    yield build_server(blob_dir=blobs), ref, db, blobs
    store.close()


async def test_forecast_is_deterministic_seeded_and_vendor_stream_independent(world):
    server, *_ = world
    async with Client(server) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER])
        a = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE})
        assert a == await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE})
        assert a["vendor_id"] == "V-A" and set(a["dates"]) == {"P50", "P80", "P95"}
        assert a["dates"]["P50"] < a["dates"]["P80"] < a["dates"]["P95"]
        assert [d["factor"] for d in a["drivers"]][0] == "manufacturing" and all(-1 <= d["spearman_rho"] <= 1 for d in a["drivers"])
        # another seed changes the draw; n_samples is honoured
        s2 = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "seed": 7})
        assert s2["weeks_from_award"] != a["weeks_from_award"]
        small = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "n_samples": 1000})
        assert small["weeks_from_award"] != a["weeks_from_award"]
        # a vendor's numbers never depend on which other vendors were forecast first
        b1 = await call(c, "forecast_delivery", {"vendor_id": "V-B", "lead_time": ARO_A, **BASE})
        b2 = await call(c, "forecast_delivery", {"vendor_id": "V-B", "lead_time": ARO_A, **BASE})
        assert b1 == b2 and b1["weeks_from_award"] != a["weeks_from_award"]  # distinct stream + distinct slip tail


async def test_forecast_branches_on_lead_time_basis_and_proposes_mitigations_only_when_late(world):
    server, *_ = world
    async with Client(server) as c:
        aro = await call(c, "forecast_delivery", {"vendor_id": "V-C", "lead_time": ARO_A, **BASE})
        fixed = await call(c, "forecast_delivery", {"vendor_id": "V-C", "lead_time": FIXED_C, **BASE})
        assert aro["weeks_from_award"] != fixed["weeks_from_award"]
        assert "fixed_ship_slip" in [d["factor"] for d in fixed["drivers"]] and "manufacturing" in [d["factor"] for d in aro["drivers"]]
        late = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE})
        assert late["float_at_p80_days"] < 0 and late["p_on_time"] < 0.8
        assert late["mitigations"] and all(m["est_days_saved"] >= 1 and m["action"] and m["requires"] for m in late["mitigations"])
        assert [m["est_days_saved"] for m in late["mitigations"]] == sorted((m["est_days_saved"] for m in late["mitigations"]), reverse=True)
        assert "mitigations" not in fixed and fixed["float_at_p80_days"] >= 0
        # a later need date flips float and drops the mitigations
        ok = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "need_date": "2028-03-01"})
        assert ok["float_at_p80_days"] > 0 and ok["p_on_time"] > 0.99 and "mitigations" not in ok


async def test_forecast_rejects_unknown_vendors_and_bad_inputs(world):
    server, *_ = world
    async with Client(server) as c:
        for bad in [{"basis": "WEEKS_ARO"}, {"basis": "ARO_AFTER_APPROVED_SUBMITTALS", "lo_weeks": 40, "hi_weeks": 30},
                    {"basis": "ARO_AFTER_APPROVED_SUBMITTALS"}, {"basis": "FIXED_SHIP_DATE_CONDITIONAL", "ship_date": "2027-10-15"},
                    {}]:
            await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": bad, **BASE}, error="INVALID_INPUT")
        await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, "award_date": "2027-12-01", "need_date": "2027-01-11"}, error="INVALID_INPUT")
        await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "model_ref": "sha256:" + "0" * 64}, error="NOT_FOUND")
        await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "model_ref": "whatever"}, error="INVALID_INPUT")


async def test_model_ref_blob_replaces_the_packaged_model(world):
    server, _, _, blobs = world
    sc = load_scenario()
    custom = {"schedule_model": {**sc["schedule_model"], "seed": 99, "n_samples": 4000},
              "vendors": [{"vendor_id": "V-Z", "history": {"mean_slip_weeks": 0.5}}]}
    aid, _ = BlobStore(blobs).put_bytes(json.dumps(custom).encode())
    async with Client(server) as c:
        z = await call(c, "forecast_delivery", {"vendor_id": "V-Z", "lead_time": ARO_A, **BASE, "model_ref": aid})
        assert z["vendor_id"] == "V-Z"
        a = await forecast_env(c, {"vendor_id": "V-A", "lead_time": ARO_A, **BASE, "model_ref": aid})   # R-56: absent -> prior band
        assert a["status"] == "NEEDS_HUMAN" and a["warnings"][0]["code"] == "PRIOR_BAND"


async def test_critical_path_equals_the_independent_pure_python_cpm_and_stored_floats(world):
    server, ref, db, _ = world
    async with Client(server) as c:
        out = await call(c, "critical_path", {"schedule_ref": ref})
    assert len(out["tasks"]) == 60
    stored = {r[0]: r[1:] for r in sqlite3.connect(db).execute(
        "SELECT task_code, early_start, early_finish, late_start, late_finish, total_float_days FROM sched_tasks")}
    got = {t["task_code"]: (t["early_start"], t["early_finish"], t["late_start"], t["late_finish"], t["total_float_days"])
           for t in out["tasks"]}
    assert got == stored  # networkx CPM == seeded (pure Python) CPM, task by task
    assert all(t["critical"] == (t["total_float_days"] <= 0) for t in out["tasks"])
    assert out["critical_path"] == ["PR-SWGR-2A-RFQ", "PR-SWGR-2A-AWD", "PR-SWGR-2A-PO", "PR-SWGR-2A-SUB", "PR-SWGR-2A-REV",
                                    "PR-SWGR-2A-MFG", "PR-SWGR-2A-FWT", "PR-SWGR-2A-REL", "PR-SWGR-2A-SHP", "PR-SWGR-2A-DLV",
                                    "PR-SWGR-2A-SET", "PR-SWGR-2A-TRM", "PR-SWGR-2A-ENR", "PR-CX-L4L5", "PR-CX-IST", "PR-CX-COMPLETE"]


def _random_network(rng: random.Random, n: int):
    codes = [f"T{i:02d}" for i in range(n)]
    tasks = {c: {"task_code": c, "duration_days": rng.randint(0, 20), "constraint_type": None, "constraint_date": None,
                 "task_name": c, "wbs": "x", "is_long_lead": False} for c in codes}
    rels = []
    for j in range(1, n):
        for i in rng.sample(range(j), k=min(j, rng.randint(1, 3))):
            rels.append({"pred": codes[i], "succ": codes[j], "rel_type": rng.choice(["FS", "FS", "SS", "FF", "SF"]),
                         "lag_days": rng.randint(-3, 10)})
    for c in rng.sample(codes, 3):
        tasks[c]["constraint_type"] = rng.choice(["START_ON_OR_AFTER", "FINISH_ON_OR_BEFORE", "MANDATORY_FINISH"])
        tasks[c]["constraint_date"] = (dt.date(2027, 1, 1) + dt.timedelta(days=rng.randint(10, 80))).isoformat()
    return tasks, rels


def test_two_independent_cpm_implementations_agree_on_random_networks():
    rng = random.Random(1234)
    for _ in range(40):
        tasks, rels = _random_network(rng, rng.randint(5, 25))
        snap = {"schema": "amber.schedule/1", "data_date": "2027-01-01", "tasks": list(tasks.values()), "relationships": rels}
        fast = pure_cpm.compute(tasks, rels, dt.date(2027, 1, 1))
        slow = cpm.compute(cpm.build_graph(snap), dt.date(2027, 1, 1))
        for c, v in fast.items():
            assert (v["early_start"], v["early_finish"], v["late_start"], v["late_finish"], v["total_float_days"]) == (
                slow.es[c].isoformat(), slow.ef[c].isoformat(), slow.ls[c].isoformat(), slow.lf[c].isoformat(), slow.float_days[c])


async def test_impact_on_successors_pushes_the_chain_and_reports_project_delta(world):
    server, ref, db, _ = world
    async with Client(server) as c:
        r = await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-SWGR-2A-DLV", "new_finish_date": "2027-12-13"})
        assert r["project_finish_delta_days"] == 12  # delivery is on the critical path: every day lands on the project
        by = {i["task_code"]: i for i in r["impacted"]}
        assert {"PR-SWGR-2A-SET", "PR-SWGR-2A-TRM", "PR-SWGR-2A-ENR", "PR-CX-L4L5", "PR-CX-IST", "PR-CX-COMPLETE"} <= set(by)
        assert by["PR-SWGR-2A-SET"]["old_finish"] == "2027-12-15" and by["PR-SWGR-2A-SET"]["new_finish"] == "2027-12-27"
        assert "PR-SWGR-2A-DLV" not in by
        for crit in ("PR-SWGR-2A-SET", "PR-SWGR-2A-TRM", "PR-SWGR-2A-ENR", "PR-CX-L4L5", "PR-CX-IST", "PR-CX-COMPLETE"):
            assert by[crit]["float_consumed_days"] == 0  # critical tasks have no float to burn
        assert by["PR-EPMS"]["float_consumed_days"] == 12  # an off-chain successor with float absorbs the whole slip
        # a task WITH float absorbs a slip: air handler delivery (float 60, finishes 2027-09-22) 50 days late
        r2 = await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-CRAH-DLV", "new_finish_date": "2027-11-11"})
        assert r2["project_finish_delta_days"] == 0
        by2 = {i["task_code"]: i for i in r2["impacted"]}
        assert by2["PR-CRAH-SET"] == {"task_code": "PR-CRAH-SET", "old_finish": "2027-11-26", "new_finish": "2027-12-11", "float_consumed_days": 15}
        assert set(by2) == {"PR-CRAH-SET", "PR-CHW-FLUSH", "PR-CHW-START"}  # exactly the pushed successors, no more
        # past the float (70 days) the overflow lands on the project finish
        r3 = await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-CRAH-DLV", "new_finish_date": "2027-12-01"})
        assert r3["project_finish_delta_days"] == 10 and by2["PR-CRAH-SET"]["float_consumed_days"] == 15
        # pulling a finish earlier never consumes float
        early = await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-CRAH-DLV", "new_finish_date": "2027-09-20"})
        assert all(i["float_consumed_days"] == 0 for i in early["impacted"])
        await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-SWGR-2A-DLV", "new_finish_date": "2026-01-01"}, error="INVALID_INPUT")
        await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "NOPE", "new_finish_date": "2027-12-13"}, error="NOT_FOUND")
        await call(c, "impact_on_successors", {"schedule_ref": ref, "task_code": "PR-SWGR-2A-DLV", "new_finish_date": "soon"}, error="INVALID_INPUT")


async def test_schedule_ref_errors_missing_malformed_and_cyclic(world):
    server, ref, db, blobs = world
    store = BlobStore(blobs)
    snap = json.loads(store.get(ref))
    cyclic = {**snap, "relationships": [*snap["relationships"], {"pred": "PR-CX-COMPLETE", "succ": "PR-SWGR-2A-RFQ", "rel_type": "FS", "lag_days": 0}]}
    dangling = {**snap, "relationships": [{"pred": "PR-NOPE", "succ": "PR-SWGR-2A-RFQ", "rel_type": "FS", "lag_days": 0}]}
    ids = {k: store.put_bytes(json.dumps(v).encode())[0] for k, v in {"cyclic": cyclic, "dangling": dangling, "other": {"schema": "x"}}.items()}
    async with Client(server) as c:
        await call(c, "critical_path", {"schedule_ref": "sha256:" + "0" * 64}, error="NOT_FOUND")
        await call(c, "critical_path", {"schedule_ref": ids["cyclic"]}, error="INVALID_INPUT")
        await call(c, "critical_path", {"schedule_ref": ids["dangling"]}, error="INVALID_INPUT")
        await call(c, "critical_path", {"schedule_ref": ids["other"]}, error="INVALID_INPUT")
        not_json = store.put_bytes(b"not json")[0]
        await call(c, "critical_path", {"schedule_ref": not_json}, error="INVALID_INPUT")


def test_model_streams_are_stable_per_vendor():
    m = montecarlo.ScheduleModel.from_scenario(load_scenario())
    assert m.vendor_ids == ("V-A", "V-B", "V-C", "V-D", "V-X")
    assert [m.stream_index(v) for v in ("V-A", "V-B", "V-C")] == [0, 1, 2]


# ---------------------------------------------------------------------------------------------- R-56 / R-14b guards
PRIOR_KEYS = ("basis=prior", "reason=", "source=pooled_model_prior")


async def test_unknown_vendor_gets_a_flagged_wide_prior_band_not_not_found(world):
    server, *_ = world
    async with Client(server) as c:
        known = await call(c, "forecast_delivery", {"vendor_id": "V-D", "lead_time": ARO_A, **BASE})
        for vid in ("V-E", "V-NOPE"):
            env = await forecast_env(c, {"vendor_id": vid, "lead_time": ARO_A, **BASE})
            assert env["status"] == "NEEDS_HUMAN" and env["result"]["vendor_id"] == vid
            w = next(x for x in env["warnings"] if x["code"] == "PRIOR_BAND")
            assert all(k in w["message"] for k in PRIOR_KEYS) and "VENDOR_NOT_IN_MODEL" in w["message"]
            assert env["hitl"]["required"] and not env["hitl"]["blocking"] and env["hitl"]["reasons"][0]["trigger_type"] == "LOW_CONFIDENCE"
            assert env["confidence"]["band"] == "LOW"
            # the prior is wider than the worst vendor in the model (V-D has the largest recorded slip, 4.0 weeks)
            assert env["result"]["weeks_from_award"]["P95"] > known["weeks_from_award"]["P95"]
        a = await forecast_env(c, {"vendor_id": "V-E", "lead_time": ARO_A, **BASE})
        b = await forecast_env(c, {"vendor_id": "V-E", "lead_time": ARO_A, **BASE})
        assert a["result"] == b["result"]                                       # deterministic


async def test_vendor_in_model_without_history_is_labelled_no_history_not_absent(world):
    server, _, _, blobs = world
    sc = load_scenario()
    custom = {"schedule_model": sc["schedule_model"], "vendors": [{"vendor_id": "V-H"}, {"vendor_id": "V-Z", "history": {"mean_slip_weeks": 1.0}}]}
    aid, _ = BlobStore(blobs).put_bytes(json.dumps(custom).encode())
    async with Client(server) as c:
        nh = await forecast_env(c, {"vendor_id": "V-H", "lead_time": ARO_A, **BASE, "model_ref": aid})
        absent = await forecast_env(c, {"vendor_id": "V-Q", "lead_time": ARO_A, **BASE, "model_ref": aid})
        assert "NO_SLIP_HISTORY" in nh["warnings"][0]["message"] and "VENDOR_NOT_IN_MODEL" in absent["warnings"][0]["message"]
        known = await call(c, "forecast_delivery", {"vendor_id": "V-Z", "lead_time": ARO_A, **BASE, "model_ref": aid})
        assert nh["result"]["weeks_from_award"]["P95"] > known["weeks_from_award"]["P95"]


async def test_known_vendor_forecast_is_unflagged_and_unchanged_by_the_prior_path(world):
    server, *_ = world
    async with Client(server) as c:
        env = await forecast_env(c, {"vendor_id": "V-A", "lead_time": ARO_A, **BASE})
        assert env["status"] == "OK" and not env.get("warnings") and not env["hitl"]["required"]


@pytest.mark.parametrize("basis", ["UNSTATED", "ARO"])
async def test_lead_time_of_40_weeks_forecasts_instead_of_failing_the_node(world, basis):
    server, *_ = world
    lead = {"basis": basis, "lo_weeks": 40, "hi_weeks": 40, "raw": "40 weeks"}
    async with Client(server) as c:
        env = await forecast_env(c, {"vendor_id": "V-A", "lead_time": lead, **BASE})
        assert env["status"] == "NEEDS_HUMAN" and env["warnings"][0]["code"] == "LEAD_BASIS_ASSUMED"
        assert env["hitl"]["required"] and not env["hitl"]["blocking"]
        ref = await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": {**ARO_A, "lo_weeks": 40, "hi_weeks": 40}, **BASE})
        assert env["result"] == ref                                              # same numbers as the stated-basis reading
        await call(c, "forecast_delivery", {"vendor_id": "V-A", "lead_time": {"basis": "UNSTATED"}, **BASE}, error="INVALID_INPUT")
