"""#54: the opt-in adaptive planner, plan revision (``steer_job``) and model-budget enforcement, wired into amberd.

Real code under test: ``amberd.server.build_server`` driven through an in-process MCP ``Client`` (the real tool surface and
contract envelopes), a real ``Engine`` / SQLite store, real ``SandboxMail``, the real E1 ``Authorizer`` + ``IdentityStore`` (a
file DB, wired by ``amberd.cli.install_identity`` exactly as ``amberd serve`` does) and the real ``Budgets``. The only fakes
are (1) the read tools' DATA (``held_out.support.FixtureEndpoint`` behind the real ``McpCall``) and (2) the model: a
deterministic ``FakeLLM`` that counts its calls and returns canned answers, so "no further model call" is an observed fact
(the counter does not move), never a mock assertion. No live model, CLI, network or mail.

Stated simulation: ``IdentityAuth`` (auth.py, owned elsewhere) is not in front of this server. It would (a) register the new
job's project in ``resources`` after the create response and (b) set ``actor_context.CURRENT_ACTOR``; the tests do both by
hand (``IdWorld.create``). Everything after that is the real path.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from amber_harness import receipts
from amber_harness.actor_context import ActorScope, acting_as
from amber_harness.llm import RoutedStructuredLLM
from amber_harness.planner.adaptive import capability_gap_ticket  # noqa: F401  (import keeps the planner module loaded)
from amber_harness.templates import load_templates
from amber_specialist_common.llm import MODEL, LlmResult, LlmUsage
from mcp import Client

import amberd.server as srv
from amberd.cli import install_identity
from amberd.identity.budgets import Budgets
from amberd.identity.mandates import Authorizer
from amberd.identity.models import Permission, Role
from amberd.identity.store import IdentityStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from held_out import scenarios  # noqa: E402
from held_out.support import FixtureEndpoint, World, default_data  # noqa: E402

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]
GOAL = scenarios.GOAL_D
STEER_TEXT = "Move the on-site date for PKG-7 to 2027-01-10."
FIELDS = ("package_id", "spec_section", "budget_cap_usd", "order_by_date", "required_on_site_date", "vendor_pool")


def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


# ------------------------------------------------------------------------------------------------ the deterministic model
def v2_plan() -> dict[str, Any]:
    """The planner's answer once the PM moved the date: same shape as scenario D v2 but the hold is a literal quoted from the
    steering text (the goal spec itself is not patched by a free-text steer)."""
    plan = scenarios.plan_d("2027-01-10")
    for n in plan["nodes"]:
        if n["id"] == "hold":
            n["params_json"] = json.dumps({"purpose": "deadline", "until": "2027-01-10"}, sort_keys=True)
    return plan


class FakeLLM:
    """A ``StructuredLLM`` provider: counts calls, bills fixed tokens, answers from a table. Never touches a network."""

    def __init__(self, *, model: str | None = MODEL, report_model: str | None = None, tokens: tuple[int, int] = (4000, 2200),
                 answers: dict[str, Any] | None = None) -> None:
        if model is not None:
            self.model = model  # a provider that declares its model lets the guard price it BEFORE calling
        self.report_model = report_model or model or MODEL
        self.tokens, self.calls, self.answers = tokens, [], answers or {}

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        usage = LlmUsage(calls=1, input_tokens=self.tokens[0], output_tokens=self.tokens[1], models=[self.report_model])
        if "outcome" not in schema.get("properties", {}):
            self.calls.append("goal")
            text = messages[0]["content"]
            fields = dict.fromkeys(FIELDS)
            for name, lit in (("package_id", "PKG-7"), ("required_on_site_date", "2026-12-20")):
                if lit in text:
                    fields[name] = lit  # only values quoted from the text survive parse_goal's grounding check
            return LlmResult({"job_type": "generic", **fields}, usage)
        body = json.loads(messages[0]["content"])
        kind = "steer" if "new_evidence" in body else "plan"
        self.calls.append(kind)
        ans = self.answers.get(body["goal_text"] if kind == "plan" else "steer", v2_plan() if kind == "steer" else scenarios.plan_d("2026-12-20"))
        return LlmResult(ans, usage)

    def count(self, kind: str | None = None) -> int:
        return len(self.calls) if kind is None else self.calls.count(kind)


# ------------------------------------------------------------------------------------------------ world
class UsageEndpoint(FixtureEndpoint):
    """A model-using specialist: reports its usage in the envelope like the real ones (``LLM_USAGE`` warning)."""

    def __init__(self, server: str, data: dict[str, Any], cost: float) -> None:
        super().__init__(server, data)
        self.cost = cost

    async def call(self, tool: str, args: dict[str, Any], *, parent_span_id: str | None = None) -> dict[str, Any]:
        env = await super().call(tool, args, parent_span_id=parent_span_id)
        env["warnings"] = [{"code": "LLM_USAGE", "message": f"llm_calls=1, input_tokens=100, output_tokens=50, "
                            f"models=['{MODEL}'], cost_usd={self.cost}, pricing_version=anthropic-2026-11-03"}]
        return env


class IdWorld(World):
    """``World`` + an E1 identity file DB wired into each engine by ``install_identity`` (also after ``restart``)."""

    def __init__(self, tmp: Path, *, llm: FakeLLM, mandate_recipients: set[str] | None = None, with_identity: bool = True,
                 project_max_usd: str | None = None) -> None:
        self.id_path = str(tmp / "identity.db")
        self.env = {"AMBER_IDENTITY_DB": self.id_path} if with_identity else {}
        self.llm = llm
        self.store = IdentityStore(self.id_path)
        self.az = Authorizer(self.store)
        self.store.create_tenant("Acme", "tA")
        self.store.create_project("tA", "Alpha", "pAlpha")
        uid = self.store.create_user("tA", "pm", "pm@x.example")
        self.store.grant("tA", uid, "pAlpha", Role.PROJECT_MANAGER)
        self.uid, self.who = uid, f"user:{uid}"
        self.pm = self.store.authenticate_api_key(self.store.issue_api_key("tA", uid))
        self.mandate = self.az.create_mandate(
            self.pm, "pAlpha", action_types={Permission.SEND_MESSAGE},
            allowed_recipients=mandate_recipients or {"pat@owner.example", "sam@gc.example"}, max_usd="0.00",
            expires_at=time.time() + 86_400 * 365)
        if project_max_usd:
            Budgets(self.store).set_limit("tA", "pAlpha", max_usd=project_max_usd, max_tokens=10_000_000)
        super().__init__(tmp, data={**default_data(), "mcp-email": {}})
        self.scope = ActorScope(self.who, "tA", "pAlpha")
        self.server = self._server()

    def _engine(self):
        eng = super()._engine()
        install_identity(eng, self.env)
        return eng

    def _server(self):
        return srv.build_server(self.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[],
                                endpoints=self.endpoints, router=RoutedStructuredLLM([self.llm]))

    async def restart(self):
        eng = await super().restart()
        self.server = self._server()
        return eng

    def client(self) -> Client:
        return Client(self.server)

    async def tool(self, name: str, args: dict[str, Any], *, scope: bool = True) -> dict[str, Any]:
        with acting_as(self.scope if scope else None):  # the Client (and its server task) is created inside the scope
            async with self.client() as c:
                return (await c.call_tool(name, args)).structured_content

    async def create(self, goal: str = GOAL, *, req: str = "req-54-0001", max_usd: float = 5.0, overrides=None, scope=True,
                     expect_error: bool = False) -> dict[str, Any]:
        env = await self.tool("create_procurement_job", {"goal_text": goal, "client_request_id": req, "max_usd": max_usd,
                                                         **({"goal_overrides": overrides} if overrides else {})}, scope=scope)
        if env["status"] == "ERROR" and not expect_error:
            raise AssertionError(f"create_procurement_job failed: {env['error']}")
        if env["status"] != "ERROR" and self.env:  # what IdentityAuth does after the response
            self.store.register_resource("job", env["result"]["job_id"], "tA", "pAlpha")
        return env

    async def state(self, job: str) -> dict[str, Any]:
        return (await self.tool("get_job_state", {"job_id": job}))["result"]

    async def approve_all(self, job: str, *, who: str | None = None) -> int:
        st = await self.state(job)
        for t in st["open_hitl"]:
            env = await self.tool("resolve_hitl_approval", {"hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"],
                                                            "decision": "approve", "resolved_by": who or self.who})
            assert env["status"] != "ERROR", env
        return len(st["open_hitl"])

    def db(self, sql: str, *a):
        return rows(self.tmp / "harness.db", sql, *a)

    def events(self, job: str, kind: str) -> list[dict[str, Any]]:
        return [json.loads(p) for (p,) in self.db("SELECT payload FROM event_log WHERE job_id=? AND event_type=? ORDER BY seq", job, kind)]

    async def done(self):
        await self.close()
        self.store.close()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("AMBER_ADAPTIVE_PLANNER", "AMBER_CATALOG_PLANNER", "AMBER_LLM_PROVIDERS", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
              "AMBER_LLM_RECORD", "AMBER_LLM_REPLAY_DIR"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def adaptive(monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")


async def world(tmp_path, **kw) -> IdWorld:
    w = IdWorld(tmp_path, llm=kw.pop("llm", None) or FakeLLM(), **kw)
    await w.engine.start()
    return w


# ================================================================================ (a) flag on / flag off
async def test_a_flag_on_plans_an_unfamiliar_job_and_dispatch_runs_through_approval_and_the_mandate_gate(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        env = await w.create()
        assert env["status"] != "ERROR", env
        job = env["result"]["job_id"]
        assert env["result"]["goal_spec"]["job_type"] == "generic"
        st = await w.state(job)
        assert st["plan_version"] == 1 and st["node_counts"], "the adaptive plan was not submitted"
        assert w.llm.calls == ["goal", "plan"]
        assert {n for (n,) in w.db("SELECT node_type FROM dag_nodes WHERE job_id=?", job)} >= {"mcp.call", "hitl.approval", "effect.email"}
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 0, "nothing may be sent before the approval"
        [(t_title,)] = w.db("SELECT title FROM hitl_requests WHERE job_id=? AND status='OPEN'", job)
        assert t_title == "Approve on-site date email"
        assert await w.approve_all(job) == 1
        await w.engine.run_until_quiescent()
        assert [r[2] for r in w.mail_rows()] == ["Required on site: 2026-12-20."]
        assert [json.loads(r[0]) for r in w.mail_rows()] == [["pat@owner.example"]]
        [(status, mode)] = w.db("SELECT status, mode FROM idempotency_ledger WHERE job_id=?", job)
        assert (status, mode) == ("COMMITTED", "COMMIT")
        [(approver, rstatus)] = w.db("SELECT approver, status FROM dispatch_receipts WHERE job_id=?", job)
        assert approver.endswith(w.who) and rstatus == "CONSUMED"
        # the mandate gate ran at dispatch: the identity audit log has an `allowed` send_message decision for Pat
        audit = [(a, o, d) for a, o, d in ((r["action"], r["outcome"], r["detail"]) for r in w.store.audit_rows("tA"))
                 if a == "authorize.send_message"]
        assert any(o == "allowed" and "pat@owner.example" in d for _, o, d in audit), audit
    finally:
        await w.done()


async def test_a_opt_out_is_template_only_even_with_a_planner_that_would_answer(tmp_path, monkeypatch):
    # The adaptive planner is the DEFAULT for a goal with no template; AMBER_ADAPTIVE_PLANNER=0 is the explicit opt-out.
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "0")
    w = await world(tmp_path)
    try:
        env = await w.create()
        job = env["result"]["job_id"]
        st = await w.state(job)
        assert st["node_counts"] == {}, "opt-out must not plan an unfamiliar job"
        assert w.llm.calls == ["goal"], "opt-out: only the shipped goal classification may call the model"
        [t] = st["open_hitl"]
        assert t["title"].startswith("Capability gap") and "catalog_planner" not in json.dumps(t)
        [(diff,)] = w.db("SELECT proposed_diff FROM hitl_requests WHERE job_id=?", job)
        assert "catalog_planner" not in diff and json.loads(diff)["intake"]["missing_operations"]
        assert w.db("SELECT COUNT(*) FROM event_log WHERE event_type IN ('BUDGET_WARNING','BUDGET_EXCEEDED')") == [(0,)]
    finally:
        await w.done()


async def test_a_no_identity_configured_adaptive_planning_is_unchanged(tmp_path, adaptive):
    w = await world(tmp_path, with_identity=False)
    try:
        assert w.engine.authority is None and install_identity(w.engine, {}) is None
        env = await w.create()
        job = env["result"]["job_id"]
        assert (await w.state(job))["node_counts"], "no identity: the plan is made without an authority gate, as before"
        assert not isinstance(w.engine.connectors["email"], type(None)) and type(w.engine.connectors["email"]).__name__ == "SandboxMail"
    finally:
        await w.done()


async def test_a_identity_without_an_actor_fails_closed_to_a_capability_gap(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        env = await w.create(scope=False)  # identity is configured but nobody authenticated this call
        job = env["result"]["job_id"]
        st = await w.state(job)
        assert st["node_counts"] == {} and [t["title"] for t in st["open_hitl"]] == ["CAPABILITY_GAP: Tern cannot plan this job safely"]
        assert w.mail_count() == 0
    finally:
        await w.done()


async def test_a_capability_gap_is_a_structured_handoff_and_missing_info_resumes_through_resolve_hitl(tmp_path, adaptive):
    cannot = {"outcome": "CANNOT", "reason": "No purchase-order read in the catalog.",
              "missing_capabilities": ["mcp-erp.list_purchase_orders"], "nodes": []}
    llm = FakeLLM(answers={scenarios.GOAL_B_GAP: cannot, scenarios.GOAL_M: scenarios.PLAN_M})
    w = await world(tmp_path, llm=llm)
    try:
        env = await w.create(scenarios.GOAL_B_GAP, req="req-54-gap")
        job = env["result"]["job_id"]
        [(diff,)] = w.db("SELECT proposed_diff FROM hitl_requests WHERE job_id=?", job)
        assert json.loads(diff)["intake"]["kind"] == "CAPABILITY_GAP" and "mcp-erp.list_purchase_orders" in diff
        assert (await w.state(job))["node_counts"] == {} and w.mail_count() == 0
        # MISSING_INFO: the plan is valid but binds a date nobody gave; answering the ticket starts it on the SAME job
        env = await w.create(scenarios.GOAL_M, req="req-54-mi")
        mi = env["result"]["job_id"]
        st = await w.state(mi)
        [t] = st["open_hitl"]
        assert "MISSING_INFO" in t["title"] and st["node_counts"] == {}
        calls_before = llm.count()
        out = await w.tool("resolve_hitl_approval", {"hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"], "decision": "edit",
                                                     "constraint_patch": {"required_on_site_date": "2026-12-05"},
                                                     "resolved_by": w.who})
        assert out["status"] != "ERROR", out
        st = await w.state(mi)
        assert st["node_counts"] and st["plan_version"] == 1 and w.db("SELECT COUNT(*) FROM jobs") == [(2,)]
        assert llm.count() == calls_before, "resuming a deferred plan is deterministic: no model call"
    finally:
        await w.done()


# ================================================================================ (b) steer_job revision
async def planned_job_with_approved_receipt(w: IdWorld) -> tuple[str, str]:
    job = (await w.create())["result"]["job_id"]
    await w.engine.run_until_quiescent()
    [old] = (await w.state(job))["open_hitl"]
    assert await w.approve_all(job) == 1  # APPROVED, receipt minted for the OLD email; the approval node has not run yet
    return job, old["hitl_id"]


async def test_b_steer_revision_preview_writes_nothing_then_apply_invalidates_the_old_approval_and_receipt(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        job, old_ticket = await planned_job_with_approved_receipt(w)
        [(rh,)] = w.db("SELECT request_hash FROM dispatch_receipts WHERE status='ACTIVE'")
        base = (w.db("SELECT COUNT(*) FROM event_log WHERE job_id=?", job), (await w.state(job))["plan_version"])
        prev = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "requested_by": w.who})
        assert prev["status"] != "ERROR" and prev["result"]["applied"] is False and prev["result"]["invalidated_nodes"]
        assert (w.db("SELECT COUNT(*) FROM event_log WHERE job_id=?", job), (await w.state(job))["plan_version"]) == base
        calls = w.llm.count()
        env = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": True, "requested_by": w.who})
        assert env["status"] != "ERROR", env
        res = env["result"]
        assert res["applied"] is True and set(res["invalidated_nodes"]) >= {"ask", "tell"}
        assert w.llm.count("steer") == 2 and w.llm.count() == calls + 1  # preview + apply: one planner call each
        [rev] = w.events(job, "PLAN_REVISED")
        assert rev["from_version"] == 1 and rev["to_version"] == 2 and old_ticket in rev["invalidated_hitl"]
        assert w.db("SELECT status FROM hitl_requests WHERE hitl_id=?", old_ticket) == [("SUPERSEDED",)]
        why = await w.engine.store.tx(lambda c: receipts.authorize(c, job_id=job, key="k", request_hash=rh, claim=True, node_id="tell"))
        assert why and "SUPERSEDED" in why, "the receipt minted for the old packet must not authorize"
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 0 and w.db("SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
        assert await w.approve_all(job) == 1  # the NEW packet needs its own approval
        await w.engine.run_until_quiescent()
        assert [r[2] for r in w.mail_rows()] == ["Required on site: 2027-01-10."], "the old date must never be sent"
        assert (await w.state(job))["plan_version"] == 2
    finally:
        await w.done()


async def test_b_revision_is_refused_once_the_effect_was_sent_and_changes_nothing(tmp_path, adaptive):
    llm = FakeLLM(answers={"steer": scenarios.plan_d("2027-03-01")})
    w = await world(tmp_path, llm=llm)
    try:
        job = (await w.create())["result"]["job_id"]
        await w.engine.run_until_quiescent()
        await w.approve_all(job)
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 1
        snap = (w.db("SELECT node_id, status FROM dag_nodes WHERE job_id=? ORDER BY node_id", job), (await w.state(job))["plan_version"])
        env = await w.tool("steer_job", {"job_id": job, "instruction": "Move the on-site date for PKG-7 to 2027-03-01.",
                                         "confirm": True, "requested_by": w.who})
        assert env["status"] == "ERROR" and env["error"]["code"] == "CONFLICT", env
        assert "already has a PREPARED/COMMITTED ledger row" in env["error"]["message"]
        assert (w.db("SELECT node_id, status FROM dag_nodes WHERE job_id=? ORDER BY node_id", job), (await w.state(job))["plan_version"]) == snap
        assert w.mail_count() == 1 and w.events(job, "PLAN_REVISED") == []
    finally:
        await w.done()


async def test_b_the_constraint_patch_path_for_the_date_is_unchanged_and_makes_no_model_call(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        job = (await w.create())["result"]["job_id"]
        calls = w.llm.count()
        env = await w.tool("steer_job", {"job_id": job, "instruction": "Change the required on-site date to 2027-01-10.",
                                         "confirm": True, "requested_by": w.who})
        assert env["status"] != "ERROR" and env["result"]["parsed_actions"][0]["action"] == "PATCH_CONSTRAINT"
        assert w.llm.count() == calls and w.events(job, "PLAN_REVISED") == []
        assert json.loads(w.db("SELECT goal_spec FROM jobs WHERE job_id=?", job)[0][0])["required_on_site_date"] == "2027-01-10"
    finally:
        await w.done()


async def test_b_flag_off_a_free_text_steer_stays_a_note_and_never_calls_the_model(tmp_path):
    w = await world(tmp_path)
    try:
        job = (await w.create())["result"]["job_id"]
        calls = w.llm.count()
        env = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": True, "requested_by": w.who})
        assert env["result"]["parsed_actions"][0]["action"] == "ADD_NOTE" and env["result"]["applied"] is False
        assert w.llm.count() == calls
    finally:
        await w.done()


# ================================================================================ (c) mandates re-checked
async def test_c_a_revoked_mandate_blocks_dispatch_and_leaves_ledger_and_receipt_rows_that_show_it(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        job = (await w.create())["result"]["job_id"]
        await w.engine.run_until_quiescent()
        await w.approve_all(job)
        w.az.revoke_mandate(w.pm, "pAlpha", w.mandate.mandate_id)  # revoked AFTER approval, BEFORE dispatch
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 0, "a revoked mandate must stop the send"
        assert w.db("SELECT COUNT(*) FROM idempotency_ledger WHERE status='COMMITTED'") == [(0,)]
        ledger = w.db("SELECT status, mode, external_ref FROM idempotency_ledger WHERE job_id=?", job)
        assert all(s != "COMMITTED" and ext is None for s, _, ext in ledger), ledger
        [(rstatus, consumed)] = w.db("SELECT status, consumed_idem_key FROM dispatch_receipts WHERE job_id=?", job)
        assert [s for s, _, _ in ledger] == ["FAILED"], ledger  # the ledger row records the refusal, never COMMITTED
        assert rstatus == "CONSUMED" and consumed, "the single-use receipt was spent on the refused attempt"
        [(nstatus, nerr)] = [(s, e) for s, e in w.db("SELECT status, last_error FROM dag_nodes WHERE job_id=? AND node_id='tell'", job)]
        assert nstatus == "FAILED" and "mandate refused the send: NO_MANDATE" in nerr
        denied = [r for r in w.store.audit_rows("tA") if r["action"] == "authorize.send_message" and r["outcome"] == "denied"]
        assert denied and "NO_MANDATE" in denied[-1]["detail"]
    finally:
        await w.done()


async def test_c_a_mandate_narrowed_to_other_recipients_blocks_dispatch(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        job = (await w.create())["result"]["job_id"]
        await w.engine.run_until_quiescent()
        await w.approve_all(job)
        w.az.revoke_mandate(w.pm, "pAlpha", w.mandate.mandate_id)
        w.az.create_mandate(w.pm, "pAlpha", action_types={Permission.SEND_MESSAGE}, allowed_recipients={"someone@else.example"},
                            max_usd="0.00", expires_at=time.time() + 86_400)
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 0
        denied = [r for r in w.store.audit_rows("tA") if r["action"] == "authorize.send_message" and r["outcome"] == "denied"]
        assert denied and "MANDATE_OUT_OF_SCOPE" in denied[-1]["detail"]
        assert w.db("SELECT COUNT(*) FROM idempotency_ledger WHERE status='COMMITTED'") == [(0,)]
    finally:
        await w.done()


async def test_c_steering_after_the_mandate_is_revoked_is_refused_by_the_authority_recheck_and_changes_nothing(tmp_path, adaptive):
    w = await world(tmp_path)
    try:
        job = (await w.create())["result"]["job_id"]
        await w.engine.run_until_quiescent()
        w.az.revoke_mandate(w.pm, "pAlpha", w.mandate.mandate_id)
        env = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": True, "requested_by": w.who})
        assert env["status"] != "ERROR" and env["result"]["applied"] is False
        note = env["result"]["parsed_actions"][0]["args"]["plan_revision"]
        assert note["planner_outcome"] == "CAPABILITY_GAP" and any("NO_MANDATE" in e for e in note["errors"]), note
        assert (await w.state(job))["plan_version"] == 1 and w.events(job, "PLAN_REVISED") == []
    finally:
        await w.done()


# ================================================================================ (d) budgets stop model calls
async def test_d_exhausted_job_budget_stops_every_further_model_call_and_emits_the_event(tmp_path, adaptive):
    llm = FakeLLM(tokens=(4000, 2200))  # $0.03 per call at config/pricing.yaml: goal + plan = $0.06 > max_usd 0.05
    w = await world(tmp_path, llm=llm)
    try:
        env = await w.create(max_usd=0.05)
        job = env["result"]["job_id"]
        assert llm.calls == ["goal", "plan"] and (await w.state(job))["node_counts"], "the in-flight call finishes; nothing after it"
        [(spent, cap)] = w.db("SELECT spent_usd, max_usd FROM jobs WHERE job_id=?", job)
        assert spent == pytest.approx(0.06) and cap == 0.05
        [ev] = w.events(job, "BUDGET_EXCEEDED")
        assert ev["reason"] == "JOB_BUDGET"
        n = llm.count()
        steer = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": True, "requested_by": w.who})
        assert steer["status"] == "ERROR" and steer["error"]["code"] == "BUDGET_EXCEEDED", steer
        retry = await w.create(max_usd=0.05)  # an idempotent retry of the same request would re-bill the model: refused
        assert retry["status"] != "ERROR" and retry["result"]["created"] is False and retry["result"]["job_id"] == job
        assert any(x["code"] == "BUDGET_EXCEEDED" for x in retry["warnings"]), retry["warnings"]
        assert llm.count() == n, "the provider was called after the budget was exhausted"
        assert len(w.events(job, "BUDGET_EXCEEDED")) == 1, "one event per (job, reason), not one per refusal"
        assert w.db("SELECT COUNT(*) FROM telemetry_spans WHERE trace_id=? AND span_kind='LLM'", job) == [(2,)]
    finally:
        await w.done()


async def test_d_warning_at_80_percent_then_exceeded_after_the_next_call(tmp_path, adaptive):
    llm = FakeLLM(tokens=(3000, 1500))  # $0.021 per call: goal+plan = $0.042 (84% of 0.05), steer -> $0.063
    w = await world(tmp_path, llm=llm)
    try:
        job = (await w.create(max_usd=0.05))["result"]["job_id"]
        assert llm.calls == ["goal", "plan"]
        [warn] = w.events(job, "BUDGET_WARNING")
        assert warn["scope"] == "job" and float(warn["spent_usd"]) == pytest.approx(0.042) and w.events(job, "BUDGET_EXCEEDED") == []
        env = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": False, "requested_by": w.who})
        assert env["status"] != "ERROR" and llm.count("steer") == 1, "under the cap a call is allowed"
        assert [e["reason"] for e in w.events(job, "BUDGET_EXCEEDED")] == ["JOB_BUDGET"]
        env = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": False, "requested_by": w.who})
        assert env["status"] == "ERROR" and env["error"]["code"] == "BUDGET_EXCEEDED" and llm.count("steer") == 1
    finally:
        await w.done()


async def test_d_unknown_model_price_is_never_treated_as_zero(tmp_path, adaptive):
    # (1) a provider that DECLARES an unpriced model is refused before the call: the job is parked with a ticket
    llm = FakeLLM(model="mystery-model-9")
    w = await world(tmp_path, llm=llm)
    try:
        env = await w.create()
        job = env["result"]["job_id"]
        assert llm.calls == [], "an unpriced model must not be called"
        assert any(x["code"] == "BUDGET_EXCEEDED" for x in env["warnings"])
        st = await w.state(job)
        assert st["node_counts"] == {} and [t["title"] for t in st["open_hitl"]] == ["BUDGET_EXCEEDED: no model call was made (PRICE_UNKNOWN)"]
        assert [e["reason"] for e in w.events(job, "BUDGET_EXCEEDED")] == ["PRICE_UNKNOWN"]
    finally:
        await w.done()


async def test_d_usage_that_comes_back_unpriced_is_flagged_and_refuses_everything_after_it(tmp_path, adaptive):
    llm = FakeLLM(model=None, report_model="mystery-model-9")  # does not declare a model: only the returned usage reveals it
    w = await world(tmp_path, llm=llm)
    try:
        env = await w.create()
        job = env["result"]["job_id"]
        assert llm.calls == ["goal"], "the second call is refused once the first came back with an unpriced model"
        assert w.db("SELECT cost_usd, json_extract(attrs,'$.cost_unavailable') FROM telemetry_spans WHERE trace_id=? AND span_kind='LLM'",
                    job) == [(0.0, 1)], "recorded as cost_unavailable, not as a $0 measurement"
        assert [e["reason"] for e in w.events(job, "BUDGET_EXCEEDED")] == ["PRICE_UNKNOWN"]
        assert (await w.state(job))["node_counts"] == {}
    finally:
        await w.done()


async def test_d_a_model_using_specialist_node_is_refused_before_dispatch_once_spent_and_its_usage_counts(tmp_path):
    w = await world(tmp_path)
    try:
        w.endpoints["mcp-spec-compliance"] = UsageEndpoint("mcp-spec-compliance", {"check_compliance": {"ok": True}}, cost=0.5)
        w.endpoints["mcp-bid-leveler"] = UsageEndpoint("mcp-bid-leveler", {"level_bids": {"ok": True}}, cost=0.5)
        job, _ = await w.engine.create_job(goal_text="spec check", client_request_id="req-54-node0001", max_usd=0.4,
                                           goal_spec={"job_type": "generic", "objective": "spec check"})
        await w.engine.submit_plan(job, {"nodes": [
            {"id": "n1", "type": "mcp.call", "params": {"server": "mcp-spec-compliance", "tool": "check_compliance", "args": {}}},
            {"id": "n2", "type": "mcp.call", "params": {"server": "mcp-bid-leveler", "tool": "level_bids", "args": {}}}],
            "edges": [["n1", "n2"]]})
        await w.engine.run_until_quiescent()
        assert dict(w.db("SELECT node_id, status FROM dag_nodes WHERE job_id=?", job)) == {"n1": "SUCCEEDED", "n2": "FAILED"}
        assert w.endpoints["mcp-spec-compliance"].calls and not w.endpoints["mcp-bid-leveler"].calls, "n2 must not be dispatched"
        [(err,)] = w.db("SELECT last_error FROM dag_nodes WHERE job_id=? AND node_id='n2'", job)
        assert "BUDGET_EXCEEDED (JOB_BUDGET)" in err
        assert [e["reason"] for e in w.events(job, "BUDGET_EXCEEDED")] == ["JOB_BUDGET"]
        spend = await w.engine.budget_guard.snapshot(job)
        assert spend["specialist_usd"] == pytest.approx(0.5) and spend["spent_usd"] == pytest.approx(0.5)
    finally:
        await w.done()


# ================================================================================ (e) restart keeps spend and still refuses
async def test_e_restart_rebuilds_job_spend_from_persisted_rows_and_still_refuses(tmp_path, adaptive):
    llm = FakeLLM(tokens=(4000, 2200))
    w = await world(tmp_path, llm=llm)
    try:
        job = (await w.create(max_usd=0.05))["result"]["job_id"]
        assert w.events(job, "BUDGET_EXCEEDED")
        before = await w.engine.budget_guard.snapshot(job)
        await w.restart()
        after = await w.engine.budget_guard.snapshot(job)
        assert after == before and after["spent_usd"] > after["max_usd"], "restart must not reset spend"
        n = llm.count()
        steer = await w.tool("steer_job", {"job_id": job, "instruction": STEER_TEXT, "confirm": True, "requested_by": w.who})
        assert steer["status"] == "ERROR" and steer["error"]["code"] == "BUDGET_EXCEEDED"
        retry = await w.create(max_usd=0.05)
        assert retry["result"]["created"] is False and llm.count() == n
        assert len(w.events(job, "BUDGET_EXCEEDED")) == 1
    finally:
        await w.done()


async def test_e_restart_keeps_project_spend_and_a_new_job_is_parked_without_any_model_call(tmp_path, adaptive):
    llm = FakeLLM(tokens=(4000, 2200))  # $0.03 per call; the project cap is $0.05
    w = await world(tmp_path, llm=llm, project_max_usd="0.05")
    try:
        first = (await w.create(req="req-54-p-0001"))["result"]["job_id"]
        assert llm.calls == ["goal", "plan"]  # the first call ($0.03) was under the cap; the second was the in-flight overshoot
        used, _ = Budgets(w.store).usage("tA", "pAlpha")
        assert float(used) == pytest.approx(0.06)
        assert [e["reason"] for e in w.events(first, "BUDGET_EXCEEDED")] == ["PROJECT_BUDGET"]
        n = llm.count()
        second = await w.create(req="req-54-p-0002")
        assert second["status"] != "ERROR" and llm.count() == n, "project budget spent: not one more model call"
        job2 = second["result"]["job_id"]
        st = await w.state(job2)
        assert st["node_counts"] == {} and st["open_hitl"][0]["title"].startswith("BUDGET_EXCEEDED")
        assert [e["reason"] for e in w.events(job2, "BUDGET_EXCEEDED")] == ["PROJECT_BUDGET"]
        await w.restart()  # a NEW Engine + a NEW Budgets on the same files
        used2, _ = Budgets(w.store).usage("tA", "pAlpha")
        assert used2 == used, "project spend is rebuilt from budget_usage rows"
        third = await w.create(req="req-54-p-0003")
        assert third["status"] != "ERROR" and llm.count() == n
        assert [e["reason"] for e in w.events(third["result"]["job_id"], "BUDGET_EXCEEDED")] == ["PROJECT_BUDGET"]
        alerts = [a["code"] for a in Budgets(w.store).alerts("tA", "pAlpha")]
        assert "BUDGET_EXHAUSTED" in alerts
    finally:
        await w.done()


async def test_e_restart_a_specialist_node_is_still_refused_from_persisted_span_usage(tmp_path):
    w = await world(tmp_path)
    try:
        w.endpoints["mcp-spec-compliance"] = UsageEndpoint("mcp-spec-compliance", {"check_compliance": {"ok": True}}, cost=0.5)
        w.endpoints["mcp-bid-leveler"] = UsageEndpoint("mcp-bid-leveler", {"level_bids": {"ok": True}}, cost=0.5)
        job, _ = await w.engine.create_job(goal_text="spec check", client_request_id="req-54-node0002", max_usd=0.4,
                                           goal_spec={"job_type": "generic", "objective": "spec check"})
        await w.engine.submit_plan(job, {"nodes": [
            {"id": "n1", "type": "mcp.call", "params": {"server": "mcp-spec-compliance", "tool": "check_compliance", "args": {}}}],
            "edges": []})
        await w.engine.run_until_quiescent()
        assert w.db("SELECT status FROM dag_nodes WHERE job_id=?", job) == [("SUCCEEDED",)]
        await w.restart()
        w.endpoints["mcp-bid-leveler"] = UsageEndpoint("mcp-bid-leveler", {"level_bids": {"ok": True}}, cost=0.5)
        job2, _ = await w.engine.create_job(goal_text="again", client_request_id="req-54-node0003", max_usd=0.4,
                                            goal_spec={"job_type": "generic", "objective": "again"})
        assert (await w.engine.budget_guard.snapshot(job))["spent_usd"] == pytest.approx(0.5)
        with pytest.raises(Exception) as e:
            await w.engine.budget_guard.check_node(job, "mcp.call", {"server": "mcp-bid-leveler"})
        assert "JOB_BUDGET" in str(e.value) and not w.endpoints["mcp-bid-leveler"].calls
        assert job2 != job  # a different job has its own (unspent) budget
        await w.engine.budget_guard.check_node(job2, "mcp.call", {"server": "mcp-bid-leveler"})
    finally:
        await w.done()
