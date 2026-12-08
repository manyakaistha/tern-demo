"""Slice 2 engine behaviour: HITL lifecycle, early cutoff, irreversible effects, retries, timers,
telemetry cost, single-owner store. Real SQLite files and a real sandbox mail.db; no mocks."""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path
from collections import Counter

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import core
from amber_harness.clock import SimClock, SystemClock
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.events import fold, projection_snapshot, state_hash
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore, StoreLocked
from amber_harness.telemetry import Pricing

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
from gate_helpers import approve_effects, email_effect  # noqa: E402


class Length:
    """Output depends only on the artifact's byte length (lets a revision leave the output unchanged)."""

    node_type, version, side_effecting = "test.length", "0", False

    async def run(self, ctx, params):
        a = await ctx.read_artifact(params["logical_name"])
        return {"len": len(a.data)}


class Usage:
    """Records an LLM span with fixed usage (no API call) to exercise cost accounting."""

    node_type, version, side_effecting = "test.usage", "0", False

    async def run(self, ctx, params):
        async with ctx.engine.spans.span(ctx.job_id, "LLM", "anthropic.messages", node_id=ctx.node_id,
                                         parent_span_id=ctx.span.span_id) as sp:
            sp.add_llm_usage(ctx.engine.pricing, "claude-sonnet-5-5", input_tokens=1000, output_tokens=500,
                             cache_read_tokens=2000)
        return {"ok": True}


HANDLERS = {**BUILTIN_HANDLERS, "test.length": Length(), "test.usage": Usage()}


@pytest.fixture
async def env(tmp_path):
    mail = SandboxMail(tmp_path / "mail.db")
    clock = SimClock()
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=HANDLERS, connectors={"email": mail}, clock=clock,
                 retry_base_seconds=0.01)
    await eng.start()
    yield eng, mail, clock, tmp_path
    await eng.close()
    mail.close()


async def new_job(eng, plan, crid="req-engine-0001", **gs):
    job_id, created = await eng.create_job(goal_text="engine behaviour test job", client_request_id=crid,
                                           goal_spec={"job_type": "generic", "objective": "t", **gs})
    assert created
    await eng.submit_plan(job_id, plan)
    return job_id


def db(tmp):
    return sqlite3.connect(tmp / "harness.db")


def starts(tmp):
    return Counter(r[0] for r in db(tmp).execute("SELECT node_id FROM event_log WHERE event_type='NODE_STARTED'"))


def art(name, text):
    return {"logical_name": name, "content": text}


def assert_fold_matches(tmp, job_id):
    c = db(tmp)
    ev = list(c.execute("SELECT seq, payload FROM event_log WHERE job_id=? ORDER BY seq", (job_id,)))
    assert state_hash(fold(ev)) == state_hash(projection_snapshot(c, job_id))


@pytest.mark.anyio
@pytest.mark.parametrize("current_rev,incoming_rev,current_date,incoming_date,mime_type,reason", [
    ("B", "A", "2026-12-14", "2026-12-15", "application/json", "older_revision"),
    ("B", "B", "2026-12-14", "2026-12-07", "application/json", "older_quote_date"),
    ("B", "C", "2026-12-14", "2026-12-07", "message/rfc822", "older_quote_date"),
    ("B", "C", "2026-12-14", "2026-12-07", "application/pdf", "older_quote_date"),
    ("10", "2", "2026-12-14", "2026-12-15", "application/json", "older_revision"),
])
async def test_stale_quote_source_never_invalidates_current_evidence(
        env, current_rev, incoming_rev, current_date, incoming_date, mime_type, reason):
    eng, _, _, tmp = env
    job = await new_job(eng, {"nodes": [
        {"id": "quote", "type": "artifact.read", "params": {"logical_name": "quote:V-B"}},
        {"id": "award", "type": "hitl.approval", "params": {"title": "Award"}},
    ], "edges": [["quote", "award"]]})

    async def arrive(rev, own_date, key):
        if mime_type == "message/rfc822":
            day = "Mon, 14 Dec 2026" if own_date == "2026-12-14" else "Mon, 07 Dec 2026"
            content, meta = f"Date: {day} 09:00:00 +0000\r\n\r\nQuote {rev}", {}
        elif mime_type == "application/json":
            content, meta = json.dumps({"quote_date": own_date, "rev": rev}), {}
        else:
            content, meta = f"Quote {rev} dated {own_date}", {"quote_date": own_date}
        return await eng.submit_external_event(
            job_id=job, event_kind="vendor_email", dedupe_key=key, payload={"vendor_id": "V-B"},
            artifacts=[{"logical_name": "quote:V-B", "content": content, "revision": rev,
                        "mime_type": mime_type, "meta": meta}])

    await arrive(current_rev, current_date, "current")
    await eng.run_until_quiescent()
    [award] = (await eng.job_state(job))["open_hitl"]
    before = starts(tmp)
    result = await arrive(incoming_rev, incoming_date, "delayed")
    assert result["duplicate"] is False
    assert result["invalidated_nodes"] == result["superseded_artifacts"] == []
    await eng.run_until_quiescent()
    assert starts(tmp) == before
    state = await eng.job_state(job)
    assert state["open_hitl"] == [award]
    assert state["status"] == "WAITING_HUMAN"
    current = await eng.store.read(lambda c: core.latest_artifact(c, job, "quote:V-B"))
    assert current["revision"] == current_rev
    assert json.loads(current["meta"])["quote_date"] == current_date
    [audit] = [json.loads(p) for (p,) in db(tmp).execute(
        "SELECT payload FROM event_log WHERE job_id=? AND event_type='ARTIFACT_INGESTED'"
        " AND json_extract(payload, '$.status')='STALE'", (job,))]
    assert reason in audit["reasons"]
    assert eng.store.blobs.get(audit["artifact_id"])
    assert audit["current_artifact_id"] == current["row_id"]
    assert_fold_matches(tmp, job)


