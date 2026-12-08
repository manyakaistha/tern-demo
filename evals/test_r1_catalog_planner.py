"""#27 part B: the flagged catalog planner (AMBER_CATALOG_PLANNER=1, off by default), record/replay only.

Zero live LLM calls: every model answer comes from the committed replay files under
fixtures/llm_replay/catalog_planner (hand-authored in replay format; see evals/r1_catalog_planner_fixtures.py), and the
tests clear every provider key. What is proven here, against the real engine, real amberd tool surface, a REAL mcp-erp
subprocess and a real sandbox mailbox:

  * flag on + replay: one read-only unfamiliar job plans, validates, runs to the complete.check sink, 0 ledger rows;
  * an effectful job plans only with an approval node; its email goes out once, after approval, to the ERP's address;
  * the deterministic validator rejects (hand-written plans): effect without approval, invented recipients, bad args,
    non-catalog tools, missing sink, ...;
  * flag off, LLM unavailable, CANNOT, or a validator rejection => the capability-gap ticket and no nodes.
This does NOT show that any job can be planned: three recorded jobs and a fixed catalog.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.engine import Engine
from amber_harness.mcp_pool import McpEndpoint
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import outbound_handlers
from amber_harness.planner.catalog_planner import Catalog, catalog_planner_enabled
from amber_harness.planner.plan_validator import validate_composed_plan
from amber_harness.store import HarnessStore
from amber_harness.templates import load_templates
from amber_specialist_common.llm import MODEL
from mcp import Client

import amberd.server as srv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from r1_catalog_planner_fixtures import (  # noqa: E402
    DIR, GOAL_BAD, GOAL_EMAIL, GOAL_GAP, GOAL_READ, SCENARIOS, key_for)
from test_connectors_harness import ROOT, ServerProc  # noqa: E402

pytestmark = pytest.mark.anyio
DEAD_ERP = {"mcp-erp": McpEndpoint("mcp-erp", "http://127.0.0.1:9/mcp")}  # never called: only the catalog view matters


@pytest.fixture
def replay_env(monkeypatch):
    """Planner router = the Anthropic provider reading ONLY the committed replay dir; no key can make it go live."""
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AMBER_LLM_RECORD", "AMBER_CATALOG_PLANNER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_LLM_PROVIDERS", "anthropic")
    monkeypatch.setenv("AMBER_ANTHROPIC_MODEL", MODEL)
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(DIR))
    return monkeypatch


def flag_on(mp) -> None:
    mp.setenv("AMBER_CATALOG_PLANNER", "1")


# ------------------------------------------------------------------------------------------ fixtures are current
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_replay_fixture_is_present_and_matches_the_frozen_prompt(name):
    goal, response = SCENARIOS[name]
    path = DIR / f"{key_for(goal)}.json"
    assert path.is_file(), f"{name}: no replay file for the current prompt/catalog; run `python evals/r1_catalog_planner_fixtures.py --write`"
    assert json.loads(path.read_text())["response"] == response


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("AMBER_CATALOG_PLANNER", raising=False)
    assert not catalog_planner_enabled()
    monkeypatch.setenv("AMBER_CATALOG_PLANNER", "0")
    assert not catalog_planner_enabled()


# ------------------------------------------------------------------------------------------ validator (hand-written plans)
CAT = Catalog()
GOAL = "Email vendor V-A to ask when the switchgear submittal review will be complete."
DIRECTORY = {"id": "directory", "type": "mcp.call",
             "params": {"server": "mcp-erp", "tool": "list_vendors", "args": {"prequalified_only": True}}}
APPROVE = {"id": "approve", "type": "hitl.approval", "params": {"title": "Approve", "question": "Send?"}}
SEND = {"id": "send", "type": "effect.email",
        "params": {"directory": "directory", "vendor_ids": ["V-A"], "subject": "Status", "body_text": "When?"}}
DONE = {"id": "done", "type": "complete.check", "params": {}}


def plan(nodes, edges):
    return {"nodes": nodes, "edges": edges}


GOOD = plan([DIRECTORY, APPROVE, SEND, DONE], [["directory", "approve"], ["approve", "send"], ["send", "done"]])


def check(p, goal=GOAL, spec=None):
    return validate_composed_plan(p, goal_text=goal, goal_spec=spec or {"job_type": "generic"}, catalog=CAT)


def with_(node, **params):
    return {**node, "params": {**node["params"], **params}}


def test_validator_accepts_a_well_formed_effect_plan_and_a_read_only_plan():
    assert check(GOOD) == []
    assert check(plan([DIRECTORY, DONE], [["directory", "done"]])) == []


def test_validator_rejects_an_effect_with_no_approval_node():
    errs = check(plan([DIRECTORY, SEND, DONE], [["directory", "send"], ["send", "done"]]))
    assert any(e.startswith("V4 send: not dominated by a hitl.approval") for e in errs), errs


def test_validator_rejects_an_effect_with_an_approval_on_only_one_path():
    p = plan([DIRECTORY, APPROVE, SEND, DONE], [["directory", "approve"], ["approve", "send"], ["directory", "send"], ["send", "done"]])
    assert any("not dominated" in e for e in check(p)), check(p)


@pytest.mark.parametrize("extra", [{"to_addrs": ["ceo@elsewhere.example"]}, {"to": "a@b.example"}, {"bcc": ["x@y.example"]}])
def test_validator_rejects_a_literal_recipient_parameter(extra):
    errs = check(plan([DIRECTORY, APPROVE, with_(SEND, **extra), DONE], GOOD["edges"]))
    assert any("not allowed on effect.email" in e and "never literals" in e for e in errs), errs


def test_validator_rejects_an_invented_vendor_id_and_an_invented_role():
    errs = check(plan([DIRECTORY, APPROVE, with_(SEND, vendor_ids=["V-Z"]), DONE], GOOD["edges"]))
    assert any("'V-Z' is not in the goal text" in e for e in errs), errs
    parties = {"id": "parties", "type": "mcp.call", "params": {"server": "mcp-erp", "tool": "list_project_parties", "args": {}}}
    by_role = with_(SEND, directory="parties")
    del by_role["params"]["vendor_ids"]
    by_role["params"]["party_roles"] = ["CEO"]
    errs = check(plan([parties, APPROVE, by_role, DONE], [["parties", "approve"], ["approve", "send"], ["send", "done"]]))
    assert any("'CEO' is not in the goal text" in e for e in errs), errs


def test_validator_rejects_an_entity_literal_not_quoted_from_the_goal():
    errs = check(plan([DIRECTORY, APPROVE, with_(SEND, body_text="Please reply to boss@elsewhere.example by 2027-05-01 for $9,000"), DONE],
                      GOOD["edges"]))
    assert {"'boss@elsewhere.example'", "'2027-05-01'", "'$9,000'"} <= {e.split(" ")[2] for e in errs if "never invented" in e}, errs


def test_validator_requires_the_directory_upstream_of_the_approval():
    p = plan([DIRECTORY, APPROVE, SEND, DONE], [["approve", "send"], ["directory", "send"], ["send", "done"], ["directory", "done"]])
    errs = check(p)
    assert any("must be upstream of approval approve" in e for e in errs), errs


def test_validator_rejects_approval_that_gates_nothing_and_missing_or_double_sink():
    assert any("gates no effect" in e for e in check(plan([DIRECTORY, APPROVE, DONE], [["directory", "approve"], ["approve", "done"]])))
    assert any("exactly one complete.check" in e for e in check(plan([DIRECTORY], [])))
    assert any("exactly one complete.check" in e for e in check(plan([DIRECTORY, DONE, {**DONE, "id": "done2"}], [["directory", "done"], ["directory", "done2"]])))
    assert any("depend on every node" in e for e in check(plan([DIRECTORY, {**DIRECTORY, "id": "other"}, DONE], [["directory", "done"]])))
    assert any("at least one allowlisted read" in e for e in check(plan([DONE], [])))


@pytest.mark.parametrize("server, tool", [("mcp-erp", "update_submittal"), ("mcp-erp", "create_po_draft"), ("mcp-email", "send_email"),
                                          ("mcp-vault", "vault_put"), ("mcp-erp", "nonsense"), ("mcp-doc-parser", "parse_document")])
def test_validator_rejects_tools_outside_the_read_catalog(server, tool):
    errs = check(plan([{"id": "x", "type": "mcp.call", "params": {"server": server, "tool": tool, "args": {}}}, DONE], [["x", "done"]]))
    assert any("not an allowlisted read tool in the catalog" in e for e in errs), errs


def test_validator_checks_arguments_against_the_tool_schema_with_bindings_masked():
    def call(args, nid="c"):
        return plan([{"id": nid, "type": "mcp.call", "params": {"server": "mcp-erp", "tool": "get_budget", "args": args}}, DONE], [[nid, "done"]])
    assert any("args invalid" in e and "budget_code" in e for e in check(call({})))  # required arg missing
    assert any("args invalid" in e for e in check(call({"budget_code": 7})))  # wrong type
    assert any("args invalid" in e for e in check(call({"budget_code": "B-1", "extra": 1})))  # additionalProperties
    assert check(call({"budget_code": "B-1"}), goal="Show budget B-1") == []
    assert any("not a grounded goal field" in e for e in check(call({"budget_code": {"$constraint": "package_id"}})))
    ok = check(call({"budget_code": {"$constraint": "package_id"}}), spec={"job_type": "generic", "package_id": "PKG-1"})
    assert ok == [], ok
    assert any("upstream mcp.call" in e for e in check(call({"budget_code": {"$out": "done"}})))  # binding to a non-ancestor
    assert any("whole top-level argument" in e for e in check(call({"budget_code": ["x", {"$ref": "c"}]})))


def test_validator_rejects_bad_structure():
    assert any("composable vocabulary" in e for e in check(plan([{"id": "e", "type": "email.send", "params": {}}, DONE], [["e", "done"]])))
    assert any("cycle" in e for e in check(plan([DIRECTORY, DONE], [["directory", "done"], ["done", "directory"]])))
    assert any("unknown node" in e for e in check(plan([DIRECTORY, DONE], [["ghost", "done"]])))
    assert any("exceeds" in e for e in check(plan([{**DIRECTORY, "id": f"n{i}"} for i in range(31)] + [DONE], [])))


# ------------------------------------------------------------------------------------------ intake behaviour
def db_rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


class Rig:
    def __init__(self, tmp: Path, endpoints, connectors=None):
        self.tmp, self.db = tmp, tmp / "harness.db"
        self.store = HarnessStore(self.db, take_lock=False)
        self.engine = Engine(self.store, handlers={**BUILTIN_HANDLERS, **outbound_handlers(endpoints or {})},
                             connectors=connectors or {}, retry_base_seconds=0.01)
        self.server = srv.build_server(self.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[],
                                       endpoints=endpoints)
        self.n = 0

    async def create(self, c: Client, goal: str) -> dict:
        self.n += 1
        r = await c.call_tool("create_procurement_job", {"goal_text": goal, "client_request_id": f"r1-catplan-{self.n:04d}"})
        assert not r.is_error, r.content
        return r.structured_content["result"]

    async def state(self, c: Client, job_id: str) -> dict:
        return (await c.call_tool("get_job_state", {"job_id": job_id})).structured_content["result"]

    def counts(self, job_id: str) -> dict:
        return {"nodes": db_rows(self.db, "SELECT COUNT(*) FROM dag_nodes WHERE job_id=?", job_id)[0][0],
                "ledger": db_rows(self.db, "SELECT COUNT(*) FROM idempotency_ledger")[0][0],
                "receipts": db_rows(self.db, "SELECT COUNT(*) FROM dispatch_receipts")[0][0]}

    def node_output(self, job_id: str, node: str) -> dict:
        [(ref,)] = db_rows(self.db, "SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?", job_id, node)
        return json.loads(self.engine.store.blobs.get(ref))


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path, DEAD_ERP)
    yield r
    r.store.close()


async def gap_ticket(rig, c, goal) -> tuple[dict, dict]:
    res = await rig.create(c, goal)
    st = await rig.state(c, res["job_id"])
    assert rig.counts(res["job_id"]) == {"nodes": 0, "ledger": 0, "receipts": 0}
    [t] = st["open_hitl"]
    assert t["title"].startswith("Capability gap")
    detail = json.loads(db_rows(rig.db, "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", t["hitl_id"])[0][0])
    return t, detail


async def test_flag_off_is_unchanged_a_capability_gap_ticket_even_when_a_recording_exists(rig, replay_env):
    replay_env.setenv("AMBER_ADAPTIVE_PLANNER", "0")  # the adaptive default would otherwise take the untemplated goal
    rig.server = srv.build_server(rig.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[], endpoints=DEAD_ERP)
    async with Client(rig.server) as c:
        t, detail = await gap_ticket(rig, c, GOAL_READ)  # GOAL_READ has a replay file; the flag is off, so it is not read
    assert "catalog planner" not in t["question"].lower()
    assert "catalog_planner" not in json.dumps(detail)


async def test_llm_unavailable_opens_the_gap_ticket_and_no_plan(rig, replay_env, tmp_path):
    flag_on(replay_env)
    replay_env.delenv("AMBER_LLM_PROVIDERS")  # no provider configured at all
    srv_ = srv.build_server(rig.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[], endpoints=DEAD_ERP)
    rig.server = srv_
    async with Client(rig.server) as c:
        t, detail = await gap_ticket(rig, c, GOAL_READ)
    assert "planner_unavailable" in t["question"] and "no LLM provider" in t["question"]


async def test_replay_miss_with_no_key_opens_the_gap_ticket_and_no_plan(rig, replay_env, tmp_path):
    flag_on(replay_env)
    replay_env.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path / "empty_replay"))  # provider configured, nothing recorded, no key
    rig.server = srv.build_server(rig.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[], endpoints=DEAD_ERP)
    async with Client(rig.server) as c:
        t, detail = await gap_ticket(rig, c, GOAL_READ)
    assert "planner_unavailable" in t["question"] and "no recorded response" in t["question"]


async def test_planner_cannot_opens_the_gap_ticket_naming_the_missing_operation(rig, replay_env):
    flag_on(replay_env)
    rig.server = srv.build_server(rig.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[], endpoints=DEAD_ERP)
    async with Client(rig.server) as c:
        t, detail = await gap_ticket(rig, c, GOAL_GAP)
    assert "cannot" in t["question"] and "no purchase-order read" in t["question"]


async def test_a_plan_the_validator_rejects_is_never_run_and_opens_the_gap_ticket(rig, replay_env):
    """The recorded answer has a literal recipient and no approval node: both rules fire, nothing is submitted."""
    flag_on(replay_env)
    rig.server = srv.build_server(rig.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[], endpoints=DEAD_ERP)
    async with Client(rig.server) as c:
        res = await rig.create(c, GOAL_BAD)
        st = await rig.state(c, res["job_id"])
    assert rig.counts(res["job_id"]) == {"nodes": 0, "ledger": 0, "receipts": 0}
    [t] = st["open_hitl"]
    assert t["title"].startswith("Capability gap") and "rejected" in t["question"]
    assert db_rows(rig.db, "SELECT COUNT(*) FROM event_log WHERE event_type='PLAN_COMPILED'") == [(0,)]
    assert "V4 send: not dominated by a hitl.approval" in t["question"] or "V3 send" in t["question"]


# ------------------------------------------------------------------------------------------ end to end (real ERP, real engine)
class World:
    def __init__(self, tmp: Path, cleanup: ExitStack):
        erp = ServerProc("mcp_erp", tmp, ["--blob-dir", str(tmp / "blobs"), "--db", str(tmp / "erp.db")])
        cleanup.callback(erp.stop)
        erp.start()
        self.erp_url = erp.url
        self.mail = SandboxMail(tmp / "mail.db")
        cleanup.callback(self.mail.close)
        self.endpoints = {"mcp-erp": McpEndpoint("mcp-erp", erp.url)}
        self.rig = Rig(tmp, self.endpoints, connectors={"email": self.mail})
        self.tmp = tmp

    async def vendors(self) -> list[dict]:
        async with Client(self.erp_url) as erp:
            r = await erp.call_tool("list_vendors", {"prequalified_only": True})
        return r.structured_content["result"]["vendors"]


@pytest.mark.e2e
async def test_read_only_unfamiliar_job_plans_validates_runs_and_reaches_the_sink_with_zero_effects(tmp_path, replay_env):
    flag_on(replay_env)
    with ExitStack() as cleanup:
        w = World(tmp_path, cleanup)
        await w.rig.engine.start()
        async with Client(w.rig.server) as c:
            res = await w.rig.create(c, GOAL_READ)
            assert res["goal_spec"]["job_type"] == "generic" and not res["goal_spec"].get("unresolved_fields")
            job = res["job_id"]
            assert w.rig.counts(job)["nodes"] == 2  # directory + sink: the validated recorded plan, nothing else
            await w.rig.engine.run_until_quiescent()
            st = await w.rig.state(c, job)
        await w.rig.engine.close()
        assert st["status"] == "SUCCEEDED" and st["open_hitl"] == []
        assert w.rig.counts(job) == {"nodes": 2, "ledger": 0, "receipts": 0}  # 0 ledger effect rows
        assert db_rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        assert db_rows(w.rig.db, "SELECT COUNT(*) FROM hitl_requests WHERE job_id=?", job) == [(0,)]
        # the sink's digest equals what the ERP itself returns (oracle: a direct, independent call)
        sink = w.rig.node_output(job, "done")
        direct = await w.vendors()
        assert sink["verified"] is True and sink["checked"] == ["directory"] and sink["effects_committed"] == 0
        [row] = sink["summary"]
        assert row["tool"] == "mcp-erp.list_vendors" and row["status"] == "OK" and row["counts"] == {"vendors": len(direct)} and len(direct) >= 2
        # a replay makes no model call: the span is recorded as replay-only at $0 / 0 live tokens and bills nothing to the job
        assert db_rows(
            w.rig.db,
            "SELECT cost_usd, input_tokens, output_tokens, json_extract(attrs,'$.provider'), "
            "json_extract(attrs,'$.basis'), json_extract(attrs,'$.replay') "
            "FROM telemetry_spans WHERE name='planner.catalog'",
        ) == [(0.0, 0, 0, "replay", "replay", 1)]
        assert db_rows(w.rig.db, "SELECT spent_usd, llm_calls FROM jobs WHERE job_id=?", job) == [(0.0, 0)]


@pytest.mark.e2e
async def test_generated_email_plan_sends_nothing_until_approved_then_exactly_one_email_to_the_erp_address(tmp_path, replay_env):
    flag_on(replay_env)
    with ExitStack() as cleanup:
        w = World(tmp_path, cleanup)
        va = next(v for v in await w.vendors() if v["vendor_id"] == "V-A")
        await w.rig.engine.start()
        async with Client(w.rig.server) as c:
            job = (await w.rig.create(c, GOAL_EMAIL))["job_id"]
            assert w.rig.counts(job)["nodes"] == 4
            await w.rig.engine.run_until_quiescent()
            st = await w.rig.state(c, job)
            [t] = st["open_hitl"]  # the approval node's ticket
            assert t["title"] == "Approve email to vendor V-A" and st["status"] != "SUCCEEDED"
            assert db_rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
            assert w.rig.counts(job)["ledger"] == 0
            [(diff,)] = db_rows(w.rig.db, "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", t["hitl_id"])
            [eff] = json.loads(diff)["effects"]  # the packet the approver sees is the exact dispatch: ERP address, not a literal
            assert eff["node_id"] == "send" and eff["to_addrs"] == [va["rfq_email"]] and eff["connector"] == "email"
            r = await c.call_tool("resolve_hitl_approval", {"hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"],
                                                            "decision": "approve", "resolved_by": "script:test"})
            assert not r.is_error, r.content
            await w.rig.engine.run_until_quiescent()
            st = await w.rig.state(c, job)
        await w.rig.engine.close()
        assert st["status"] == "SUCCEEDED"
        mail = db_rows(tmp_path / "mail.db", "SELECT direction, to_addrs, subject FROM mail_messages")
        assert [(d, json.loads(to), s) for d, to, s in mail] == [("OUTBOUND", [va["rfq_email"]], "Switchgear submittal review status")]
        assert db_rows(w.rig.db, "SELECT node_id, status FROM idempotency_ledger") == [("send", "COMMITTED")]
        assert w.rig.counts(job)["receipts"] == 1
        sink = w.rig.node_output(job, "done")
        assert sink["effects_committed"] == 1 and sink["verified"] is True
