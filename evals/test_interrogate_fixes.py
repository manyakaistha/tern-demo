"""Regression tests for the adversarial-review findings of GitHub issue #18 (steering on terminal jobs,
verified-report completeness, T-17 cost capture). Real SQLite stores and blobs; no mocks."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import specialist_usage
from amber_harness.planner.steering import steer
from amber_harness.reports import _ANCHORS, verified_report
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing, SpanRecorder
from amber_specialist_common.llm import LlmUsage
from amber_specialist_common.llm import Pricing as SpecialistPricing
from mcp_bid_leveler.extract import usage_warning

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_economics as rep  # noqa: E402

pytestmark = pytest.mark.anyio

PLAN = {"nodes": [{"id": "uses_date", "type": "derive", "params": {"constraints": ["required_on_site_date"]}},
                  {"id": "gate", "type": "hitl.approval", "params": {"title": "gate"}},
                  {"id": "after", "type": "derive"}],
        "edges": [["uses_date", "gate"], ["gate", "after"]]}
INSTRUCTION = "need date moves to 2027-11-15"


# ------------------------------------------------------------------------------------------ F1 steering
async def _job(tmp_path):
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS,
                 connectors={"email": SandboxMail(tmp_path / "mail.db")}, clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    job, _ = await eng.create_job(goal_text="engine behaviour test job", client_request_id="req-steer-terminal",
                                  goal_spec={"job_type": "generic", "objective": "t",
                                             "required_on_site_date": "2027-12-01"})
    await eng.submit_plan(job, PLAN)
    await eng.run_until_quiescent()
    return eng, job


def _snapshot(path):
    db = sqlite3.connect(path)
    try:
        return (list(db.execute("SELECT goal_spec, status FROM jobs")),
                db.execute("SELECT COUNT(*) FROM event_log").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM event_log WHERE event_type='CONSTRAINT_CHANGED'").fetchone()[0],
                list(db.execute("SELECT node_id, status FROM dag_nodes ORDER BY node_id")))
    finally:
        db.close()


@pytest.mark.parametrize("terminal", ["CANCELLED", "SUCCEEDED", "FAILED"])
@pytest.mark.parametrize("confirm", [True, False])
async def test_steer_refuses_terminal_job_without_writing(tmp_path, terminal, confirm):
    eng, job = await _job(tmp_path)
    try:
        if terminal == "CANCELLED":
            await eng.cancel_job(job, reason="x", requested_by="me")
        else:
            await eng.store.tx(lambda c: c.execute("UPDATE jobs SET status=? WHERE job_id=?", (terminal, job)))
        before = _snapshot(tmp_path / "harness.db")
        with pytest.raises(ToolFailure) as caught:
            await steer(eng, job, INSTRUCTION, confirm, "me")
        assert caught.value.code == "CONFLICT" and terminal in caught.value.message
        assert _snapshot(tmp_path / "harness.db") == before
    finally:
        await eng.close()


async def test_steer_still_applies_to_live_job(tmp_path):
    eng, job = await _job(tmp_path)
    try:
        out = await steer(eng, job, INSTRUCTION, True, "me")
        assert out["applied"] is True and "uses_date" in out["invalidated_nodes"]
        assert _snapshot(tmp_path / "harness.db")[2] == 1
    finally:
        await eng.close()


# ------------------------------------------------------------------------------------ F2/F3 reports
class _Store:
    def __init__(self, rows, blobs):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("create table dag_nodes(job_id,node_id,status,output_ref)")
        for row in rows:
            self.db.execute("insert into dag_nodes values('j',?,?,?)", row)
        self.blobs = blobs

    async def read(self, fn):
        return fn(self.db)


class _Eng:
    def __init__(self, rows, blobs):
        self.store = _Store(rows, blobs)


class _Report:
    def __init__(self, tmp_path):
        self.blobs = BlobStore(tmp_path / "blobs")
        self.art, _ = self.blobs.put_bytes(b"source document")

    def put(self, obj):
        return self.blobs.put_bytes(json.dumps(obj).encode())[0]

    def cit(self, text):
        c = {"artifact_id": self.art, "anchor_type": "text", "quoted_text": text, "verified": True}
        body = {k: v for k, v in c.items() if k in _ANCHORS}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        c["citation_id"] = "cit_" + digest[:16]
        return c

    def quote(self, vendor, total, weeks, status="SUCCEEDED"):
        pt, li, ld = (self.cit(f"{vendor} {k} {v}") for k, v in (("total", total), ("line", total), ("lead", weeks)))
        env = {"result": {"vendor_id": vendor, "printed_total": {"amount": total, "citation_id": pt["citation_id"]},
                          "line_items": [{"amount": total, "citation_id": li["citation_id"]}],
                          "lead_time": {"weeks": weeks, "citation_id": ld["citation_id"]}},
               "citations": [pt, li, ld]}
        return (f"quote:{vendor}", status, self.put({"compliance": {"findings": []}, "result_ref": self.put(env)}))

    def tab_row(self, vendor, total):
        return {"vendor_id": vendor, "printed_total": total, "line_item_sum": total, "arithmetic_delta": 0,
                "leveled_total": total, "adders": []}

    def level(self, *rows):
        return ("level_bids", "SUCCEEDED", self.put({"result": {"bid_tab": list(rows)}, "citations": []}))

    def forecast(self, vendor):
        return (f"schedule_risk:{vendor}", "SUCCEEDED", self.put({"schedule": {"p80_arrival": "2027-10-01"}}))

    async def report(self, rows, kind):
        return await verified_report(_Eng(rows, self.blobs), {"job_id": "j", "report_kind": kind})


async def test_risk_register_not_final_when_quoted_vendor_has_no_forecast(tmp_path):
    w = _Report(tmp_path)
    r = await w.report([w.quote("V-A", 100, 10), w.quote("V-B", 50, 12), w.forecast("V-A")], "risk_register")
    assert r.result["is_final"] is False and r.result["unverified_claims"] >= 1
    assert any("V-B" in x["message"] and "forecast" in x["message"] for x in r.warnings or [])
    assert "quote:V-B" not in r.result["body"]["data"]


async def test_risk_register_final_when_every_quoted_vendor_has_forecast(tmp_path):
    w = _Report(tmp_path)
    r = await w.report([w.quote("V-A", 100, 10), w.quote("V-B", 50, 12), w.forecast("V-A"), w.forecast("V-B")],
                       "risk_register")
    assert r.result["is_final"] is True and r.result["unverified_claims"] == 0 and not r.warnings


async def test_bid_tab_not_final_when_succeeded_quoted_vendor_missing_from_tab(tmp_path):
    w = _Report(tmp_path)
    r = await w.report([w.quote("V-A", 100, 10), w.quote("V-B", 50, 12), w.level(w.tab_row("V-A", 100))], "bid_tab")
    assert r.result["is_final"] is False and r.result["unverified_claims"] >= 1
    assert any("V-B" in x["message"] and "bid tab" in x["message"] for x in r.warnings or [])


async def test_bid_tab_final_when_every_succeeded_vendor_is_tabulated(tmp_path):
    w = _Report(tmp_path)
    r = await w.report([w.quote("V-A", 100, 10), w.quote("V-B", 50, 12),
                        w.level(w.tab_row("V-A", 100), w.tab_row("V-B", 50))], "bid_tab")
    assert r.result["is_final"] is True and r.result["unverified_claims"] == 0


# ------------------------------------------------------------------------------------------- F4 T-17
CFG = {"label": "live", "provider": "anthropic", "production": True, "models_configured": ["claude-sonnet-5-5"],
       "env_set": {}, "pricing_version": "p", "pricing_note": None}
OK_MCP = [{"name": "mcp-bid-leveler/extract_quote", "ms": 5, "status": "OK", "usage": {"llm_calls": 0}}]


def _build(spans):
    run = {"run": 1, "exit_code": 0, "errored": False, "wall_clock_s": 1.0, "started_at": "t", "_spans": spans}
    return rep.build_report(argparse.Namespace(runs=1), CFG, [run], "2026-01-01T00:00:00+00:00")


def _spans(llm=(), mcp=()):
    return {"nodes": [], "llm": list(llm), "mcp": list(mcp), "v_job_economics": [], "jobs": [], "harness_db": "x"}


def _llm(**kw):
    return {"name": "p", "model": "claude-sonnet-5-5", "input": 1, "cache_write": 0, "cache_read": 0, "output": 1,
            "cost": 0.001, "ms": 1, "status": "OK", **kw}


async def test_unpriced_llm_span_makes_cost_inconclusive(tmp_path):
    run_dir = tmp_path / "run-1" / "x"
    run_dir.mkdir(parents=True)
    store = HarnessStore(run_dir / "harness.db")
    recorder = SpanRecorder(store, Pricing.load(ROOT / "config" / "pricing.yaml"))
    await recorder.observe_llm("job1", "planner.goal", LlmUsage(calls=1, input_tokens=100000, output_tokens=50000,
                                                                models=["some-unpriced-model"]), 10)
    spans = rep.read_run(tmp_path / "run-1")
    spans["mcp"] = OK_MCP
    r = _build(spans)
    assert r["cost"]["verdict"] == "INCONCLUSIVE"
    assert any("cost_unavailable" in x for x in r["cost"]["reasons"])


def test_priced_llm_span_stays_measured():
    r = _build(_spans([_llm()], [{"name": "mcp-bid-leveler/extract_quote", "ms": 5, "status": "OK",
                                  "usage": {"llm_calls": 1, "cost_usd": 0.5, "pricing_version": "p"}}]))
    assert r["cost"]["verdict"] == "MEASURED"


def test_specialist_usage_without_cost_usd_makes_cost_inconclusive():
    msg = "llm_calls=3, input_tokens=90000, output_tokens=20000, models=" + str(["claude-sonnet-5-5"] * 60)
    usage = specialist_usage({"warnings": [{"code": "LLM_USAGE", "message": msg[:900]}]})
    assert usage["llm_calls"] == 3 and "cost_usd" not in usage
    r = _build(_spans([_llm()], [{"name": "mcp-bid-leveler/extract_quote", "ms": 5, "status": "OK", "usage": usage}]))
    assert r["cost"]["verdict"] == "INCONCLUSIVE"
    assert any("cost_usd" in x for x in r["cost"]["reasons"])


def test_real_specialist_usage_message_keeps_cost_usd_under_truncation():
    """The 900-char cut can only drop the tail; cost_usd and pricing_version precede the models list."""
    usage = LlmUsage(calls=7, input_tokens=123456, output_tokens=7890, models=["claude-sonnet-5-5"] * 200)
    pricing = SpecialistPricing.default()
    (warning,) = usage_warning(usage, pricing)
    assert len(warning["message"]) == 900  # the models list really is cut
    parsed = specialist_usage({"warnings": [warning]})
    assert parsed["cost_usd"] == pricing.cost_usd(usage) and parsed["pricing_version"] == pricing.version
    r = _build(_spans([_llm()], [{"name": "mcp-bid-leveler/extract_quote", "ms": 5, "status": "OK", "usage": parsed}]))
    assert r["cost"]["verdict"] == "MEASURED"


# ------------------------------------------------------------------------ F1b completed job + claim guard
async def test_steer_on_genuinely_completed_job_does_not_reopen_it(tmp_path):
    from amber_harness import core

    store = HarnessStore(tmp_path / "h.db", take_lock=False)
    eng = Engine(store, handlers={}, connectors={})
    job, _ = await eng.create_job(goal_text="g", client_request_id="r1",
                                  goal_spec={"required_on_site_date": "2027-01-01"})
    plan = {"nodes": [{"id": "a", "type": "t.read"}, {"id": "b", "type": "t.send"}], "edges": [["a", "b"]]}
    await eng._tx(lambda c: core.submit_plan(c, job, plan, {"t.read", "t.send"}, {"t.send"}))

    def finish(c):
        c.execute("UPDATE dag_nodes SET status='SUCCEEDED' WHERE job_id=?", (job,))
        core.write_reads(c, job, "a", [{"kind": "CONSTRAINT", "key": "required_on_site_date", "version": "v1"}])
        core.refresh_job_status(c, job)

    def snap(c):
        return (dict(c.execute("SELECT node_id, status FROM dag_nodes WHERE job_id=?", (job,)).fetchall()),
                c.execute("SELECT status FROM jobs WHERE job_id=?", (job,)).fetchone()[0])

    await eng._tx(finish)
    before = await eng._tx(snap)
    assert before[1] == "SUCCEEDED"
    with pytest.raises(ToolFailure) as caught:
        await steer(eng, job, INSTRUCTION, True, "reviewer")
    assert caught.value.code == "CONFLICT"
    assert await eng._tx(snap) == before
    claimed = await eng._tx(lambda c: core.claim_ready(c, now="9999", limit=10, owner="o", lease_until="9999"))
    assert claimed == []
    store.close()


async def test_cancelled_job_nodes_are_never_promoted_or_claimed(tmp_path):
    from amber_harness import core

    eng, job = await _job(tmp_path)
    try:
        await eng.cancel_job(job, reason="x", requested_by="me")
        await eng.store.tx(lambda c: c.execute("UPDATE dag_nodes SET status='PENDING' WHERE node_id='after'"))
        assert await eng._tx(lambda c: core.promote_ready(c, job)) == []
        await eng.store.tx(lambda c: c.execute("UPDATE dag_nodes SET status='READY' WHERE node_id='after'"))
        assert await eng._tx(lambda c: core.claim_ready(c, now="9999", limit=10, owner="o", lease_until="9999")) == []
    finally:
        await eng.close()


# ------------------------------------------------------------------------------- F5 cited-text support
class _Evidence(_Report):
    def quote_with(self, vendor, printed, printed_text, lines):
        """lines: [(amount, cited_text)]"""
        pt = self.cit(printed_text)
        cl = [self.cit(t) for _, t in lines]
        env = {"result": {"vendor_id": vendor, "printed_total": {"amount": printed, "citation_id": pt["citation_id"]},
                          "line_items": [{"amount": a, "citation_id": c["citation_id"]}
                                         for (a, _), c in zip(lines, cl, strict=True)],
                          "lead_time": {"weeks": 4, "citation_id": pt["citation_id"]}},
               "citations": [pt, *cl]}
        return ("quote:" + vendor, "SUCCEEDED", self.put({"compliance": {"findings": []}, "result_ref": self.put(env)}))

    def row(self, printed, line_sum, delta, leveled):
        return {"vendor_id": "V-A", "printed_total": printed, "line_item_sum": line_sum, "arithmetic_delta": delta,
                "leveled_total": leveled, "adders": []}


async def test_bid_tab_control_with_supporting_cited_text_is_final(tmp_path):
    w = _Evidence(tmp_path)
    r = await w.report([w.quote_with("V-A", 1000, "Total $1,000.00", [(1000, "Line $1,000.00")]),
                        w.level(w.row(1000, 1000, 0, 1000))], "bid_tab")
    assert r.result["is_final"] is True and r.result["unverified_claims"] == 0 and not r.warnings


async def test_bid_tab_amount_contradicted_by_cited_text_is_not_final(tmp_path):
    w = _Evidence(tmp_path)
    r = await w.report([w.quote_with("V-A", 1000, "Total $1,200.00", [(1000, "Line $1,200.00")]),
                        w.level(w.row(1000, 1000, 0, 1000))], "bid_tab")
    assert r.result["is_final"] is False and r.result["unverified_claims"] >= 1
    assert any("not supported by its cited text" in x["message"] for x in r.warnings or [])


async def test_bid_tab_printed_total_error_is_surfaced_as_flag_but_stays_final(tmp_path):
    """Blueprint 2.2/14.1: V-A's printed total being off is a flagged feature (banner), not a blocker."""
    w = _Evidence(tmp_path)
    r = await w.report([w.quote_with("V-A", 1200, "Total $1,200.00", [(1000, "Line $1,000.00")]),
                        w.level(w.row(1200, 1000, -200, 1000))], "bid_tab")
    assert r.result["is_final"] is True and r.result["unverified_claims"] == 0
    flags = [x for x in r.warnings or [] if x["code"] == "ARITHMETIC_DELTA"]
    assert len(flags) == 1 and "V-A" in flags[0]["message"] and "-200" in flags[0]["message"]