@pytest.mark.anyio
async def test_stale_descendants_wait_for_approval_but_runnable_work_stays_active(env):
    eng, _, _, tmp = env
    job = await new_job(eng, {"nodes": [
        {"id": "read", "type": "derive", "params": {"artifacts": ["budget"]}},
        {"id": "gate", "type": "hitl.approval", "params": {"title": "Approve budget"}},
        {"id": "child", "type": "derive"}, {"id": "grandchild", "type": "derive"},
    ], "edges": [["read", "gate"], ["gate", "child"], ["child", "grandchild"]]})

    async def approve():
        [ticket] = (await eng.job_state(job))["open_hitl"]
        await eng.resolve_hitl(hitl_id=ticket["hitl_id"], decision_nonce=ticket["decision_nonce"],
                               decision="approve", resolved_by="pm")

    await eng.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key="budget:1",
                                    payload={}, artifacts=[art("budget", "100")])
    await eng.run_until_quiescent()
    await approve()
    await eng.run_until_quiescent()
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"
    await eng.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key="budget:2",
                                    payload={}, artifacts=[art("budget", "110")])
    assert await eng.store.read(lambda c: projection_snapshot(c, job)["job"]["status"]) == "RUNNING"
    await eng.run_until_quiescent()
    assert dict(db(tmp).execute("SELECT node_id,status FROM dag_nodes WHERE job_id=?", (job,))) == {
        "read": "SUCCEEDED", "gate": "WAITING", "child": "STALE", "grandchild": "STALE",
    }
    assert (await eng.job_state(job))["status"] == "WAITING_HUMAN"
    assert_fold_matches(tmp, job)
    await approve()
    assert (await eng.job_state(job))["status"] == "RUNNING"
    await eng.run_until_quiescent()
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"
    assert_fold_matches(tmp, job)


# --------------------------------------------------------------------------- HITL lifecycle
@pytest.mark.anyio
async def test_hitl_approve_reject_conflict_and_job_status(env):
    eng, _, _, tmp = env
    plan = {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {"title": "gate"}},
                      {"id": "after", "type": "derive"}], "edges": [["gate", "after"]]}
    j1 = await new_job(eng, plan, "req-hitl-approve")
    await eng.run_until_quiescent()
    st = await eng.job_state(j1)
    assert st["status"] == "WAITING_HUMAN" and len(st["open_hitl"]) == 1
    t = st["open_hitl"][0]
    with pytest.raises(EngineError) as e:
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce="0" * 32, decision="approve", resolved_by="pm")
    assert e.value.code == "STALE_NONCE"
    r = await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve", resolved_by="pm")
    assert r["status"] == "APPROVED" and r["resumed_nodes"] == ["gate"]
    with pytest.raises(EngineError) as e:
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve", resolved_by="pm")
    assert e.value.code == "CONFLICT"
    await eng.run_until_quiescent()
    assert (await eng.job_state(j1))["status"] == "SUCCEEDED"

    j2 = await new_job(eng, plan, "req-hitl-reject")
    await eng.run_until_quiescent()
    t = (await eng.job_state(j2))["open_hitl"][0]
    await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="reject", resolved_by="pm")
    await eng.run_until_quiescent()
    st = await eng.job_state(j2)
    assert st["status"] == "FAILED" and st["node_counts"] == {"FAILED": 1, "PENDING": 1}
    assert starts(tmp)["after"] == 1  # only j1's run; the rejected job never ran 'after'
    assert_fold_matches(tmp, j1)
    assert_fold_matches(tmp, j2)


