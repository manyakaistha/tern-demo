"""R1-M1a containment (issue #21): cancel never dispatches, rfq_round is refused at public admission, standalone
``amberd serve`` mail is ERP-directory guarded and fail-closed, scripted approvals are labelled ``script:``.

Real engine, real SQLite files, real ERP seed, and the real in-process amber-computer MCP server; no mocks.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.templates import load_templates
from amberd.cli import standalone_mail
from amberd.server import build_server, load_servers_cfg
from mcp import Client
from mcp_email.guard import GuardedMail, RecipientPolicy
from mcp_erp.seed import seed_database as seed_erp

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_effects, email_effect  # noqa: E402

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]
VB = "rfq@tarnhollow-power-systems.sandbox.invalid"  # a real ERP-directory vendor
NOT_IN_DIRECTORY = "rfq@apex-gear-partners.sandbox.invalid"


def rows(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


@pytest.fixture
async def world(tmp_path: Path):
    seed_erp(tmp_path / "erp.db")
    mail = GuardedMail(SandboxMail(tmp_path / "mail.db"), RecipientPolicy(tmp_path / "erp.db"))
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS, connectors={"email": mail},
                 clock=SimClock(), retry_base_seconds=0.01)
    await eng.start()
    yield eng, tmp_path
    await eng.close()
    mail.close()


async def job_with(eng: Engine, nodes: list[dict], rid: str) -> str:
    job_id, _ = await eng.create_job(goal_text="r1 containment", client_request_id=rid,
                                     goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_plan(job_id, {"nodes": nodes, "edges": []})
    return job_id


async def test_cancel_a_dry_run_job_never_dispatches_or_claims_compensation(world):
    eng, tmp = world
    draft = {"id": "rfq_send:V-B", "type": "email.send",
             "params": {"to_addrs": [VB], "subject": "RFQ", "body_text": "x", "action": "send_rfq", "mode": "DRAFT"}}
    job_id = await job_with(eng, [draft], "req-r1-cancel-0001")
    await approve_effects(eng, job_id, [email_effect([VB], "RFQ", "x", mode="DRAFT", action="send_rfq")],
                          for_node="rfq_send:V-B")
    await eng.run_until_quiescent()
    mail = tmp / "mail.db"
    assert rows(mail, "SELECT COUNT(*), COALESCE(SUM(delivered),0) FROM mail_messages") == [(1, 0)]
    delivered, total = rows(mail, "SELECT COALESCE(SUM(delivered),0), COUNT(*) FROM mail_messages")[0]

    res = await eng.cancel_job(job_id, reason="pm cancelled", requested_by="pm")

    assert res["status"] == "CANCELLED" and res["drafts_voided"] == [] and res["compensations_run"] == []
    assert len(res["drafts_left_in_place"]) == 1 and res["drafts_discarded_local"] == []
    assert rows(mail, "SELECT COALESCE(SUM(delivered),0), COUNT(*) FROM mail_messages") == [(delivered, total)]
    assert not any(r[0] == "COMPENSATED" for r in rows(tmp / "harness.db", "SELECT status FROM idempotency_ledger"))
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM event_log WHERE event_type='SIDE_EFFECT_COMPENSATED'") == [(0,)]
    (payload,) = rows(tmp / "harness.db", "SELECT payload FROM event_log WHERE event_type='JOB_CANCELLED'")
    assert list(json.loads(payload[0])["draft_disposition"].values()) == ["drafts_left_in_place"]


async def server_client(eng: Engine, *, allow_eval_fixtures: bool) -> Client:
    templates = load_templates(ROOT / "config/templates")
    server = build_server(eng, templates=templates, servers_cfg=load_servers_cfg(ROOT / "config/servers.yaml"),
                          allow_eval_fixtures=allow_eval_fixtures)
    return Client(server)


RFQ = {"goal_text": "Get RFQs out for the 480V main switchgear package SWG-480V-DC02",
       "goal_overrides": {"job_type": "rfq_round", "objective": "SWG-480V-DC02", "vendor_pool": ["V-A", "V-B", "V-C"]},
       "client_request_id": "amber-req-r1-rfq-0001"}


async def test_rfq_round_via_goal_overrides_is_refused_at_public_admission(world):
    eng, tmp = world
    async with await server_client(eng, allow_eval_fixtures=False) as c:
        r = await c.call_tool("create_procurement_job", RFQ)
        sc = r.structured_content
        assert r.is_error and sc["status"] == "ERROR" and sc["error"]["code"] == "INVALID_INPUT", sc
        assert "rfq_round" in sc["error"]["message"]
        caps = (await c.call_tool("list_capabilities", {})).structured_content["result"]
        assert "rfq_round" not in [j["job_type"] for j in caps["job_templates"]]
    assert rows(tmp / "harness.db", "SELECT COUNT(*) FROM jobs") == [(0,)]  # refused before any job exists
    assert rows(tmp / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]


async def test_rfq_round_stays_available_as_an_explicit_eval_fixture(world):
    eng, _ = world
    async with await server_client(eng, allow_eval_fixtures=True) as c:
        sc = (await c.call_tool("create_procurement_job", RFQ)).structured_content
        assert sc["status"] != "ERROR" and sc["result"]["goal_spec"]["job_type"] == "rfq_round", sc


async def test_standalone_serve_mail_is_directory_guarded_and_fails_closed(tmp_path):
    seed_erp(tmp_path / "erp.db")
    args = {"subject": "RFQ", "body_text": "x"}
    guarded = standalone_mail(str(tmp_path / "mail.db"), str(tmp_path / "erp.db"))
    try:
        with pytest.raises(ToolFailure, match="RECIPIENT_NOT_AN_ERP_VENDOR"):
            await guarded.act("send_rfq", {**args, "to_addrs": [NOT_IN_DIRECTORY]}, idempotency_key="k1", mode="COMMIT")
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        ok = await guarded.act("send_rfq", {**args, "to_addrs": [VB]}, idempotency_key="k2", mode="COMMIT")
        assert ok["external_ref"]
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
    finally:
        guarded.close()
    no_erp = standalone_mail(str(tmp_path / "mail2.db"), None)  # no --erp-db and no eval flag: deny everything
    try:
        with pytest.raises(ToolFailure, match="RECIPIENT_NOT_AN_ERP_VENDOR"):
            await no_erp.act("send_rfq", {**args, "to_addrs": [VB]}, idempotency_key="k3", mode="COMMIT")
        assert rows(tmp_path / "mail2.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    finally:
        no_erp.close()


async def test_script_approvals_are_labelled_script_and_people_stay_human(world):
    eng, tmp = world
    nodes = [{"id": f"hitl_{n}", "type": "hitl.approval", "params": {"title": f"hitl_{n}", "trigger_type": "IRREVERSIBLE_ACTION"}}
             for n in ("a", "b")]
    job_id = await job_with(eng, nodes, "req-r1-actor-0001")
    await eng.run_until_quiescent()
    tickets = {t["title"]: t for t in (await eng.job_state(job_id))["open_hitl"]}
    for title, who in (("hitl_a", "script:alpha-reviewer"), ("hitl_b", "pm@alpha")):
        t = tickets[title]
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                               option_id="approve", resolved_by=who)
    actors = [r[0] for r in rows(tmp / "harness.db", "SELECT actor FROM event_log WHERE event_type='HITL_RESOLVED' ORDER BY seq")]
    assert actors == ["script:alpha-reviewer", "human:pm@alpha"]


def test_seeded_alpha_approvals_use_a_script_identity():
    import sys
    sys.path.insert(0, str(ROOT / "evals"))
    import inspect

    import test_wave2_procurement_e2e as wave2

    assert '"resolved_by": "script:' in inspect.getsource(wave2.approve)