# ----------------------------------------------------------------------------------- F7 planner usage
async def test_planner_usage_recorded_on_idempotent_retry(tmp_path, monkeypatch):
    import amberd.server as srv
    from amber_harness.llm import LlmUsage as HarnessUsage
    from amber_harness.templates import load_templates
    from mcp import Client

    async def fake_parse_goal(text, overrides, templates, router=None):
        return {"job_type": "generic", "objective": text, "unresolved_fields": []}, (
            HarnessUsage(calls=1, input_tokens=900, output_tokens=120, models=["gpt-probe"]), 12)

    monkeypatch.setattr(srv, "parse_goal", fake_parse_goal)
    db = tmp_path / "h.db"
    store = HarnessStore(db, take_lock=False)
    engine = Engine(store, handlers={}, connectors={})
    server = srv.build_server(engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[])
    async with Client(server) as c:
        args = {"goal_text": "probe goal text", "client_request_id": "retry-probe-1"}
        first = await c.call_tool("create_procurement_job", args)
        second = await c.call_tool("create_procurement_job", args)
    assert not first.is_error and not second.is_error
    conn = sqlite3.connect(db)
    spans = conn.execute("SELECT span_kind, name FROM telemetry_spans").fetchall()
    llm_calls = conn.execute("SELECT llm_calls FROM jobs").fetchall()
    conn.close()
    assert spans == [("LLM", "planner.goal")] * 2 and llm_calls == [(2,)]
    store.close()


async def test_planner_usage_reported_when_reply_fails_schema():
    from amber_harness.planner import goals
    from amber_specialist_common.llm import LlmResult

    class Router:  # a billed reply that fails the planner's own schema
        async def complete(self, *, system, messages, schema):
            return LlmResult(data={"job_type": 7}, usage=LlmUsage(calls=1, input_tokens=5, output_tokens=5,
                                                                   models=["claude-sonnet-5-5"]))

    _, usage = await goals.parse_goal("buy switchgear", {}, {}, Router())
    assert usage is not None and usage[0].calls == 1
