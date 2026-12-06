"""T-09 (schedule risk) against the oracle, THROUGH the real tool over Streamable HTTP (subprocess servers, shared blob dir).

* percentiles/dates/weeks/float equal ``fixtures/ground_truth.json -> schedule_risk`` EXACTLY with the fixture seed;
* P(on time) within +/-0.005 of the oracle AND of the brief's rounded targets (V-A 0.62, V-B 1.00, V-C 1.00);
* V-A's P80 lands 12 days after the need date, and that need date comes from mcp-schedule (not hand-typed);
* the CPM tool agrees: pushing delivery to V-A's P80 moves the project finish by exactly those 12 days.
Command: ``pytest evals/test_t09_schedule_forecast.py`` (20k samples, numpy 2.5.5 default_rng([seed, vendor_index])).
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc, call  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]
SC = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
GT = json.loads((ROOT / "fixtures" / "ground_truth.json").read_text())["schedule_risk"]
VENDORS = {v["vendor_id"]: v for v in SC["vendors"]}
LEADS = {"V-A": VENDORS["V-A"]["quote"]["lead_time"], "V-B": VENDORS["V-B"]["rev_b"]["lead_time"],
         "V-C": VENDORS["V-C"]["quote"]["lead_time"]}
BRIEF_P_ON_TIME = {"V-A": 0.62, "V-B": 1.00, "V-C": 1.00}


@pytest.fixture
async def servers(tmp_path):
    blobs = tmp_path / "blobs"
    sched = ServerProc("mcp_schedule", tmp_path, ["--db", str(tmp_path / "schedule.db"), "--blob-dir", str(blobs)])
    risk = ServerProc("mcp_schedule_risk", tmp_path, ["--blob-dir", str(blobs)])
    sched.start()
    risk.start()
    try:
        async with Client(sched.url) as s, Client(risk.url) as r:
            yield s, r
    finally:
        sched.stop()
        risk.stop()


async def forecast(r: Client, vid: str, need: str) -> dict:
    return (await call(r, "mcp-schedule-risk", "forecast_delivery", {
        "vendor_id": vid, "lead_time": LEADS[vid], "award_date": SC["project"]["planned_award_date"], "need_date": need}))["result"]


async def test_percentiles_exact_and_p_on_time_within_tolerance(servers):
    s, r = servers
    need = (await call(s, "mcp-schedule", "need_date", {"package_id": SC["project"]["package_id"]}))["result"]["need_date"]
    assert need == SC["project"]["required_on_site_date"] == "2027-12-01"
    for vid in ("V-A", "V-B", "V-C"):
        out = await forecast(r, vid, need)
        gt = GT[vid]
        assert out["dates"] == gt["dates"], vid
        assert out["weeks_from_award"] == gt["weeks_from_award"], vid
        assert out["float_at_p80_days"] == gt["float_at_p80_days"], vid
        assert abs(out["p_on_time"] - gt["p_on_time"]) <= 0.005, (vid, out["p_on_time"], gt["p_on_time"])
        assert abs(out["p_on_time"] - BRIEF_P_ON_TIME[vid]) <= 0.005, vid  # 0.6162 vs 0.62 is 0.0038 off
        assert (out["float_at_p80_days"] >= 0) == gt["p80_meets_need_date"], vid
        assert out["vendor_id"] == vid


async def test_v_a_p80_is_twelve_days_after_need_date_and_cpm_agrees(servers):
    s, r = servers
    need = (await call(s, "mcp-schedule", "need_date", {"package_id": "SWG-480V-DC02"}))["result"]["need_date"]
    a = await forecast(r, "V-A", need)
    assert dt.date.fromisoformat(a["dates"]["P80"]) - dt.date.fromisoformat(need) == dt.timedelta(days=12)
    assert a["float_at_p80_days"] == -12 and a["p_on_time"] < 0.7 and a["mitigations"]
    ref = (await call(s, "mcp-schedule", "get_schedule", {}))["result"]["schedule_ref"]
    imp = (await call(r, "mcp-schedule-risk", "impact_on_successors", {
        "schedule_ref": ref, "task_code": "PR-SWGR-2A-DLV", "new_finish_date": a["dates"]["P80"]}))["result"]
    assert imp["project_finish_delta_days"] == 12
    for ok in ("V-B", "V-C"):
        assert (await forecast(r, ok, need))["float_at_p80_days"] > 0  # the two vendors that meet the need date


async def test_vendor_streams_are_order_independent_and_repeatable(servers):
    s, r = servers
    need = SC["project"]["required_on_site_date"]
    forward = {v: await forecast(r, v, need) for v in ("V-A", "V-B", "V-C")}
    backward = {v: await forecast(r, v, need) for v in ("V-C", "V-B", "V-A")}
    assert forward == backward
    assert {v: forward[v]["dates"] for v in forward} == {v: GT[v]["dates"] for v in forward}
