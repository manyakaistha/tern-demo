"""R1-M2 honest intake (issue #24 items 1-4): R-02 per-field MISSING_DATA tickets that resume the SAME job, R-03
project-wide chase, R-58/R-04 classifier, R-01 capability-gap ticket. Real engine + real amberd tool surface,
in-process, real SQLite; no mocks. Nothing here starts the engine, so any ledger row would be a real violation."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import outbound_handlers
from amber_harness.planner.goals import classify_job_type
from amber_harness.store import HarnessStore
from amber_harness.templates import load_templates
from mcp import Client

import amberd.server as srv

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.anyio

# Verbatim from the challenge brief (1.1, 1.2) and the council's delivery-confirmation probe (w2-generality-sol #11).
S11 = "Chase every submittal more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk"
S12 = "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X"
S_DELIVERY = ("For Project Alpha, collect delivery confirmations for every open purchase order due in the next 30 days, "
              "flag any without a confirmed ship date, and draft a status summary for the PM.")

ALL_JOBS: list[tuple[Path, str]] = []  # (db path, job_id) of every job any test created: feeds the invariant test


class Rig:
    def __init__(self, tmp_path: Path, name: str):
        self.db = tmp_path / f"{name}.db"
        self.store = HarnessStore(self.db, take_lock=False)
        self.engine = Engine(self.store, handlers={**BUILTIN_HANDLERS, **outbound_handlers({})}, connectors={})
        self.server = srv.build_server(self.engine, templates=load_templates(ROOT / "config" / "templates"),
                                       servers_cfg=[])
        self.n = 0

    async def create(self, c: Client, goal: str, **extra) -> dict:
        self.n += 1
        r = await c.call_tool("create_procurement_job", {"goal_text": goal, "client_request_id": f"r1-intake-{self.n:04d}",
                                                         **extra})
        assert not r.is_error, r.content
        res = r.structured_content["result"]
        ALL_JOBS.append((self.db, res["job_id"]))
        return res

    async def state(self, c: Client, job_id: str) -> dict:
        return (await c.call_tool("get_job_state", {"job_id": job_id})).structured_content["result"]

    async def resolve(self, c: Client, ticket: dict, patch: dict | None, decision: str = "edit"):
        args = {"hitl_id": ticket["hitl_id"], "decision_nonce": ticket["decision_nonce"], "decision": decision,
                "resolved_by": "pm@alpha"}
        if patch is not None:
            args["constraint_patch"] = patch
        return await c.call_tool("resolve_hitl_approval", args)

    def counts(self, job_id: str) -> dict:
        db = sqlite3.connect(self.db)
        try:
            return {"nodes": db.execute("SELECT COUNT(*) FROM dag_nodes WHERE job_id=?", (job_id,)).fetchone()[0],
                    "ledger": db.execute("SELECT COUNT(*) FROM idempotency_ledger").fetchone()[0],
                    "receipts": db.execute("SELECT COUNT(*) FROM dispatch_receipts").fetchone()[0]}
        finally:
            db.close()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path, "intake")
    yield r
    r.store.close()


# ------------------------------------------------------------------------------------------ classifier
@pytest.mark.parametrize("text, want", [
    (S11, "chase_late_submittals"),
    (S12, "procure_package"),
    (S_DELIVERY, "chase_delivery_confirmations"),
    # non-verbatim positives (R-58 / R-04: no overfit to the two official sentences)
    ("Order the 15 kV transformer package for Building C by 2027-06-01 within budget $900,000", "procure_package"),
    ("Please get the chiller package ordered before 2027-02-01, budget capped at $2,000,000", "procure_package"),
    ("Procure the lighting package SWG-LT-01", "procure_package"),
    ("Buy the generator package within budget $1.2M", "procure_package"),
    ("Place an order for the fire-alarm package by 2027-05-05 within budget $80,000", "procure_package"),
    ("Chase the overdue submittals on the mechanical scope", "chase_late_submittals"),
    ("Which submittals are late? Follow up with the vendors", "chase_late_submittals"),
    ("Confirm delivery dates for the open POs and flag anything without a confirmed ship date",
     "chase_delivery_confirmations"),
    # negatives: mention packages / orders but are not procurements
    ("Show me the status of the switchgear package", "generic"),
    ("Get the package schedule for Project Alpha", "generic"),
    ("What is the order status of the switchgear package?", "generic"),
    ("List all open purchase orders for Project Alpha", "generic"),
    ("Summarise the purchase order history for the chiller vendor", "generic"),
    ("Write a poem about submittals", "generic"),
])
def test_classifier_variants(text, want):
    assert classify_job_type(text) == want, text


# ------------------------------------------------------------------------------------------ 1.1 / R-03
async def test_verbatim_1_1_is_a_project_wide_plan(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S11)
        assert r["goal_spec"]["job_type"] == "chase_late_submittals"
        assert "package_id" not in r["goal_spec"] and "unresolved_fields" not in r["goal_spec"]
        st = await rig.state(c, r["job_id"])
        assert sum(st["node_counts"].values()) > 0 and st["open_hitl"] == []
        db = sqlite3.connect(rig.db)
        ids = {n for (n,) in db.execute("SELECT node_id FROM dag_nodes WHERE job_id=?", (r["job_id"],))}
        edges = list(db.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (r["job_id"],)))
        db.close()
        assert "need_date" not in ids and {"directory", "parties", "late", "hitl_followups", "chase", "report"} <= ids
        assert all(a in ids and b in ids for a, b in edges)  # no dangling edge to the package-scoped node
        assert rig.counts(r["job_id"])["ledger"] == 0


async def test_chase_with_package_keeps_the_schedule_gate(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S11, goal_overrides={"job_type": "chase_late_submittals", "objective": S11, "package_id": "SWG-480V-DC02", "spec_section": "26 23 00"})
        db = sqlite3.connect(rig.db)
        ids = {n for (n,) in db.execute("SELECT node_id FROM dag_nodes WHERE job_id=?", (r["job_id"],))}
        db.close()
        assert "need_date" in ids


# ------------------------------------------------------------------------------------------ 1.2 / R-02
async def test_verbatim_1_2_per_field_tickets_resume_the_same_job(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        job_id = r["job_id"]
        assert r["goal_spec"]["job_type"] == "procure_package"
        st = await rig.state(c, job_id)
        fields = ["budget_cap_usd", "package_id", "spec_section", "vendor_pool"]
        assert r["goal_spec"]["unresolved_fields"] == fields
        assert len(st["open_hitl"]) == 4 and {t["trigger_type"] for t in st["open_hitl"]} == {"MISSING_DATA"}
        assert sorted(t["title"].split()[1] for t in st["open_hitl"]) == fields  # exactly one ticket per field
        assert st["status"] == "PLANNING" and sum(st["node_counts"].values()) == 0
        assert rig.counts(job_id) == {"nodes": 0, "ledger": 0, "receipts": 0}

        # an approval with no value is refused: it would otherwise strand the job
        by_field = {t["title"].split()[1]: t for t in st["open_hitl"]}
        bad = await rig.resolve(c, by_field["package_id"], None, decision="approve")
        assert bad.is_error and bad.structured_content["error"]["code"] == "INVALID_INPUT"

        patches = {"package_id": "SWG-480V-DC02", "spec_section": "26 23 00", "budget_cap_usd": 1450000,
                   "vendor_pool": ["V-A", "V-B", "V-C"]}
        for i, f in enumerate(fields):
            res = await rig.resolve(c, by_field[f], {f: patches[f]})
            assert not res.is_error, res.content
            st = await rig.state(c, job_id)
            if i < 3:  # still waiting on the other fields: no plan, no effects, tickets remain
                assert sum(st["node_counts"].values()) == 0 and len(st["open_hitl"]) == 3 - i
                assert rig.counts(job_id)["nodes"] == 0
        assert sum(st["node_counts"].values()) > 0 and st["status"] != "PLANNING"  # compiled on the SAME job
        counts = rig.counts(job_id)
        assert counts["nodes"] > 0 and counts["ledger"] == 0
        db = sqlite3.connect(rig.db)
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1  # no second job was created
        goal = json.loads(db.execute("SELECT goal_spec FROM jobs").fetchone()[0])
        db.close()
        assert goal["package_id"] == "SWG-480V-DC02" and "unresolved_fields" not in goal


async def test_verbatim_1_2_extracts_order_by_date_but_budget_x_stays_a_ticket(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        assert r["goal_spec"]["order_by_date"] == "2027-03-15"
        assert "order_by_date" not in r["goal_spec"]["unresolved_fields"]
        st = await rig.state(c, r["job_id"])
        titles = sorted(t["title"].split()[1] for t in st["open_hitl"])
        assert "budget_cap_usd" in titles and "order_by_date" not in titles and len(titles) == 4


async def test_numeric_budget_variant_has_no_budget_ticket(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 "
                                "within budget $1,250,000")
        assert r["goal_spec"]["budget_cap_usd"] == 1250000 and r["goal_spec"]["order_by_date"] == "2027-03-15"
        st = await rig.state(c, r["job_id"])
        assert sorted(t["title"].split()[1] for t in st["open_hitl"]) == ["package_id", "spec_section", "vendor_pool"]
        assert "package_id" not in r["goal_spec"] and "vendor_pool" not in r["goal_spec"]  # never invented


@pytest.mark.parametrize("text, want", [
    ("Order the package by 2027-03-15 within budget $1,250,000", {"order_by_date": "2027-03-15", "budget_cap_usd": 1250000}),
    ("Get the package ordered by March 15, 2027, budget of $1.25M", {"order_by_date": "2027-03-15", "budget_cap_usd": 1250000}),
    ("Procure the package, budget of 1,250,000 USD", {"budget_cap_usd": 1250000}),
    ("Buy the package under $900k by Dec 1st, 2027", {"order_by_date": "2027-12-01", "budget_cap_usd": 900000}),
    ("Order the package within budget X", {}),
    ("Order the package by 2027-02-30 within budget $250.50", {}),
    ("Order the package within budget of 3 weeks", {}),
])
def test_constraint_extraction(text, want):
    from amber_harness.planner.goals import extract_constraints
    assert extract_constraints(text) == want, text


async def test_one_patch_can_answer_every_field(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        st = await rig.state(c, r["job_id"])
        first = st["open_hitl"][0]
        res = await rig.resolve(c, first, {"package_id": "SWG-480V-DC02", "spec_section": "26 23 00",
                                           "budget_cap_usd": 1450000, "vendor_pool": ["V-A", "V-B"]})
        assert not res.is_error, res.content
        st = await rig.state(c, r["job_id"])
        assert st["open_hitl"] == [] and rig.counts(r["job_id"])["nodes"] > 0


async def test_unusable_answer_reopens_a_ticket_instead_of_stalling(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        st = await rig.state(c, r["job_id"])
        t = {x["title"].split()[1]: x for x in st["open_hitl"]}
        await rig.resolve(c, t["package_id"], {"package_id": "SWG-480V-DC02"})
        await rig.resolve(c, t["spec_section"], {"spec_section": "26 23 00"})
        await rig.resolve(c, t["budget_cap_usd"], {"budget_cap_usd": 1450000})
        # the last answer supplies an empty pool: the field is still missing, so it is asked again
        await rig.resolve(c, t["vendor_pool"], {"vendor_pool": []})
        st = await rig.state(c, r["job_id"])
        assert rig.counts(r["job_id"])["nodes"] == 0 and [x["title"].split()[1] for x in st["open_hitl"]] == ["vendor_pool"]


async def test_wrong_typed_answer_is_refused_and_ticket_stays_open(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        st = await rig.state(c, r["job_id"])
        t = next(x for x in st["open_hitl"] if x["title"].split()[1] == "budget_cap_usd")
        res = await rig.resolve(c, t, {"budget_cap_usd": "plenty"})
        assert res.is_error and res.structured_content["error"]["code"] == "INVALID_INPUT"
        st = await rig.state(c, r["job_id"])
        assert len(st["open_hitl"]) == 4  # the failed resolve rolled back: nothing half-applied


async def test_rejecting_an_intake_ticket_cancels_the_job(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S12)
        st = await rig.state(c, r["job_id"])
        res = await rig.resolve(c, st["open_hitl"][0], None, decision="reject")
        assert not res.is_error
        st = await rig.state(c, r["job_id"])
        assert st["status"] == "CANCELLED" and st["open_hitl"] == []


async def test_create_is_idempotent_and_does_not_duplicate_tickets(rig):
    async with Client(rig.server) as c:
        args = {"goal_text": S12, "client_request_id": "r1-intake-idem-1"}
        a = (await c.call_tool("create_procurement_job", args)).structured_content["result"]
        b = (await c.call_tool("create_procurement_job", args)).structured_content["result"]
        ALL_JOBS.append((rig.db, a["job_id"]))
        assert a["job_id"] == b["job_id"] and b["created"] is False
        assert len((await rig.state(c, a["job_id"]))["open_hitl"]) == 4


# ------------------------------------------------------------------------------------------ R-04 / R-01
@pytest.mark.parametrize("goal", [
    S_DELIVERY,
    "Chase the vendors for ship-date confirmation on open POs",  # classified as delivery chase, still no template
    "Reconcile the Q3 cost report against the ERP and email the CFO",
    "Draft a lessons-learned memo for the Alpha project",
])
async def test_unsupported_goal_gets_exactly_one_capability_gap_ticket(rig, goal):
    async with Client(rig.server) as c:
        r = await rig.create(c, goal)
        assert r["goal_spec"]["job_type"] != "procure_package"
        st = await rig.state(c, r["job_id"])
        assert len(st["open_hitl"]) == 1
        tk = st["open_hitl"][0]
        assert tk["trigger_type"] == "MISSING_DATA" and tk["title"].startswith("Capability gap")
        assert "missing catalog operations" in tk["question"] and "Nothing was sent" in tk["question"]
        assert rig.counts(r["job_id"]) == {"nodes": 0, "ledger": 0, "receipts": 0}


async def test_delivery_gap_names_the_missing_operations(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, S_DELIVERY)
        tk = (await rig.state(c, r["job_id"]))["open_hitl"][0]
        assert "mcp-erp.list_purchase_orders" in tk["question"] and "mcp-erp.get_delivery_confirmation" in tk["question"]
        assert "procure_package" in tk["question"]  # the supported types are listed, but none was guessed


async def test_gap_ticket_can_reroute_to_a_supported_type(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, "Reconcile the Q3 cost report against the ERP")
        tk = (await rig.state(c, r["job_id"]))["open_hitl"][0]
        res = await rig.resolve(c, tk, {"job_type": "chase_late_submittals"})
        assert not res.is_error, res.content
        st = await rig.state(c, r["job_id"])
        assert st["open_hitl"] == [] and rig.counts(r["job_id"])["nodes"] > 0


async def test_gap_ticket_reject_cancels(rig):
    async with Client(rig.server) as c:
        r = await rig.create(c, "Reconcile the Q3 cost report against the ERP")
        tk = (await rig.state(c, r["job_id"]))["open_hitl"][0]
        assert (await rig.resolve(c, tk, None, decision="approve")).is_error  # acknowledging is not an answer
        assert not (await rig.resolve(c, tk, None, decision="reject")).is_error
        assert (await rig.state(c, r["job_id"]))["status"] == "CANCELLED"


async def test_eval_only_type_still_refused_at_public_admission(rig):
    async with Client(rig.server) as c:
        r = await c.call_tool("create_procurement_job", {"goal_text": "x" * 12, "client_request_id": "r1-intake-eval-1",
                                                         "goal_overrides": {"job_type": "rfq_round"}})
        assert r.is_error and r.structured_content["error"]["code"] == "INVALID_INPUT"


# ------------------------------------------------------------------------------------------ invariant
async def test_zz_no_job_is_stranded_in_planning(rig):
    """Run last: across every goal the tests above created (plus these), no job sits in PLANNING with 0 nodes and 0
    open tickets, and no unsupported goal left a ledger row."""
    async with Client(rig.server) as c:
        for i, g in enumerate([S11, S12, S_DELIVERY, "Do something unfamiliar with the schedule",
                               "Order the busway package by 2027-08-01 within budget $300,000",
                               "Procure package SWG-480V-DC02, spec 26 23 00, budget $1,450,000, vendors V-A, V-B, V-C, V-D."]):
            await rig.create(c, g)
    seen = set()
    for dbp, job_id in ALL_JOBS:
        if (dbp, job_id) in seen or not dbp.exists():
            continue
        seen.add((dbp, job_id))
        db = sqlite3.connect(dbp)
        try:
            status, nodes, open_t = db.execute(
                "SELECT j.status, (SELECT COUNT(*) FROM dag_nodes n WHERE n.job_id=j.job_id),"
                " (SELECT COUNT(*) FROM hitl_requests h WHERE h.job_id=j.job_id AND h.status='OPEN')"
                " FROM jobs j WHERE j.job_id=?", (job_id,)).fetchone()
            assert not (status == "PLANNING" and nodes == 0 and open_t == 0), (dbp, job_id)
            assert db.execute("SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", (job_id,)).fetchone()[0] == 0
        finally:
            db.close()
    assert len(seen) >= 12