@pytest.mark.anyio
async def test_hitl_edit_constraint_patch_invalidates_only_constraint_readers(env):
    eng, _, _, tmp = env
    plan = {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {"title": "gate"}},
                      {"id": "uses_date", "type": "derive", "params": {"constraints": ["required_on_site_date"]}},
                      {"id": "ignores_date", "type": "derive"},
                      {"id": "gate2", "type": "hitl.approval", "params": {"title": "gate2"}}],
            "edges": [["uses_date", "gate"], ["ignores_date", "gate"], ["gate", "gate2"]]}
    j = await new_job(eng, plan, required_on_site_date="2027-12-01")
    await eng.run_until_quiescent()
    t = (await eng.job_state(j))["open_hitl"][0]
    r = await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="edit",
                               constraint_patch={"required_on_site_date": "2027-11-15"}, resolved_by="pm")
    assert r["status"] == "EDITED" and r["invalidated_nodes"] == ["uses_date"]
    await eng.run_until_quiescent()
    s = starts(tmp)
    assert s["uses_date"] == 2 and s["ignores_date"] == 1


# --------------------------------------------------------------------------- invalidation details
@pytest.mark.anyio
async def test_early_cutoff_unchanged_output_does_not_rerun_children(env):
    eng, _, _, tmp = env
    plan = {"nodes": [{"id": "wait_doc", "type": "wait.event", "params": {"where": {"kind": "doc"}}},
                      {"id": "measure", "type": "test.length", "params": {"logical_name": "doc"}},
                      {"id": "child", "type": "derive"}, {"id": "grandchild", "type": "derive"}],
            "edges": [["wait_doc", "measure"], ["measure", "child"], ["child", "grandchild"]]}
    j = await new_job(eng, plan)
    await eng.run_until_quiescent()
    await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="doc:1",
                                    payload={"kind": "doc"}, artifacts=[art("doc", "AAAA")])
    await eng.run_until_quiescent()
    assert (await eng.job_state(j))["status"] == "SUCCEEDED"
    r = await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="doc:2",
                                        payload={"kind": "doc-rev"}, artifacts=[art("doc", "BBBB")])  # same length
    assert sorted(r["invalidated_nodes"]) == ["child", "grandchild", "measure"]
    await eng.run_until_quiescent()
    s = starts(tmp)
    assert s["measure"] == 2 and s["child"] == 1 and s["grandchild"] == 1  # early cutoff
    assert (await eng.job_state(j))["status"] == "SUCCEEDED"
    assert_fold_matches(tmp, j)


@pytest.mark.anyio
async def test_committed_side_effect_is_never_resent_on_revision(env):
    eng, _, _, tmp = env
    plan = {"nodes": [{"id": "wait_doc", "type": "wait.event", "params": {"where": {"kind": "doc"}}},
                      {"id": "read", "type": "artifact.read", "params": {"logical_name": "doc"}},
                      {"id": "notice", "type": "email.send",
                       "params": {"to_addrs": ["v@x.example"], "subject": "award notice"}}],
            "edges": [["wait_doc", "read"], ["read", "notice"]]}
    j = await new_job(eng, plan)
    await approve_effects(eng, j, [email_effect(["v@x.example"], "award notice", "")], for_node="notice")  # R-28: sends need an approved packet
    await eng.run_until_quiescent()
    await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d1", payload={"kind": "doc"},
                                    artifacts=[art("doc", "rev A")])
    await eng.run_until_quiescent()
    r = await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d2",
                                        payload={"kind": "x"}, artifacts=[art("doc", "rev B")])
    assert r["_invalidation"]["irreversible"] == ["notice"] and "notice" not in r["invalidated_nodes"]
    await eng.run_until_quiescent()
    st = await eng.job_state(j)
    assert [t["trigger_type"] for t in st["open_hitl"]] == ["IRREVERSIBLE_ACTION"]
    m = sqlite3.connect(tmp / "mail.db")
    assert m.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 1
    assert starts(tmp)["notice"] == 1


