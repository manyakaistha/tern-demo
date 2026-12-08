"""E7 (#41): adaptive planning, typed waits / bounded loops, structural replanning, safe cancel, context discovery and the
frozen held-out suite. All model answers come from committed replay fixtures (``evals/held_out/replay``); no model or CLI
is ever called and every provider key is cleared.

Real code under test: the engine, ledger, receipts, SQLite stores, a real ``SandboxMail`` provider and the real E1
``Authorizer`` (mandates). Only the read tools' DATA is a fixture (``held_out.support.FixtureEndpoint``, served through the
real ``McpCall`` handler). Assertions are on provider rows, ledger rows, receipt rows and event-log rows.

What this does NOT show: that a live model produces the replayed answers (owner gate: ``test_live_held_out_run``), nor that
any job can be planned: eight scenarios and a fixed catalog.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from amber_connectors_sdk.protocols import CAPABILITY_CATALOG, PERMISSION_BY_SIDE_EFFECT
from amber_harness import core, receipts
from amber_harness.clock import iso
from amber_harness.core import EngineError
from amber_harness.planner import ir as ir_mod
from amber_harness.planner import revision
from amber_harness.planner.adaptive import deferred_intake_planner, finalize, plan_adaptive
from amber_harness.planner.capabilities import CapabilityCatalog
from amber_harness.planner.catalog_planner import Catalog
from amber_harness.planner.discovery import ArtifactContextSource, Scope, ToolContextSource, discover_context
from amber_harness.planner.plan_validator import ADAPTIVE_TYPES, validate_composed_plan

sys.path.insert(0, str(Path(__file__).resolve().parent))
from held_out import harness, scenarios  # noqa: E402
from held_out.support import SERVERS, Identity, World, default_data, replay_router  # noqa: E402

pytestmark = pytest.mark.anyio


# ------------------------------------------------------------------------------------------------- helpers
def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def statuses(w: World, job: str) -> dict[str, str]:
    return dict(rows(w.tmp / "harness.db", "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job))


async def open_tickets(eng, job):
    return (await eng.job_state(job))["open_hitl"]


async def approve_open(eng, job, *, who="pm"):
    n = 0
    for t in await open_tickets(eng, job):
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                               option_id="approve", resolved_by=who)
        n += 1
    return n


async def start(w: World, name: str, router, ident: Identity | None = None, *, spec_extra=None):
    """Plan the named scenario through the REAL adaptive pipeline (replay model), then open the job exactly the way
    admission does: tickets (if any) on ``create_job``, the plan on ``submit_plan``."""
    goal, spec, profile, evidence, _ = scenarios.SCENARIOS[name]
    ident = ident or Identity()
    res = await plan_adaptive(goal, {**spec, **(spec_extra or {})}, router, catalog=harness.catalog_for(profile, ident),
                              gate=ident.gate("auditor" if profile == "auditor" else "pm"), endpoints=w.endpoints,
                              available_servers=SERVERS, evidence_text=evidence)
    gs = {**spec, **(spec_extra or {})}
    if res.unresolved_fields:
        gs["unresolved_fields"] = res.unresolved_fields
    job, _ = await w.engine.create_job(goal_text=goal, client_request_id=f"req-{name}-0001", goal_spec=gs,
                                       intake_tickets=res.tickets or None)
    if res.plan is not None:
        await w.engine.submit_plan(job, res.plan)
    return job, res


@pytest.fixture
def router(monkeypatch, tmp_path):
    return replay_router(monkeypatch, harness.stage_frozen_replay(tmp_path / "replay"))


@pytest.fixture
async def world(tmp_path):
    w = World(tmp_path)
    await w.engine.start()
    yield w
    await w.close()


# ================================================================================ F37: capability catalog (from E3)
def test_catalog_is_built_from_the_e3_catalog_and_matches_the_27_planner_reads():
    cat = CapabilityCatalog(SERVERS)
    assert cat.plannable(), "the catalog offers nothing"
    for cap in cat.plannable():
        e3 = CAPABILITY_CATALOG[(cap.server, cap.tool)]
        assert e3.side_effect == cap.side_effect == "read_only"  # only reads are plannable tools
        assert cap.required_permission == e3.required_permission == PERMISSION_BY_SIDE_EFFECT["read_only"]
        assert cap.input_schema is not None and cap.output_def
    old = {f"{s}.{t}" for (s, t) in Catalog(SERVERS)._tools}  # the #27 planner's hand-built view
    assert {c.name for c in cat.plannable()} == old, "the E3-derived catalog must not drift from the #27 read allowlist"
    # an effect is never a planned tool: external_send tools carry the limitation and are not plannable
    send = cat.capability("mcp-email", "send_email")
    assert send and send.side_effect == "external_send" and not send.plannable
    assert any("approval-gated effect node" in x for x in send.limitations)
    manifest = {(m["server"], m["tool"]): m for m in cat.manifest()}
    assert manifest[("mcp-erp", "void_po")]["side_effect"] == "commit" and not manifest[("mcp-erp", "void_po")]["plannable"]


def test_catalog_reports_unavailable_and_unauthorized_capabilities_separately():
    only_erp = CapabilityCatalog({"mcp-erp"})
    assert only_erp.status("mcp-vendor-intel", "vendor_history") == "unavailable_server"
    assert only_erp.status("mcp-erp", "list_vendors") == "available"
    assert only_erp.status("mcp-erp", "list_purchase_orders") == "unknown"
    assert only_erp.status("mcp-erp", "void_po") == "not_plannable"

    class NoRead:
        def permits(self, side_effect):
            return side_effect != "read_only"

    locked = CapabilityCatalog(SERVERS, gate=NoRead())
    assert locked.plannable() == [] and locked.status("mcp-erp", "list_vendors") == "unauthorized"
    gaps = locked.gaps(["mcp-erp.list_vendors", "mcp-erp.list_invoices"])
    assert gaps == {"missing": ["mcp-erp.list_invoices"], "unauthorized": ["mcp-erp.list_vendors"]}
    assert locked.sha256 != CapabilityCatalog(SERVERS).sha256  # the prompt (and replay key) tracks authority


# ================================================================================ F38/F39: IR, validator, bounds
def ok_catalog():
    return CapabilityCatalog(SERVERS)


def ir(*nodes):
    return {"nodes": [{"after": [], **n} for n in nodes]}


def read(i, after=()):
    return {"id": i, "type": "mcp.call", "params": {"server": "mcp-erp", "tool": "list_project_parties", "args": {}},
            "after": list(after)}


def done(*after):
    return {"id": "done", "type": "complete.check", "params": {}, "after": list(after)}


def fin(nodes, goal="Check things for V-A and V-B on 2026-12-20.", spec=None):
    return finalize(ir(*nodes), goal_text=goal, goal_spec=spec or {}, catalog=ok_catalog())


def test_unfamiliar_plan_with_fanout_wait_and_bounded_loop_validates_and_stays_within_every_cap():
    goal, spec, *_ , answer = scenarios.SCENARIOS["a_unfamiliar_job_waits_and_loop"]
    parsed, why = ir_mod.normalize_ir(answer)
    assert parsed is not None, why
    plan, errs = finalize(parsed, goal_text=goal, goal_spec=spec, catalog=ok_catalog())
    assert errs == [] and plan is not None
    types = [n["type"] for n in plan["nodes"]]
    assert types.count("wait.timer") == 2 and types.count("effect.email") == 3 and types.count("hitl.approval") == 3
    ids = {n["id"] for n in plan["nodes"]}
    assert {"hist__v_a", "flags__v_b", "gap__i1", "gap__i2", "nudge_mail__i2"} <= ids
    assert len(plan["nodes"]) <= 60
    # each reminder iteration waits for the previous one: bounded sequential loop, not a parallel blast
    assert ["nudge_mail__i1", "gap__i2"] in plan["edges"] and ["email_pm", "gap__i1"] in plan["edges"]


@pytest.mark.parametrize("nodes,needle", [
    # fan-out wider than the hard cap / its own max_width / over an unquoted id / nested composite
    ([read("p"), {"id": "f", "type": "fanout", "params": {"over": [f"V-{c}" for c in "ABCDEFGHI"], "max_width": 8,
                                                         "body": [{"id": "h", "type": "mcp.call", "params": {
                                                             "server": "mcp-vendor-intel", "tool": "vendor_history",
                                                             "args": {"vendor_id": "$item"}}}]}, "after": ["p"]}, done("f")],
     "exceeds max_width"),
    ([read("p"), {"id": "f", "type": "fanout", "params": {"over": ["V-Z"], "max_width": 2, "body": [
        {"id": "h", "type": "mcp.call", "params": {"server": "mcp-vendor-intel", "tool": "vendor_history",
                                                   "args": {"vendor_id": "$item"}}}]}, "after": ["p"]}, done("f")],
     "not quoted from the goal"),
    ([read("p"), {"id": "f", "type": "fanout", "params": {"over": ["V-A"], "max_width": 1, "body": [
        {"id": "inner", "type": "loop", "params": {"max_iterations": 2, "body": []}}]}, "after": ["p"]}, done("f")],
     "cannot be nested"),
    # loops: bounded iterations only
    ([read("p"), {"id": "l", "type": "loop", "params": {"max_iterations": 6, "body": [
        {"id": "g", "type": "wait.timer", "params": {"purpose": "reminder", "after": {"hours": 1}}}]}, "after": ["p"]}, done("l")],
     "max_iterations must be an integer 1..5"),
    # waits: bounded
    ([read("p"), {"id": "w", "type": "wait.event", "params": {"where": {"kind": "vendor_quote"}}, "after": ["p"]}, done("w")],
     "bounded timeout_after"),
    ([read("p"), {"id": "w", "type": "wait.timer", "params": {"purpose": "deadline", "after": {"days": 91}}, "after": ["p"]},
      done("w")], "at most 90 days"),
    ([read("p"), {"id": "w", "type": "wait.timer", "params": {"purpose": "deadline", "after": {"days": 1},
                                                              "until": "2026-12-20"}, "after": ["p"]}, done("w")],
     "exactly one of after / until"),
    ([read("p"), {"id": "w", "type": "wait.timer", "params": {"purpose": "deadline", "until": "2031-01-01"}, "after": ["p"]},
      done("w")], "not in the goal text"),  # a date the goal never gave is an invented entity
    ([read("p"), {"id": "w", "type": "wait.timer", "params": {"purpose": "nap", "after": {"days": 1}}, "after": ["p"]}, done("w")],
     "purpose must be one of"),
])
def test_validator_enforces_bounds_on_waits_loops_and_fanout(nodes, needle):
    plan, errs = fin(nodes, goal="Check V-A and V-B for Project Alpha on 2026-12-20.")
    assert plan is None and any(needle in e for e in errs), errs


def test_an_effect_unrolled_from_a_loop_body_still_needs_its_own_approval():
    body = [{"id": "m", "type": "effect.email", "params": {"directory": "p", "party_roles": ["Project Manager"],
                                                          "subject": "Reminder", "body_text": "x"}}]
    plan, errs = fin([read("p"), {"id": "l", "type": "loop", "params": {"max_iterations": 2, "body": body}, "after": ["p"]},
                      done("l")], goal="Remind the Project Manager twice.")
    assert plan is None and any(e.startswith("V4") and "not dominated" in e for e in errs), errs
    body.insert(0, {"id": "a", "type": "hitl.approval", "params": {"title": "ok?", "question": "send?"}, "after": ["p"]})
    body[1]["after"] = ["a"]
    plan, errs = fin([read("p"), {"id": "l", "type": "loop", "params": {"max_iterations": 2, "body": body}, "after": ["p"]},
                      done("l")], goal="Remind the Project Manager twice.")
    assert errs == [] and plan is not None


def test_expansion_is_capped_by_the_node_limit():
    def loop(i):
        return {"id": f"l{i}", "type": "loop", "params": {"max_iterations": 5, "body": [
            {"id": f"a{i}", "type": "wait.timer", "params": {"purpose": "reminder", "after": {"hours": 1}}},
            {"id": f"b{i}", "type": "wait.timer", "params": {"purpose": "reminder", "after": {"hours": 1}}, "after": [f"a{i}"]}]},
            "after": ["p"]}
    nodes = [read("p")] + [loop(i) for i in range(7)] + [done(*[f"l{i}" for i in range(7)])]
    plan, errs = fin(nodes, goal="Wait a lot.")
    assert plan is None and any("exceeds the limit of 60" in e for e in errs), errs
    clash = [read("p"), {**loop(1), "id": "x"}, {**loop(1), "id": "y"}, done("x", "y")]
    plan, errs = fin(clash, goal="Wait a lot.")
    assert plan is None and any("duplicate node id after expansion" in e for e in errs), errs


# ================================================================================ planning outcomes (replay model)
def templates_state():
    import hashlib
    from amber_harness.templates import load_templates
    d = Path(__file__).resolve().parents[1] / "config" / "templates"
    files = {p.name: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest() for p in sorted(d.glob("*"))}
    return sorted(load_templates(d)), files


async def test_replayed_unfamiliar_job_plans_without_template_edits(router, world):
    before = templates_state()
    assert "generic" not in before[0]  # no template exists for this job type
    job, res = await start(world, "a_unfamiliar_job_waits_and_loop", router)
    assert res.outcome == "PLANNED" and res.plan and not res.tickets
    assert (await world.engine.job_state(job))["plan_version"] == 1
    assert templates_state() == before  # ...and none was added or edited to make it plan


async def test_missing_capability_is_a_structured_capability_gap_handoff_not_a_silent_failure(router, world):
    job, res = await start(world, "b_missing_capability", router)
    assert res.outcome == "CAPABILITY_GAP" and res.plan is None
    assert res.missing_capabilities == ["mcp-erp.list_invoices", "mcp-erp.list_purchase_orders"] or \
        sorted(res.missing_capabilities) == ["mcp-erp.list_invoices", "mcp-erp.list_purchase_orders"]
    [t] = res.tickets
    assert t["detail"]["kind"] == "CAPABILITY_GAP" and t["detail"]["missing_capabilities"]
    st = await world.engine.job_state(job)
    assert st["node_counts"] == {} and [h["trigger_type"] for h in st["open_hitl"]] == ["MISSING_DATA"]
    assert "CAPABILITY_GAP" in st["open_hitl"][0]["title"]
    assert world.mail_count() == 0 and rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]


async def test_an_actor_without_send_permission_gets_an_unauthorized_capability_gap_never_a_plan(router, world):
    job, res = await start(world, "b_unauthorized_effect", router)
    assert res.outcome == "CAPABILITY_GAP" and res.plan is None
    assert res.unauthorized_capabilities == ["mcp-email.send_email"]
    assert any(e.startswith("V9") for e in res.errors)
    assert (await world.engine.job_state(job))["node_counts"] == {}


async def test_planner_unavailable_and_garbage_answers_fall_back_to_the_gap_ticket(world, monkeypatch):
    res = await plan_adaptive("do something", {"job_type": "generic", "objective": "x"}, None, available_servers=SERVERS)
    assert res.outcome == "PLANNER_UNAVAILABLE" and res.tickets[0]["detail"]["kind"] == "CAPABILITY_GAP"

    class Junk:
        async def complete(self, **kw):
            from amber_specialist_common.llm import LlmResult, LlmUsage
            return LlmResult({"outcome": "PLAN", "nodes": "x"}, LlmUsage())
    res = await plan_adaptive("do something", {"job_type": "generic", "objective": "x"}, Junk(), available_servers=SERVERS)
    assert res.outcome == "INVALID_OUTPUT" and res.plan is None and res.tickets


async def test_unguarded_contradictory_specialists_are_rejected_by_the_validator(router, world):
    job, res = await start(world, "c_contradiction_unguarded", router)
    assert res.outcome == "REJECTED" and res.plan is None
    assert any(e.startswith("V11") and "check.evidence" in e for e in res.errors), res.errors
    assert (await world.engine.job_state(job))["node_counts"] == {}


# ================================================================================ run a planned unfamiliar job end to end
def reminder_ir(*, stop=True):
    """Sonnet-shaped event-wait loop, with the explicit stop predicate optionally enabled."""
    import copy
    parsed, why = ir_mod.normalize_ir(copy.deepcopy(scenarios.PLAN_A))
    assert parsed, why
    loop = next(n for n in parsed["nodes"] if n["type"] == "loop")
    loop["params"]["body"][0].update(type="wait.event", params={
        "where": {"kind": "confirmation"}, "reply_to": "email_pm", "timeout_after": {"days": 3}})
    if stop:
        loop["params"]["until_event"] = "gap"
    return parsed


async def start_reminders(world, *, stop=True):
    plan, errors = finalize(reminder_ir(stop=stop), goal_text=scenarios.GOAL_A,
                            goal_spec={}, catalog=ok_catalog())
    assert plan is not None and errors == [], errors
    job, _ = await world.engine.create_job(goal_text=scenarios.GOAL_A, goal_spec={}, client_request_id="reminder-stop")
    await world.engine.submit_plan(job, plan)
    await world.engine.run_until_quiescent()
    await approve_open(world.engine, job)
    await world.engine.run_until_quiescent()
    return job


async def confirmation(world, job, *, reply=None, target_job=None):
    output = rows(world.tmp / "harness.db", "SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id='email_pm'", job)[0][0]
    message_id = json.loads(world.engine.store.blobs.get(output))["message_id"]
    return await world.engine.submit_external_event(job_id=target_job or job, event_kind="webhook", dedupe_key="confirmation",
        payload={"kind": "confirmation", "in_reply_to": reply or message_id})


async def test_plain_event_wait_loop_does_not_stop_after_confirmation(world):
    """Structural acceptance alone misses the goal: an ordinary loop still asks to send after an event."""
    job = await start_reminders(world, stop=False)
    await confirmation(world, job)
    await world.engine.run_until_quiescent()
    for expected in (2, 3):
        assert len(await open_tickets(world.engine, job)) == 1
        await approve_open(world.engine, job)
        await world.engine.run_until_quiescent()
        assert world.mail_count() == expected  # both reminders send after confirmation, without advancing time
    assert (await world.engine.job_state(job))["status"] == "SUCCEEDED"


async def test_confirmation_already_logged_before_the_loop_opens_is_not_lost(world):
    job = await start_reminders(world)
    # Use a second guarded job whose event is received before any event wait has been registered.
    parsed = reminder_ir()
    plan, errors = finalize(parsed, goal_text=scenarios.GOAL_A, goal_spec={}, catalog=ok_catalog())
    assert not errors
    # A separate job uses a goal-scoped event predicate, with no email correlation required.
    for n in plan["nodes"]:
        if n["type"] == "wait.event":
            n["params"].pop("reply_to")
    second, _ = await world.engine.create_job(goal_text=scenarios.GOAL_A, goal_spec={}, client_request_id="early-event")
    await world.engine.submit_plan(second, plan)
    await world.engine.submit_external_event(job_id=second, event_kind="webhook", dedupe_key="early",
                                             payload={"kind": "confirmation"})
    await world.engine.run_until_quiescent()
    await approve_open(world.engine, second)
    await world.engine.run_until_quiescent()
    assert (await world.engine.job_state(second))["status"] == "SUCCEEDED"
    assert statuses(world, second)["nudge_mail__i1"] == "SKIPPED"
    assert statuses(world, job)["gap__i1"] == "WAITING"


async def test_guarded_loop_revision_rewrites_stop_references_and_ignores_renaming(world):
    job = await start_reminders(world)
    plan, errors = finalize(reminder_ir(), goal_text=scenarios.GOAL_A, goal_spec={}, catalog=ok_catalog())
    assert not errors
    names = {n["id"]: "r_" + n["id"] for n in plan["nodes"]}
    renamed = {"nodes": [{**n, "id": names[n["id"]], "params": revision._ref_rewrite(n["params"], names)}
                          for n in plan["nodes"]], "edges": [[names[a], names[b]] for a, b in plan["edges"]]}
    out = await world.engine.revise_plan(job, renamed, reason="Equivalent node names", requested_by="pm", catalog=ok_catalog())
    assert out["changed"] is False
    for n in plan["nodes"]:
        if n["type"] == "wait.event":
            n["params"]["timeout_after"] = {"days": 2}
    out = await world.engine.revise_plan(job, plan, reason="Shorter bounded wait", requested_by="pm", catalog=ok_catalog())
    assert out["changed"] is True
    await world.engine.run_until_quiescent()
    await confirmation(world, job)
    eng = await world.restart()
    await eng.run_until_quiescent()
    assert world.mail_count() == 1 and (await eng.job_state(job))["status"] == "SUCCEEDED"
    assert await eng.store.read(lambda c: core.verify_resume(c, job))


@pytest.mark.parametrize("phase", ["waiting", "timeout_ready", "approval_open", "approved", "second_round"])
async def test_confirmation_stops_reminders_and_survives_restart(world, phase):
    job = await start_reminders(world)
    eng = world.engine
    old_ticket = None
    expected_mail = 1
    if phase != "waiting":
        world.clock.advance(days=3, minutes=1)
        if phase != "timeout_ready":
            await eng.run_until_quiescent()
            [old_ticket] = await open_tickets(eng, job)
        if phase in {"approved", "second_round"}:
            await approve_open(eng, job)
        if phase == "second_round":
            await eng.run_until_quiescent()
            assert world.mail_count() == 2
            expected_mail = 2
    await confirmation(world, job)
    eng = await world.restart()
    await eng.run_until_quiescent()
    assert world.mail_count() == expected_mail
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"
    assert await open_tickets(eng, job) == []
    assert statuses(world, job)["nudge_mail__i2"] == "SKIPPED"
    if old_ticket and phase == "approval_open":
        with pytest.raises(EngineError):
            await eng.resolve_hitl(hitl_id=old_ticket["hitl_id"], decision_nonce=old_ticket["decision_nonce"],
                                   decision="approve", resolved_by="pm")
    assert await eng.store.read(lambda c: core.verify_resume(c, job))
    world.clock.advance(days=30)
    await eng.run_until_quiescent()
    assert world.mail_count() == expected_mail


async def test_unrelated_confirmations_do_not_stop_the_loop_and_timeouts_are_bounded(world):
    job = await start_reminders(world)
    other, _ = await world.engine.create_job(goal_text="Other job", goal_spec={}, client_request_id="other")
    await confirmation(world, job, target_job=other)
    await confirmation(world, job, reply="unrelated-message")
    await world.engine.run_until_quiescent()
    assert statuses(world, job)["gap__i1"] == "WAITING"
    for expected in (2, 3):
        world.clock.advance(days=3, minutes=1)
        await world.engine.run_until_quiescent()
        assert world.mail_count() == expected - 1
        assert len(await open_tickets(world.engine, job)) == 1
        await approve_open(world.engine, job)
        await world.engine.run_until_quiescent()
        assert world.mail_count() == expected
    assert (await world.engine.job_state(job))["status"] == "SUCCEEDED"
    assert await world.engine.store.read(lambda c: core.verify_resume(c, job))


async def test_confirmation_after_effect_claim_prevents_ledger_prepare(world, monkeypatch):
    job = await start_reminders(world)
    eng = world.engine
    world.clock.advance(days=3, minutes=1)
    await eng.run_until_quiescent()
    await approve_open(eng, job)
    entered, release = asyncio.Event(), asyncio.Event()
    handler = eng.handlers["effect.email"]
    original = handler.run

    async def pause_before_dispatch(ctx, params):
        entered.set()
        await release.wait()
        return await original(ctx, params)

    monkeypatch.setattr(handler, "run", pause_before_dispatch)
    runner = asyncio.create_task(eng.run_until_quiescent())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert statuses(world, job)["nudge_mail__i1"] == "RUNNING"
        await confirmation(world, job)
    finally:
        release.set()
        await runner
    assert world.mail_count() == 1 and (await eng.job_state(job))["status"] == "SUCCEEDED"
    assert rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", job) == [(1,)]
    assert await eng.store.read(lambda c: core.verify_resume(c, job))


async def test_confirmation_preserves_an_in_flight_send_and_stops_later_reminders(world):
    job = await start_reminders(world)
    eng = world.engine
    world.clock.advance(days=3, minutes=1)
    await eng.run_until_quiescent()
    await approve_open(eng, job)
    slow = SlowMail(world.mail)
    eng.connectors["email"] = slow
    runner = asyncio.create_task(eng.run_until_quiescent())
    try:
        await asyncio.wait_for(slow.entered.wait(), 10)
        await confirmation(world, job)
        assert statuses(world, job)["nudge_mail__i1"] == "RUNNING"
        assert statuses(world, job)["done"] == "PENDING", "completion must still wait for the in-flight send"
    finally:
        slow.release.set()
        await runner
    assert world.mail_count() == 2
    assert statuses(world, job)["nudge_mail__i1"] == "SUCCEEDED"
    assert statuses(world, job)["nudge_mail__i2"] == "SKIPPED"
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"
    eng = await world.restart()
    await eng.run_until_quiescent()
    assert world.mail_count() == 2 and await eng.store.read(lambda c: core.verify_resume(c, job))


@pytest.mark.parametrize("mutation", ["missing", "timer", "not_entry", "parallel"])
def test_until_event_rejects_unsafe_loop_shapes(mutation):
    parsed = reminder_ir()
    loop = next(n for n in parsed["nodes"] if n["type"] == "loop")
    body = loop["params"]["body"]
    if mutation == "missing":
        loop["params"]["until_event"] = "absent"
    elif mutation == "timer":
        body[0]["type"] = "wait.timer"
    elif mutation == "not_entry":
        body[0]["after"] = ["approve_nudge"]
    else:
        body[1]["after"] = ["parties"]
    plan, errors = finalize(parsed, goal_text=scenarios.GOAL_A, goal_spec={}, catalog=ok_catalog())
    assert plan is None and any(e.startswith("V8") for e in errors), errors


async def test_unfamiliar_job_runs_waits_days_and_sends_each_effect_once_only_after_its_approval(router, world):
    eng = world.engine
    job, res = await start(world, "a_unfamiliar_job_waits_and_loop", router)
    await eng.run_until_quiescent()
    assert world.mail_count() == 0, "nothing may be sent before the first approval"
    assert [t["title"] for t in await open_tickets(eng, job)] == ["Approve go/no-go request to the Project Manager"]
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert world.mail_count() == 1 and json.loads(world.mail_rows()[0][0]) == ["pat@owner.example"]
    st = statuses(world, job)
    assert st["gap__i1"] == "WAITING" and st["email_pm"] == "SUCCEEDED"
    [(wake,)] = rows(world.tmp / "harness.db", "SELECT wake_at FROM waits WHERE node_id='gap__i1' AND status='OPEN'")
    assert wake > iso(world.clock.now())  # a durable timer, not a poll
    world.clock.advance(days=2)
    await eng.run_until_quiescent()
    assert statuses(world, job)["gap__i1"] == "WAITING" and world.mail_count() == 1
    world.clock.advance(days=1, minutes=1)
    for expected_mail in (2, 3):
        await eng.run_until_quiescent()
        [t] = await open_tickets(eng, job)
        assert "reminder" in t["title"].lower() and world.mail_count() == expected_mail - 1  # approval gates each reminder
        await approve_open(eng, job)
        await eng.run_until_quiescent()
        assert world.mail_count() == expected_mail
        world.clock.advance(days=3, minutes=1)
    await eng.run_until_quiescent()
    st = await eng.job_state(job)
    assert st["status"] == "SUCCEEDED", st["summary"]
    to = [json.loads(r[0]) for r in world.mail_rows()]
    assert to == [["pat@owner.example"], ["sam@gc.example"], ["sam@gc.example"]]  # 1 PM email + exactly 2 bounded reminders
    assert rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger WHERE status='COMMITTED'") == [(3,)]
    assert (await eng.store.read(lambda c: core.verify_resume(c, job)))  # fold(events) == projections


async def test_contradictory_specialists_open_an_evidence_conflict_ticket_and_a_rejection_sends_nothing(router, world):
    eng = world.engine
    job, res = await start(world, "c_contradiction_guarded", router)
    assert res.outcome == "PLANNED"
    await eng.run_until_quiescent()
    st = await eng.job_state(job)
    assert [t["trigger_type"] for t in st["open_hitl"]] == ["EVIDENCE_CONFLICT"], st["summary"]
    assert "need date" in st["open_hitl"][0]["question"] and "2026-12-20" in st["open_hitl"][0]["question"]
    assert statuses(world, job)["ask"] == "PENDING"  # the approval is not even reachable yet
    t = st["open_hitl"][0]
    await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="reject", resolved_by="pm")
    await eng.run_until_quiescent()
    st = await eng.job_state(job)
    assert st["status"] == "FAILED" and world.mail_count() == 0
    assert statuses(world, job)["agree"] == "FAILED" and statuses(world, job)["send"] == "PENDING"
    assert rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]


async def test_agreeing_specialists_pass_the_check_silently(router, tmp_path):
    w = World(tmp_path, data=default_data(vendor_need_date="2026-12-20"))  # the vendor agrees with the schedule
    await w.engine.start()
    try:
        job, _ = await start(w, "c_contradiction_guarded", router)
        await w.engine.run_until_quiescent()
        assert [t["title"] for t in await open_tickets(w.engine, job)] == ["Approve need-date email"]
        await approve_open(w.engine, job)
        await w.engine.run_until_quiescent()
        assert (await w.engine.job_state(job))["status"] == "SUCCEEDED" and w.mail_count() == 1
        assert rows(tmp_path / "harness.db", "SELECT COUNT(*) FROM hitl_requests WHERE trigger_type='EVIDENCE_CONFLICT'") == [(0,)]
    finally:
        await w.close()


# ================================================================================ F40/F41: structural replanning
async def plan_v2(world, router, ident):
    goal, spec, profile, evidence, _ = scenarios.SCENARIOS["d_deadline_v2"]
    res = await plan_adaptive(goal, spec, router, catalog=harness.catalog_for(profile, ident), gate=ident.gate(),
                              endpoints=world.endpoints, available_servers=SERVERS, evidence_text=evidence)
    assert res.outcome == "PLANNED", res.errors
    return res.plan


async def d_job(world, router, ident):
    return await start(world, "d_deadline_v1", router, ident)


async def revise(world, job, plan, ident, **kw):
    return await world.engine.revise_plan(job, plan, reason="PM moved the on-site date", requested_by="pm",
                                          constraint_patch=scenarios.PATCH_D, evidence_text=scenarios.EVIDENCE_D,
                                          gate=ident.gate(), endpoints=world.endpoints, **kw)


async def test_deadline_change_replans_preserving_done_work_and_invalidating_the_pending_approval(router, world):
    eng, ident = world.engine, Identity()
    job, _ = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    [old] = await open_tickets(eng, job)
    before = statuses(world, job)
    assert before["parties"] == before["need"] == "SUCCEEDED" and before["ask"] == "WAITING"
    out = await revise(world, job, await plan_v2(world, router, ident), ident)
    assert out["changed"] and out["plan_version"] == 2
    assert out["preserved"] == ["need", "parties"]  # completed reads survive untouched
    assert set(out["superseded"]) == {"ask", "tell", "hold", "done"}
    assert out["invalidated_approvals"] == [old["hitl_id"]]
    st = statuses(world, job)
    assert st["parties"] == st["need"] == "SUCCEEDED" and {st[n] for n in out["superseded"]} == {"SKIPPED"}
    with pytest.raises(EngineError) as e:  # the stale ticket can no longer be approved
        await eng.resolve_hitl(hitl_id=old["hitl_id"], decision_nonce=old["decision_nonce"], decision="approve", resolved_by="pm")
    assert e.value.code == "STALE_NONCE"
    await eng.run_until_quiescent()
    [new] = await open_tickets(eng, job)
    assert new["hitl_id"] != old["hitl_id"] and "2027-01-10" in new["question"]
    assert world.mail_count() == 0
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert [r[2] for r in world.mail_rows()] == ["Required on site: 2027-01-10."]  # the old date is never sent
    assert (await eng.job_state(job))["plan_version"] == 2
    assert await eng.store.read(lambda c: core.verify_resume(c, job))
    [(ev,)] = rows(world.tmp / "harness.db", "SELECT payload FROM event_log WHERE event_type='PLAN_REVISED'")
    assert json.loads(ev)["from_version"] == 1


async def test_receipt_minted_for_the_old_packet_cannot_authorize_after_a_revision(router, world):
    eng, ident = world.engine, Identity()
    job, _ = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    await approve_open(eng, job)  # APPROVED, receipt minted for the old email; the approval node has not run yet
    [(rh,)] = rows(world.tmp / "harness.db", "SELECT request_hash FROM dispatch_receipts WHERE status='ACTIVE'")
    await revise(world, job, await plan_v2(world, router, ident), ident)
    why = await eng.store.tx(lambda c: receipts.authorize(c, job_id=job, key="k", request_hash=rh, claim=True, node_id="tell"))
    assert why and "SUPERSEDED" in why
    await eng.run_until_quiescent()
    assert world.mail_count() == 0 and rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]


async def test_revision_is_refused_for_an_effect_already_sent_and_changes_nothing(router, world):
    eng, ident = world.engine, Identity()
    job, _ = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert world.mail_count() == 1
    snap = (statuses(world, job), (await eng.job_state(job))["plan_version"])
    with pytest.raises(EngineError) as e:
        await revise(world, job, await plan_v2(world, router, ident), ident)
    assert e.value.code == "CONFLICT" and "already has a PREPARED/COMMITTED ledger row" in e.value.message
    assert (statuses(world, job), (await eng.job_state(job))["plan_version"]) == snap
    assert world.mail_count() == 1


async def test_revision_rechecks_mandates_and_a_model_cannot_widen_its_authority(router, tmp_path):
    ident = Identity(allowed={"pat@owner.example"})  # the mandate covers Pat only
    w = World(tmp_path)
    await w.engine.start()
    try:
        job, res = await d_job(w, router, ident)
        assert res.outcome == "PLANNED"
        await w.engine.run_until_quiescent()
        plan = await plan_v2(w, router, ident)
        wide = json.loads(json.dumps(plan))
        [tell] = [n for n in wide["nodes"] if n["id"] == "tell"]
        tell["params"]["party_roles"] = ["Superintendent"]  # a revised plan reaching outside the mandate
        with pytest.raises(EngineError) as e:
            await w.engine.revise_plan(job, wide, reason="widen", requested_by="pm", constraint_patch=scenarios.PATCH_D,
                                       evidence_text=scenarios.EVIDENCE_D + " Also tell the Superintendent.",
                                       gate=ident.gate(), endpoints=w.endpoints)
        assert "V9" in e.value.message and "MANDATE_OUT_OF_SCOPE" in e.value.message
        assert (await w.engine.job_state(job))["plan_version"] == 1
        ident.az.revoke_mandate(ident.pm, "pAlpha", ident.mandate.mandate_id)  # revoked after planning
        with pytest.raises(EngineError) as e:
            await revise(w, job, plan, ident)
        assert "NO_MANDATE" in e.value.message and (await w.engine.job_state(job))["plan_version"] == 1
        goal, spec = scenarios.SCENARIOS["d_deadline_v1"][:2]
        res = await plan_adaptive(goal, spec, router, catalog=harness.catalog_for("pm"), gate=ident.gate(),
                                  endpoints=w.endpoints, available_servers=SERVERS)
        assert res.outcome == "CAPABILITY_GAP" and any("NO_MANDATE" in x for x in res.errors)
    finally:
        await w.close()


async def test_noop_revision_changes_nothing_and_ids_do_not_matter(router, world):
    eng, ident = world.engine, Identity()
    job, res = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    renamed = json.loads(json.dumps(res.plan).replace('"parties"', '"x_parties"').replace('"need"', '"x_need"')
                         .replace('"ask"', '"x_ask"').replace('"tell"', '"x_tell"').replace('"hold"', '"x_hold"')
                         .replace('"done"', '"x_done"'))
    out = await eng.revise_plan(job, renamed, reason="same plan, new ids", requested_by="pm", gate=ident.gate(),
                                endpoints=world.endpoints)
    assert out["changed"] is False and (await eng.job_state(job))["plan_version"] == 1


async def test_restart_mid_revised_plan_resumes_without_resending_or_losing_the_timer(router, world):
    ident = Identity()
    job, _ = await d_job(world, router, ident)
    await world.engine.run_until_quiescent()
    out = await revise(world, job, await plan_v2(world, router, ident), ident)
    hold, done = out["id_map"]["hold"], out["id_map"]["done"]  # replacements get fresh stored ids (the old rows are SKIPPED)
    eng = await world.restart()  # restart #1: right after the revision committed, before anything of v2 ran
    assert (await eng.job_state(job))["plan_version"] == 2
    await eng.run_until_quiescent()
    assert [t["title"] for t in await open_tickets(eng, job)] == ["Approve on-site date email"]
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert world.mail_count() == 1 and statuses(world, job)[hold] == "WAITING"
    [(wake,)] = rows(world.tmp / "harness.db", "SELECT wake_at FROM waits WHERE node_id=? AND status='OPEN'", hold)
    assert wake.startswith("2027-01-10")  # the timer follows the CHANGED constraint
    eng = await world.restart()  # restart #2: with the revised plan's timer open
    world.clock.advance(days=40)  # 2026-12-01 + 40d is past 2027-01-10T00:00Z
    await eng.run_until_quiescent()
    st = await eng.job_state(job)
    assert st["status"] == "SUCCEEDED" and world.mail_count() == 1, st["summary"]
    assert statuses(world, job)[done] == "SUCCEEDED"


# ================================================================================ F42: safe cancel, truthful compensation
async def test_cancelled_job_never_dispatches_and_reports_no_external_effects(router, world):
    eng, ident = world.engine, Identity()
    job, _ = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    await approve_open(eng, job)  # approved, receipt live, not yet dispatched
    out = await eng.cancel_job(job, reason="PM cancelled", requested_by="pm")
    assert out["compensation_status"] == "NO_EXTERNAL_EFFECTS" and out["standing_effects"] == []
    await eng.run_until_quiescent()
    assert world.mail_count() == 0 and (await eng.job_state(job))["status"] == "CANCELLED"
    assert not {"RUNNING", "READY"} & set(statuses(world, job).values())
    with pytest.raises(EngineError):  # a revision cannot resurrect a cancelled job
        await revise(world, job, await plan_v2(world, router, ident), ident)


class SlowMail:
    """A real SandboxMail whose act() blocks until released: an effect provably in flight when cancel arrives."""

    def __init__(self, mail):
        self.mail, self.name = mail, mail.name
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def act(self, action, args, *, idempotency_key, mode):
        self.entered.set()
        await self.release.wait()
        return await self.mail.act(action, args, idempotency_key=idempotency_key, mode=mode)

    async def lookup(self, action, *, idempotency_key):
        return await self.mail.lookup(action, idempotency_key=idempotency_key)


async def test_cancel_waits_for_an_in_flight_dispatch_and_reports_manual_compensation(router, tmp_path):
    from amber_connectors_sdk.sandbox_mail import SandboxMail
    mail = SandboxMail(tmp_path / "mail.db")
    slow = SlowMail(mail)
    w = World(tmp_path, mail=mail)
    w.connectors["email"] = slow
    await w.engine.close()
    w.engine = w._engine()
    await w.engine.start()
    try:
        ident = Identity()
        job, _ = await d_job(w, router, ident)
        await w.engine.run_until_quiescent()
        await approve_open(w.engine, job)
        runner = asyncio.create_task(w.engine.run_until_quiescent())
        await asyncio.wait_for(slow.entered.wait(), 10)
        canceller = asyncio.create_task(w.engine.cancel_job(job, reason="stop", requested_by="pm"))
        await asyncio.sleep(0.2)
        assert not canceller.done(), "cancel must wait for the in-flight effect, never race it"
        slow.release.set()
        out = await asyncio.wait_for(canceller, 10)
        await runner
        assert w.mail_count() == 1  # the in-flight effect finished consistently, exactly once
        assert out["compensation_status"] == "MANUAL_COMPENSATION_REQUIRED"
        [eff] = out["standing_effects"]
        assert eff["node_id"] == "tell" and eff["ledger_status"] == "COMMITTED" and eff["external_ref"]
        await w.engine.run_until_quiescent()
        assert w.mail_count() == 1 and (await w.engine.job_state(job))["status"] == "CANCELLED"
        assert statuses(w, job)["hold"] == "CANCELLED"  # nothing after the effect ran
    finally:
        await w.close()


async def test_compensation_status_reversed_only_when_the_ledger_says_compensated(router, world):
    eng, ident = world.engine, Identity()
    job, _ = await d_job(world, router, ident)
    await eng.run_until_quiescent()
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert world.mail_count() == 1
    c = sqlite3.connect(world.tmp / "harness.db")  # an operator already ran the retraction: the ledger records it
    c.execute("UPDATE idempotency_ledger SET status='COMPENSATED' WHERE status='COMMITTED'")
    c.commit()
    c.close()
    out = await eng.cancel_job(job, reason="done", requested_by="pm")
    assert out["compensation_status"] == "REVERSED" and len(out["reversed_effects"]) == 1 and out["standing_effects"] == []


# ================================================================================ F43-45
async def test_missing_info_invalid_answer_keeps_the_job_unplanned_with_a_gap_ticket(router, world):
    eng = world.engine
    job, res = await start(world, "m_missing_info", router)
    assert res.outcome == "MISSING_INFO" and res.plan is None and res.missing_fields == ["required_on_site_date"]
    st = await eng.job_state(job)
    [t] = st["open_hitl"]
    assert t["trigger_type"] == "MISSING_DATA" and "MISSING_INFO" in t["title"] and st["node_counts"] == {}
    bad = await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="edit",
                                 constraint_patch={"required_on_site_date": "someday"}, resolved_by="pm")
    assert bad["job_id"] == job and (await eng.job_state(job))["node_counts"] == {}  # invalid answer: still no plan
    [gap] = await open_tickets(eng, job)
    assert "CAPABILITY_GAP" in gap["title"]


async def test_missing_info_answer_starts_the_stored_plan_on_the_original_job_id(router, world):
    eng = world.engine
    job, _ = await start(world, "m_missing_info", router)
    [t] = await open_tickets(eng, job)
    out = await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="edit",
                                 constraint_patch={"required_on_site_date": "2026-12-05"}, resolved_by="pm")
    assert out["job_id"] == job
    st = await eng.job_state(job)
    assert st["node_counts"] and st["plan_version"] == 1
    assert rows(world.tmp / "harness.db", "SELECT COUNT(*) FROM jobs") == [(1,)]
    await eng.run_until_quiescent()
    world.clock.advance(days=5)
    await eng.run_until_quiescent()
    assert len(await open_tickets(eng, job)) == 1 and world.mail_count() == 0
    await approve_open(eng, job)
    await eng.run_until_quiescent()
    assert (await eng.job_state(job))["status"] == "SUCCEEDED" and world.mail_count() == 1


class _NoRead:
    def permits(self, side_effect):
        return False


async def test_context_discovery_is_scoped_to_tenant_and_project_and_needs_read_permission(world):
    from amber_harness.planner.discovery import ContextItem
    eng = world.engine
    for name, tenant, project, text in (
            ("spec-switchgear.txt", "tA", "pAlpha", "Switchgear submittal review for Alpha"),
            ("spec-other-project.txt", "tA", "pBeta", "Switchgear submittal for Beta"),
            ("spec-other-tenant.txt", "tB", "pAlpha", "Switchgear submittal for another tenant"),
            ("no-binding.txt", "tA", None, "Switchgear notes with no project binding")):
        j, _ = await eng.create_job(goal_text="g", client_request_id=f"d-{name}-1",
                                    goal_spec={"job_type": "generic", "objective": "x"}, tenant_id=tenant)
        await eng.submit_external_event(event_kind="doc", dedupe_key=name, payload={}, job_id=j, artifacts=[
            {"logical_name": name, "content": text, "mime_type": "text/plain", "kind": "SOURCE_SPEC",
             "meta": {"project_id": project} if project else {}}])
    scope = Scope("tA", "pAlpha")
    docs = ArtifactContextSource(eng.store, scope)
    pack = await discover_context(scope, "switchgear submittal review", [docs], gate=Identity().gate())
    assert [i.ref for i in pack.items] == ["spec-switchgear.txt"] and pack.dropped_out_of_scope == 0
    assert (await discover_context(Scope("tA", "pBeta"), "switchgear submittal", [docs])).items == []  # bound source
    assert (await discover_context(scope, "switchgear", [docs], gate=_NoRead())).refused

    class Leaky:  # a buggy source that returns other-tenant rows: the pack still drops them
        name = "leaky"

        async def search(self, scope, terms):
            return [ContextItem("erp", "x", "switchgear", "switchgear", "tB", "pAlpha"),
                    ContextItem("erp", "y", "switchgear", "switchgear", "tA", "pAlpha")]
    pack = await discover_context(scope, "switchgear", [Leaky()])
    assert [i.ref for i in pack.items] == ["y"] and pack.dropped_out_of_scope == 1
    erp = ToolContextSource("erp", world.endpoints["mcp-erp"], "mcp-erp", "list_project_parties", {}, CapabilityCatalog(SERVERS),
                            scope, lambda r: [(p["email"], p["role"], p["name"]) for p in r["parties"]])
    got = await discover_context(scope, "project manager pat", [erp])
    assert [i.ref for i in got.items] == ["pat@owner.example"]
    locked = ToolContextSource("erp", world.endpoints["mcp-erp"], "mcp-erp", "void_po", {}, CapabilityCatalog(SERVERS), scope,
                               lambda r: [])
    assert (await locked.search(scope, ["x"])) == []  # a commit tool is not a context source


# ================================================================================ F46: the frozen held-out suite
def test_held_out_suite_is_frozen(tmp_path):
    assert harness.frozen_problems() == [], "held-out scenarios / replay answers changed; re-freeze is an owner action"
    keys = {n: harness.key_for(n, Identity()) for n in scenarios.SCENARIOS}
    replay = harness.stage_frozen_replay(tmp_path / "replay")
    assert all((replay / f"{k}.json").is_file() for k in keys.values()), "a replay fixture is missing"
    assert {json.loads(p.read_text())["scenario"] for p in harness.REPLAY_DIR.glob("*.json")} == set(keys)
    assert len(set(keys.values())) == len(keys)


@pytest.mark.live
async def test_live_held_out_run():
    """OWNER GATE (never run in CI, excluded by -m 'not live'): the real model plans each frozen goal; outcomes and cost
    are recorded to var/held_out_live.json by ``harness.run_live``."""
    out = await harness.run_live()
    assert set(out) == set(scenarios.SCENARIOS)
