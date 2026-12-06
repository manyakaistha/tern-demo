"""R1-M2 (issue #24, items 5-6): R-11 dates, R-06 infeasible award, and the R-56 / R-67 flags in the award output.

Real engine, ledger and receipts on SQLite files; the REAL ``mcp_schedule_risk`` server over Streamable HTTP; the real
ReadProcurementContext / ForecastQuote / Recommend / ApproveAward / DraftPurchaseOrder handlers. Only the upstream
extraction results (quote, leveled bid tab) are static stand-ins, because the extractors have their own tests.
Assertions are on ticket rows, node statuses, receipts and ERP-connector calls ("0 PO rows"), never on mocks.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_harness import core
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.mcp_pool import McpEndpoint
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import (ApproveAward, DraftPurchaseOrder, ForecastQuote, ReadProcurementContext, Recommend, _put,
                                    as_date, quote_validity)
from amber_harness.store import HarnessStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc  # noqa: E402

pytestmark = pytest.mark.anyio
SC = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
LEAD_B = {"basis": "ARO_AFTER_APPROVED_SUBMITTALS", "raw": "30-34 weeks ARO approved submittals", "lo_weeks": 30, "hi_weeks": 34}
NEED = "2027-12-01"
AWARD = "2027-01-11"
CTX = {"award_date": AWARD, "erp_item_id": "EQ-1", "budget_code": "26-2300-002", "scope_items": ["breaker_frame"]}


class CountingErp:
    name = "erp"

    def __init__(self) -> None:
        self.acts = 0

    async def act(self, action, args, *, idempotency_key, mode):
        self.acts += 1
        return {"external_ref": f"PO-{idempotency_key[:6]}"}

    async def lookup(self, action, *, idempotency_key):
        return None


class Static:
    """An upstream stand-in: returns ``out``; with ``blob`` also stores it and returns its ``result_ref``."""

    node_type = "test.static"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx, params):
        out = dict(params["out"])
        if "blob" in params:
            out["result_ref"] = _put(ctx, params["blob"])
        return out


def quote_blob(vid, lead, price=1294350):
    return {"result": {"vendor_id": vid, "rev": "B", "lead_time": {**lead, "citation_id": "c-lt"},
                       "printed_total": {"amount": price, "citation_id": "c-pt"},
                       "line_items": [{"amount": price, "citation_id": "c-li"}]}}


def bid_row(vid, price=1294350, adders=24000):
    return {"vendor_id": vid, "rev": "B", "line_item_sum": price, "leveled_total": price + adders,
            "adders": [{"scope_item": "breaker_frame", "amount": adders, "reason": "owner allowance", "citation_ids": ["c-ad"]}]}


def plan(vendors, *, validity=None):
    nodes = [{"id": "need_date", "type": "test.static", "params": {"out": {"result": {"need_date": NEED}}}},
             {"id": "project_context", "type": "procurement.context", "params": {"logical_name": "procurement_context"}},
             {"id": "level", "type": "test.static", "params": {"out": {"result": {
                 "bid_tab": [bid_row(v) for v, _ in vendors], "excluded": []}}}}]
    edges = [["project_context", "recommend"], ["need_date", "recommend"], ["level", "recommend"]]
    for v, lead in vendors:
        out = {"vendor_id": v, "compliance": {"findings": []}}
        if validity and v in validity:
            out["quote_validity"] = {"valid_until": validity[v], "quote_date": "2026-12-05", "message": "m"}
        nodes += [{"id": f"quote:{v}", "type": "test.static", "params": {"out": out, "blob": quote_blob(v, lead)}},
                  {"id": f"schedule_risk:{v}", "type": "procurement.forecast", "params": {
                      "quote": f"quote:{v}", "input": {"award_date": {"$out": "project_context", "path": "award_date"},
                                                       "need_date": {"$out": "need_date", "path": "result.need_date"}}}}]
        edges += [[f"quote:{v}", f"schedule_risk:{v}"], ["project_context", f"schedule_risk:{v}"],
                  ["need_date", f"schedule_risk:{v}"], [f"quote:{v}", "recommend"], [f"schedule_risk:{v}", "recommend"]]
    nodes += [{"id": "recommend", "type": "decide.recommend", "params": {
                  "level": "level", "quote_prefix": "quote:", "need_date": {"$out": "need_date", "path": "result.need_date"},
                  "award_date": {"$out": "project_context", "path": "award_date"}}},
              {"id": "hitl_award", "type": "procurement.award_approval", "params": {"recommendation": "recommend"}},
              {"id": "po_draft", "type": "procurement.po_draft", "params": {"approval": "hitl_award", "context": "project_context"}}]
    edges += [["recommend", "hitl_award"], ["hitl_award", "po_draft"], ["project_context", "po_draft"]]
    return {"nodes": nodes, "edges": edges}


@pytest.fixture(scope="module")
def risk_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("risk")
    proc = ServerProc("mcp_schedule_risk", tmp, ["--blob-dir", str(tmp / "blobs")])
    proc.start()
    yield proc.url
    proc.stop()


class World:
    def __init__(self, eng, erp, db, job):
        self.eng, self.erp, self.db, self.job = eng, erp, db, job

    def rows(self, sql, *a):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(sql, a).fetchall()
        finally:
            c.close()

    def out(self, node):
        [(ref,)] = self.rows("SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?", self.job, node)
        return json.loads(self.eng.store.blobs.get(ref))

    def statuses(self):
        return dict(self.rows("SELECT node_id, status FROM dag_nodes WHERE job_id=?", self.job))

    async def open_titles(self):
        return [t["title"] for t in (await self.eng.job_state(self.job))["open_hitl"]]

    def diff(self, title):
        [(d,)] = self.rows("SELECT proposed_diff FROM hitl_requests WHERE job_id=? AND title=?", self.job, title)
        return json.loads(d)

    async def resolve(self, prefix, decision="approve", **kw):
        t = next(t for t in (await self.eng.job_state(self.job))["open_hitl"] if t["title"].startswith(prefix))
        r = await self.eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision=decision,
                                        resolved_by="script:test", **kw)
        await self.eng.run_until_quiescent()
        return r


async def make_world(tmp_path, risk_url, goal, vendors, *, context=CTX, validity=None):
    erp = CountingErp()
    endpoints = {"mcp-schedule-risk": McpEndpoint("mcp-schedule-risk", risk_url), "mcp-erp": McpEndpoint("mcp-erp", "http://127.0.0.1:1/mcp")}
    handlers = {**BUILTIN_HANDLERS, "test.static": Static(), "procurement.context": ReadProcurementContext(),
                "procurement.forecast": ForecastQuote(endpoints), "decide.recommend": Recommend(),
                "procurement.award_approval": ApproveAward(), "procurement.po_draft": DraftPurchaseOrder(endpoints)}
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=handlers, connectors={"erp": erp},
                 clock=SimClock("2026-12-01T09:00:00Z"), retry_base_seconds=0.01)
    await eng.start()
    job, _ = await eng.create_job(goal_text="dates", client_request_id="req-dates-0001",
                                  goal_spec={"job_type": "procure_package", "objective": "t", **goal})
    await eng.submit_external_event(event_kind="document_uploaded", dedupe_key="ctx", job_id=job, payload={"kind": "procurement_context"}, artifacts=[{
        "logical_name": "procurement_context", "kind": "SOURCE_EMAIL", "mime_type": "application/json",
        "content_b64": base64.b64encode(json.dumps(context).encode()).decode()}])
    await eng.submit_plan(job, plan(vendors, validity=validity))
    await eng.run_until_quiescent()
    return World(eng, erp, tmp_path / "harness.db", job)


@pytest.fixture
async def worlds():
    made = []
    yield made
    for w in made:
        await w.eng.close()


async def build(worlds, *a, **kw):
    w = await make_world(*a, **kw)
    worlds.append(w)
    return w


def no_failed(w):
    assert "FAILED" not in w.statuses().values(), w.rows("SELECT node_id,status,last_error FROM dag_nodes WHERE job_id=?", w.job)


# ---- unit: deterministic parsing -------------------------------------------------------------------------------------

def test_quote_validity_is_parsed_from_the_warning_and_dates_are_strict_iso():
    q = {"warnings": [{"code": "QUOTE_VALIDITY", "message": "valid_until=2027-01-05; quote_date=2026-12-06; validity_days=30; text='x'"}]}
    assert quote_validity(q)["valid_until"] == "2027-01-05" and quote_validity({"warnings": []}) is None
    assert quote_validity({"warnings": [{"code": "QUOTE_VALIDITY", "message": "valid_until=unknown; quote_date=unknown"}]})["valid_until"] == "unknown"
    assert as_date("2027-03-15").isoformat() == "2027-03-15" and as_date("Mar 15") is None and as_date(None) is None


# ---- R-11 --------------------------------------------------------------------------------------------------------------

async def test_a_past_order_by_opens_an_expired_deadline_ticket_and_creates_no_po(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {"order_by_date": "2026-11-15"}, [("V-B", LEAD_B)])
    assert await w.open_titles() == ["Order-by deadline expired"]
    rec = w.out("recommend")
    assert rec["recommended_vendor"] is None and rec["infeasible"]["kind"] == "ORDER_BY_EXPIRED"
    assert rec["dates"]["as_of"] == "2026-12-01" and rec["dates"]["as_of_clock"] == "engine clock (UTC date)"
    assert any(m["constraint_patch"] == {"order_by_date": None} for m in rec["infeasible"]["mitigations"])
    assert w.diff("Order-by deadline expired")["effects"] == []
    await w.resolve("Order-by deadline expired")
    no_failed(w)
    assert w.erp.acts == 0 and w.rows("SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
    assert w.rows("SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]
    assert w.out("po_draft")["skipped"] == "NO_AWARD" and w.statuses()["po_draft"] == "SUCCEEDED"


async def test_march_15_order_by_reports_the_planned_award_forecast_and_the_order_by_sensitivity(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {"order_by_date": "2027-03-15"}, [("V-B", LEAD_B)])
    sched = w.out("schedule_risk:V-B")
    assert sched["award_date"] == AWARD and sched["schedule_at_order_by"]["award_date"] == "2027-03-15"
    p80_award, p80_order = sched["schedule"]["dates"]["P80"], sched["schedule_at_order_by"]["dates"]["P80"]
    assert p80_order > p80_award  # a later award can only deliver later
    print("V-B P80 at planned award", AWARD, "=", p80_award, "| at order_by 2027-03-15 =", p80_order)
    d = w.out("recommend")["dates"]
    assert d["planned_award_date"] == AWARD and d["order_by_date"] == "2027-03-15" and d["order_by_status"] == "OK"
    assert d["forecast_basis"] == "planned_award_date"  # NOT min(planned_award, order_by)
    assert d["order_by_sensitivity"]["V-B"] == {"award_date": "2027-03-15", "p80": p80_order, "late_vs_need": p80_order > NEED,
                                                "p80_at_planned_award": p80_award}
    packet = w.diff("Approve V-B Rev B")  # the #22 packet is intact: vendor price, adders, leveled total, PO effect
    assert packet["pricing"] == {"vendor_price_usd": 1294350, "owner_adders_usd": 24000, "leveled_total_usd": 1318350}
    assert packet["dates"]["planned_award_date"] == AWARD and [e["connector"] for e in packet["effects"]] == ["erp"]
    assert w.erp.acts == 0  # nothing dispatched before the approval


async def test_an_unstated_planned_award_date_is_asked_for_then_resolves_by_constraint_patch(tmp_path, risk_url, worlds):
    ctx = {k: v for k, v in CTX.items() if k != "award_date"}
    w = await build(worlds, tmp_path, risk_url, {}, [("V-B", LEAD_B)], context=ctx)
    assert await w.open_titles() == ["Planned award date is not stated"] and w.statuses()["project_context"] != "FAILED"
    await w.resolve("Planned award date", "edit", constraint_patch={"planned_award_date": AWARD})
    assert "Approve V-B Rev B" in await w.open_titles()
    assert w.out("recommend")["dates"]["planned_award_date"] == AWARD


# ---- R-06 --------------------------------------------------------------------------------------------------------------

async def test_a_one_dollar_cap_opens_an_infeasible_award_ticket_with_mitigations_and_fails_no_node(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {"budget_cap_usd": 1}, [("V-B", LEAD_B)])
    assert await w.open_titles() == ["Infeasible award: no eligible vendor"]
    inf = w.out("recommend")["infeasible"]
    assert inf["kind"] == "NO_ELIGIBLE_VENDOR" and inf["vendor_reasons"]["V-B"] == ["over_cap:1318350>1"]
    assert {"budget_cap_usd": 1318350} in [m["constraint_patch"] for m in inf["mitigations"]]
    assert w.diff("Infeasible award: no eligible vendor")["effects"] == []
    no_failed(w)
    await w.resolve("Infeasible award")
    no_failed(w)
    assert w.erp.acts == 0 and w.rows("SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]
    assert w.out("po_draft")["skipped"] == "NO_AWARD"


async def test_raising_the_cap_by_constraint_patch_replans_the_same_job_into_a_real_award(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {"budget_cap_usd": 1}, [("V-B", LEAD_B)])
    await w.resolve("Infeasible award", "edit", constraint_patch={"budget_cap_usd": 1450000})
    assert "Approve V-B Rev B" in await w.open_titles()


# ---- R-56 / R-67 -------------------------------------------------------------------------------------------------------

async def test_an_unknown_vendor_forecast_is_flagged_low_confidence_in_the_output_and_escalated(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {}, [("V-E", LEAD_B)])
    sched = w.out("schedule_risk:V-E")
    assert [(f["code"], f["confidence_band"]) for f in sched["forecast_flags"]] == [("PRIOR_BAND", "LOW")]
    assert "VENDOR_NOT_IN_MODEL" in sched["forecast_flags"][0]["message"] and sched["schedule"]["dates"]["P80"]
    assert any(t.startswith("Escalation:") for t in await w.open_titles())  # #23's path; not duplicated here
    await w.resolve("Escalation:")
    rec = w.out("recommend")
    assert "V-E:forecast_prior_band:LOW" in rec["flags"]
    # the wide prior band also puts P80 past the need date, so the award is infeasible, and the flag still rides along
    assert rec["recommended_vendor"] is None and rec["infeasible"]["kind"] == "NO_ELIGIBLE_VENDOR"
    assert rec["verdicts"][0]["flags"] == ["forecast_prior_band:LOW"]
    assert await w.open_titles() == ["Infeasible award: no eligible vendor"]


async def test_a_quote_whose_validity_expires_before_the_planned_award_is_flagged(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {}, [("V-B", LEAD_B)], validity={"V-B": "2027-01-05"})
    rec = w.out("recommend")
    assert "V-B:quote_expires_before_award:2027-01-05<2027-01-11" in rec["flags"]
    [v] = rec["verdicts"]
    assert v["eligible"] and v["flags"] == ["quote_expires_before_award:2027-01-05<2027-01-11"]  # flagged, a person decides
    assert "Flags: V-B:quote_expires_before_award" in next(
        t for t in (await w.eng.job_state(w.job))["open_hitl"] if t["title"] == "Approve V-B Rev B")["question"]


async def test_a_quote_valid_through_the_award_date_is_not_flagged(tmp_path, risk_url, worlds):
    w = await build(worlds, tmp_path, risk_url, {}, [("V-B", LEAD_B)], validity={"V-B": "2027-02-01"})
    assert w.out("recommend")["flags"] == []