# --------------------------------------------------------------------------- retries / timers
@pytest.mark.anyio
async def test_connector_503_retries_with_same_key_and_delivers_once(tmp_path):
    mail = SandboxMail(tmp_path / "mail.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=HANDLERS, connectors={"email": mail},
                 clock=SystemClock(), retry_base_seconds=0.01)
    await eng.start()
    try:
        mail.fail_next(1)
        j = await new_job(eng, {"nodes": [{"id": "rfq_send:V-C", "type": "email.send",
                                           "params": {"to_addrs": ["bids@v-c.example"], "subject": "RFQ"}}]})
        await approve_effects(eng, j, [email_effect(["bids@v-c.example"], "RFQ", "")], for_node="rfq_send:V-C")
        await eng.run_until_quiescent()
        assert (await eng.job_state(j))["status"] == "SUCCEEDED"
        c = db(tmp_path)
        spans = c.execute("SELECT status FROM telemetry_spans WHERE span_kind='CONNECTOR' ORDER BY started_at").fetchall()
        assert [s[0] for s in spans] == ["ERROR", "OK"]
        assert c.execute("SELECT COUNT(*) FROM idempotency_ledger").fetchone()[0] == 1
        assert sqlite3.connect(tmp_path / "mail.db").execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 1
    finally:
        await eng.close()
        mail.close()


@pytest.mark.anyio
async def test_timer_wait_times_out_on_sim_clock(env):
    eng, _, clock, tmp = env
    plan = {"nodes": [{"id": "await_bids", "type": "wait.event",
                       "params": {"where": {"kind": "quote"}, "quorum": 3, "distinct": "vendor_id",
                                  "timeout_at": "2026-12-11T17:00:00.000000Z"}},
                      {"id": "level", "type": "derive"}], "edges": [["await_bids", "level"]]}
    j = await new_job(eng, plan)
    await eng.run_until_quiescent()
    assert (await eng.job_state(j))["waiting_on"] == [{"node_id": "await_bids", "wait_kind": "QUORUM",
                                                       "wake_at": "2026-12-11T17:00:00.000000Z"}]
    clock.advance(days=9)
    await eng.run_until_quiescent()
    assert (await eng.job_state(j))["status"] == "WAITING_EXTERNAL"
    clock.advance(days=2)
    await eng.run_until_quiescent()
    assert (await eng.job_state(j))["status"] == "SUCCEEDED"
    assert db(tmp).execute("SELECT status FROM waits").fetchone() == ("TIMED_OUT",)


# --------------------------------------------------------------------------- telemetry
@pytest.mark.anyio
async def test_telemetry_spans_record_latency_tokens_and_deterministic_cost(env):
    eng, _, _, tmp = env
    j = await new_job(eng, {"nodes": [{"id": "llm_node", "type": "test.usage"}]})
    await eng.run_until_quiescent()
    c = db(tmp)
    node = c.execute("SELECT duration_ms, status FROM telemetry_spans WHERE span_kind='NODE'").fetchone()
    assert node[0] is not None and node[0] >= 0 and node[1] == "OK"
    llm = c.execute("SELECT model, input_tokens, output_tokens, cache_read_tokens, cost_usd, parent_span_id"
                    " FROM telemetry_spans WHERE span_kind='LLM'").fetchone()
    expected = Pricing.load("config/pricing.yaml").cost("claude-sonnet-5-5", input_tokens=1000, output_tokens=500,
                                                         cache_read_tokens=2000)
    assert expected == pytest.approx((1000 * 2.0 + 500 * 10.0 + 2000 * 0.10) / 1e6)
    assert llm[:4] == ("claude-sonnet-5-5", 1000, 500, 2000) and llm[4] == pytest.approx(expected) and llm[5]
    econ = (await eng.job_state(j))["economics"]
    assert econ["llm_calls"] == 1 and econ["cost_usd"] == pytest.approx(round(expected, 4))
    assert c.execute("SELECT spent_usd, llm_calls FROM jobs").fetchone() == (pytest.approx(expected), 1)


# --------------------------------------------------------------------------- single owner
@pytest.mark.anyio
async def test_store_has_exactly_one_owner_thread_and_process(tmp_path):
    s = HarnessStore(tmp_path / "h.db")
    try:
        with pytest.raises(StoreLocked):
            HarnessStore(tmp_path / "h.db")
        errs = []

        def foreign():
            try:
                s.raw_connection.execute("SELECT 1")
            except sqlite3.ProgrammingError as e:
                errs.append(e)
        th = threading.Thread(target=foreign)
        th.start()
        th.join()
        assert errs, "sqlite connection must refuse use from a foreign thread"
        assert await s.read(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0]) == "wal"
        assert await s.read(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 2  # FULL
    finally:
        s.close()
    HarnessStore(tmp_path / "h.db").close()  # lock released on close


@pytest.mark.anyio
async def test_plan_validation_rejects_cycles_and_unknown_types(env):
    eng, *_ = env
    j, _ = await eng.create_job(goal_text="bad plans are refused", client_request_id="req-bad-plan-1",
                                goal_spec={"job_type": "generic", "objective": "x"})
    with pytest.raises(ValueError):
        await eng.submit_plan(j, {"nodes": [{"id": "a", "type": "derive"}, {"id": "b", "type": "derive"}],
                                  "edges": [["a", "b"], ["b", "a"]]})
    with pytest.raises(EngineError) as e:
        await eng.submit_plan(j, {"nodes": [{"id": "a", "type": "nope"}]})
    assert e.value.code == "INVALID_INPUT"


# --------------------------------------------------------------------------- mid-run invalidation races
class SlowRead:
    """Reads an artifact, then blocks on a test-controlled gate before returning what it read."""

    node_type, version, side_effecting = "test.slow_read", "0", False

    def __init__(self):
        import asyncio
        self.entered, self.gate = asyncio.Event(), asyncio.Event()

    async def run(self, ctx, params):
        a = await ctx.read_artifact("doc")
        self.entered.set()
        await self.gate.wait()
        return {"content": a.data.decode()}


async def _blocked(slow, timeout=5):
    import asyncio
    await asyncio.wait_for(slow.entered.wait(), timeout)
    slow.entered.clear()


@pytest.mark.anyio
async def test_result_of_a_run_whose_inputs_changed_mid_flight_is_never_committed(tmp_path):
    import asyncio
    import json as _json
    slow = SlowRead()
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**HANDLERS, "test.slow_read": slow},
                 clock=SimClock())
    await eng.start()
    try:
        plan = {"nodes": [{"id": "wait_doc", "type": "wait.event", "params": {"where": {"kind": "doc"}}},
                          {"id": "reader", "type": "test.slow_read"}, {"id": "after", "type": "derive"}],
                "edges": [["wait_doc", "reader"], ["reader", "after"]]}
        j = await new_job(eng, plan)
        await eng.run_until_quiescent()

        async def output():
            ref = await eng.store.read(lambda c: c.execute(
                "SELECT output_ref FROM dag_nodes WHERE node_id='reader'").fetchone()[0])
            return _json.loads(eng.store.blobs.get(ref))["content"]

        # (a) first run: its reads are only in memory when rev B supersedes rev A
        await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d:A",
                                        payload={"kind": "doc"}, artifacts=[art("doc", "rev A")])
        run = asyncio.create_task(eng.run_until_quiescent())
        await _blocked(slow)
        r = await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d:B",
                                            payload={"kind": "x"}, artifacts=[art("doc", "rev B")])
        assert r["invalidated_nodes"] == []  # invisible to node_reads: only commit-time validation can catch it
        slow.gate.set()
        await run
        assert await output() == "rev B"
        assert starts(tmp_path)["reader"] == 2

        # (b) re-run while RUNNING with persisted reads: STALE -> READY while the old task is still alive
        slow.gate.clear()
        slow.entered.clear()
        await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d:C",
                                        payload={"kind": "x"}, artifacts=[art("doc", "rev C")])
        run = asyncio.create_task(eng.run_until_quiescent())
        await _blocked(slow)
        r = await eng.submit_external_event(job_id=j, event_kind="document_uploaded", dedupe_key="d:D",
                                            payload={"kind": "x"}, artifacts=[art("doc", "rev D")])
        assert "reader" in r["invalidated_nodes"], r["_invalidation"]
        slow.gate.set()
        await run
        assert await output() == "rev D"
        assert (await eng.job_state(j))["status"] == "SUCCEEDED"
        assert_fold_matches(tmp_path, j)
    finally:
        await eng.close()
