"""User kill: "If you want to kill something, add the option to kill it. After you kill it, the model should stop, report
back 'Okay, this was killed by the user,' and tell the Amber agent as well that it was killed."

Real code under test: the engine, ledger, receipts, SQLite stores (and a real ``SandboxMail`` provider), a REAL amberd
subprocess with a real MCP client, and the real REST + assistant routes in-process. Stubs sit only at the production
boundary: a specialist endpoint that never answers (the network), a node handler that awaits forever (the LLM provider),
a slow mail connector (the SMTP provider) and a blocked ``generate_reply`` (the chat model). Assertions are on event_log
rows, ledger rows, mail rows and HTTP bodies.

What this does NOT show: that a live model stops mid-token (a CLI provider's subprocess reaping is covered by
test_assistant_disconnect), nor a kill across a process boundary while an effect is in flight (the SlowMail case is
in-process).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

import httpx2
import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.clock import SimClock
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import McpCall
from amber_harness.store import HarnessStore
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbound_mcp_e2e import GOAL, Amberd, call, wait_status  # noqa: E402

pytestmark = pytest.mark.anyio
KILLED = "Okay, this was killed by the user."


# ------------------------------------------------------------------------------------------------- helpers
def rows(db: Path, sql: str, *a) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def events(db: Path, job: str, *types: str) -> list[tuple]:
    q = ",".join("?" * len(types))
    return rows(db, f"SELECT seq, event_type, node_id, payload, causation_seq FROM event_log WHERE job_id=? AND event_type IN ({q})"
                    " ORDER BY seq", job, *types)


async def until(predicate, *, what: str, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (got := predicate()):
            return got
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class HungSpecialist:
    """``McpEndpoint``-shaped stand-in for a specialist whose network call never returns."""

    breaker_open = False

    def __init__(self, server: str = "mcp-erp") -> None:
        self.server, self.entered, self.cancelled, self.calls = server, asyncio.Event(), 0, 0

    async def call(self, tool, args, *, parent_span_id=None):
        self.calls += 1
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class HungLlm:
    """A node handler standing in for a model provider call that is still generating."""

    node_type, version, side_effecting = "test.llm", "0", False

    def __init__(self) -> None:
        self.entered, self.cancelled, self.runs = asyncio.Event(), 0, 0

    async def run(self, ctx, params):
        self.runs += 1
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class SlowMail:
    """A real SandboxMail whose act() blocks until released: an effect provably in flight when the kill arrives."""

    def __init__(self, mail) -> None:
        self.mail, self.name = mail, mail.name
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def act(self, action, args, *, idempotency_key, mode):
        self.entered.set()
        await self.release.wait()
        return await self.mail.act(action, args, idempotency_key=idempotency_key, mode=mode)

    async def lookup(self, action, *, idempotency_key):
        return await self.mail.lookup(action, idempotency_key=idempotency_key)


MAIL = {"to_addrs": ["bids@v-b.example"], "subject": "RFQ", "body_text": "Please quote."}
READ = {"id": "read", "type": "mcp.call", "params": {"server": "mcp-erp", "tool": "list_vendors", "args": {}}}
THINK = {"id": "think", "type": "test.llm", "params": {"label": "Draft the RFQ wording"}}
APPROVE = {"id": "approve", "type": "hitl.approval", "params": {"title": "Approve RFQ"}}
SEND = {"id": "send", "type": "email.send", "params": {**MAIL}}


def make_engine(tmp: Path, *, specialist=None, llm=None, mail=None) -> Engine:
    specialist, llm = specialist or HungSpecialist(), llm or HungLlm()
    eng = Engine(HarnessStore(tmp / "harness.db"),
                 handlers={**BUILTIN_HANDLERS, "mcp.call": McpCall({specialist.server: specialist}), "test.llm": llm},
                 connectors={"email": mail or SandboxMail(tmp / "mail.db")}, clock=SimClock(), retry_base_seconds=0.01)
    eng.test_specialist, eng.test_llm = specialist, llm
    return eng


async def open_job(eng: Engine, plan: dict, name: str) -> str:
    job, _ = await eng.create_job(goal_text=f"kill test {name}", client_request_id=f"req-kill-{name}-0001",
                                  goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_plan(job, plan)
    return job


async def approve_open(eng: Engine, job: str) -> int:
    n = 0
    for t in (await eng.job_state(job))["open_hitl"]:
        await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                               option_id="approve", resolved_by="pm")
        n += 1
    return n


# ============================================================================== 1. engine: a kill really stops work
async def test_kill_stops_a_blocked_specialist_call_and_a_blocked_model_call_and_survives_a_restart(tmp_path):
    db = tmp_path / "harness.db"
    eng = make_engine(tmp_path)
    await eng.start()
    spec, llm = eng.test_specialist, eng.test_llm
    try:
        job = await open_job(eng, {"nodes": [READ, THINK, APPROVE, SEND],
                                   "edges": [["read", "approve"], ["think", "approve"], ["approve", "send"]]}, "stop")
        runner = asyncio.create_task(eng.run_until_quiescent())
        await asyncio.wait_for(asyncio.gather(spec.entered.wait(), llm.entered.wait()), 10)
        [(started_seq,)] = rows(db, "SELECT seq FROM event_log WHERE job_id=? AND event_type='MCP_CALL_STARTED'", job)
        assert not events(db, job, "MCP_CALL_INTERRUPTED", "JOB_CANCELLED")

        t0 = time.monotonic()
        out = await asyncio.wait_for(eng.cancel_job(job, reason="changed my mind", requested_by="pm", killed_by="user",
                                                    refuse_terminal=True), 5)
        assert time.monotonic() - t0 < 2.0, "a kill must not wait for a model/specialist call to finish"
        assert out["status"] == "CANCELLED"
        await asyncio.wait_for(runner, 5)  # the engine loop drains: no node task is left running
        assert spec.cancelled == 1 and llm.cancelled == 1, "both blocked awaits were really cancelled"
        assert not eng._running

        # the log says what was interrupted, and who did it
        [(cancel_seq, _, _, payload, _)] = events(db, job, "JOB_CANCELLED")
        p = json.loads(payload)
        assert p["killed_by"] == "user" and p["reason"] == "changed my mind" and p["requested_by"] == "pm"
        assert {(i["node_id"], i["status"]) for i in p["interrupted"]} == {("read", "RUNNING"), ("think", "RUNNING")}
        assert [i["label"] for i in p["interrupted"] if i["node_id"] == "think"] == ["Draft the RFQ wording"]
        [(int_seq, _, int_node, int_payload, causation)] = events(db, job, "MCP_CALL_INTERRUPTED")
        ip = json.loads(int_payload)
        assert int_node == "read" and causation == started_seq and ip["tool"] == "list_vendors" and ip["server"] == "mcp-erp"
        assert int_seq < cancel_seq
        assert p["interrupted_mcp_calls"] == [{"node_id": "read", "server": "mcp-erp", "tool": "list_vendors",
                                               "span_id": ip["span_id"]}]
        # nothing downstream ever started and nothing was sent
        started = {n for _, _, n, _, _ in events(db, job, "NODE_STARTED")}
        assert started == {"read", "think"}, started
        assert rows(db, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", job) == [(0,)]
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        assert dict(rows(db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job)) == {
            n: "CANCELLED" for n in ("read", "think", "approve", "send")}
        before = rows(db, "SELECT COUNT(*) FROM event_log WHERE job_id=?", job)
        st = await eng.job_state(job)
        assert st["status"] == "CANCELLED" and st["summary"].startswith("Killed by the user")
    finally:
        await eng.close()

    # ---- a restart on the same database changes nothing: still dead, nothing re-runs, nothing double counted
    eng2 = make_engine(tmp_path)
    await eng2.start()
    try:
        await asyncio.wait_for(eng2.run_until_quiescent(), 5)
        assert eng2.test_specialist.calls == 0 and eng2.test_llm.runs == 0, "a killed job's work is never resumed"
        assert [e for e in events(db, job, "NODE_STARTED") if e[0] > cancel_seq] == []
        assert len(events(db, job, "MCP_CALL_INTERRUPTED")) == 1, "boot orphan scan must not double count"
        assert rows(db, "SELECT COUNT(*) FROM event_log WHERE job_id=?", job) == before
        st = await eng2.job_state(job)
        assert st["status"] == "CANCELLED" and st["summary"].startswith("Killed by the user: changed my mind")
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    finally:
        await eng2.close()


# ============================================================================== 2. engine: ledger safety is preserved
async def test_kill_waits_for_an_in_flight_effect_refuses_on_timeout_and_a_later_kill_sends_exactly_once(tmp_path):
    db = tmp_path / "harness.db"
    mail = SandboxMail(tmp_path / "mail.db")
    slow = SlowMail(mail)
    eng = make_engine(tmp_path, mail=slow)
    await eng.start()
    llm, stop = eng.test_llm, asyncio.Event()
    try:
        job = await open_job(eng, {"nodes": [THINK, APPROVE, SEND], "edges": [["approve", "send"]]}, "inflight")
        runner = asyncio.create_task(eng.run_forever(stop))  # the production loop: it also wakes on a resolved ticket
        await until(lambda: eng.test_llm.entered.is_set() and rows(db, "SELECT 1 FROM hitl_requests WHERE job_id=? AND status='OPEN'", job),
                    what="the model call and the approval ticket")
        await approve_open(eng, job)
        await asyncio.wait_for(slow.entered.wait(), 10)  # the email effect is past its receipt check, inside the provider

        # 1. the kill waits for the effect (never races it); with a short bound it is refused, nothing is cancelled
        eng.cancel_inflight_wait_seconds = 0.3
        t0 = time.monotonic()
        with pytest.raises(EngineError) as refused:
            await asyncio.wait_for(eng.cancel_job(job, reason="stop", requested_by="pm", killed_by="user", refuse_terminal=True), 10)
        assert refused.value.code == "CONFLICT" and "in flight" in refused.value.message
        assert time.monotonic() - t0 >= 0.3, "the kill waited for the in-flight dispatch before giving up"
        assert not events(db, job, "JOB_CANCELLED")
        status = (await eng.job_state(job))["status"]
        assert status != "CANCELLED"
        # the model node that the kill had stopped was handed back, not left stuck in RUNNING with a dead task
        assert any("released_after_refused_cancel" in e[3] and e[2] == "think" for e in events(db, job, "NODE_READY"))
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)], "the effect is still held in the provider"
        assert dict(rows(db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job))["send"] == "RUNNING"

        # 2. the provider finishes: exactly one mail, ledger COMMITTED
        slow.release.set()
        await until(lambda: rows(db, "SELECT 1 FROM dag_nodes WHERE job_id=? AND node_id='send' AND status='SUCCEEDED'", job),
                    what="the send node to finish")
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
        assert rows(db, "SELECT status FROM idempotency_ledger WHERE job_id=?", job) == [("COMMITTED",)]

        # 3. a later kill (the model node is running again) succeeds and does not send anything again
        await until(lambda: llm.runs >= 2, what="the released model node to run again")
        out = await asyncio.wait_for(eng.cancel_job(job, reason="stop", requested_by="pm", killed_by="user", refuse_terminal=True), 5)
        assert out["status"] == "CANCELLED"
        stop.set()
        await asyncio.wait_for(runner, 5)
        [(_, _, _, payload, _)] = events(db, job, "JOB_CANCELLED")
        p = json.loads(payload)
        assert p["killed_by"] == "user" and [i["node_id"] for i in p["interrupted"]] == ["think"]
        assert [e["node_id"] for e in p["standing_effects"]] == ["send"]  # the sent mail is reported, never un-sent
        assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(1,)]
        assert rows(db, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", job) == [(1,)]
    finally:
        stop.set()
        slow.release.set()
        await eng.close()
        mail.close()


# ============================================================================== 3. engine: nothing to kill
@pytest.mark.parametrize("terminal", ["SUCCEEDED", "CANCELLED"])
async def test_refuse_terminal_raises_already_terminal_and_writes_nothing(tmp_path, terminal):
    db = tmp_path / "harness.db"
    eng = make_engine(tmp_path)
    await eng.start()
    try:
        job = await open_job(eng, {"nodes": [{"id": "d", "type": "derive"}], "edges": []}, terminal.lower())
        if terminal == "SUCCEEDED":
            await asyncio.wait_for(eng.run_until_quiescent(), 5)
        else:
            await eng.cancel_job(job, reason="first", requested_by="pm")
        assert (await eng.job_state(job))["status"] == terminal
        before = (rows(db, "SELECT COUNT(*) FROM event_log"), rows(db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job),
                  rows(db, "SELECT status FROM jobs WHERE job_id=?", job))
        with pytest.raises(EngineError) as e:
            await eng.cancel_job(job, reason="too late", requested_by="pm", killed_by="user", refuse_terminal=True)
        assert e.value.code == "CONFLICT" and f"already_terminal: {terminal}" in e.value.message
        assert (rows(db, "SELECT COUNT(*) FROM event_log"), rows(db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job),
                rows(db, "SELECT status FROM jobs WHERE job_id=?", job)) == before
        assert (await eng.job_state(job))["status"] == terminal
        if terminal == "SUCCEEDED":
            assert not events(db, job, "JOB_CANCELLED")
        else:
            assert "killed_by" not in json.loads(events(db, job, "JOB_CANCELLED")[0][3])  # the first cancel was not a user kill
            assert not (await eng.job_state(job))["summary"].startswith("Killed by the user")
    finally:
        await eng.close()


# ============================================================================== 4. REST + MCP against a real amberd
async def test_rest_kill_against_a_real_amberd_reports_over_rest_mcp_subscription_and_conversation(tmp_path):
    d = Amberd(tmp_path)
    d.start()
    api = f"http://127.0.0.1:{d.port}/api"
    db = tmp_path / "harness.db"
    try:
        async with Client(d.url) as c, httpx2.AsyncClient(base_url=api, timeout=30) as http:
            job = (await call(c, "create_procurement_job", {**GOAL, "client_request_id": "amber-req-kill-0001"}))["result"]["job_id"]
            st = await wait_status(c, job, "WAITING_HUMAN")
            [ticket] = st["open_hitl"]
            await call(c, "resolve_hitl_approval", {"hitl_id": ticket["hitl_id"], "decision_nonce": ticket["decision_nonce"],
                                                    "decision": "approve", "resolved_by": "pm@alpha"})
            st = await wait_status(c, job, "WAITING_EXTERNAL")
            assert st["waiting_on"] == [{"node_id": "await_quotes", "wait_kind": "QUORUM"}]
            sent = rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages")
            assert sent == [(3,)]  # the three RFQs really went out before the kill

            assert (await http.get("/assistant/threads")).json() == []  # no conversation exists yet

            async with c.listen(resource_subscriptions=[f"amber://jobs/{job}"]) as sub:
                r = await http.post(f"/jobs/{job}/kill", json={"reason": "changed my mind"})
                assert r.status_code == 200, r.text
                body = r.json()
                assert set(body) == {"job_id", "status", "killed_by", "reason", "cancelled_at", "interrupted", "warnings"}
                assert (body["job_id"], body["status"], body["killed_by"], body["reason"]) == (job, "CANCELLED", "user", "changed my mind")
                assert body["cancelled_at"] and body["interrupted"] and all(set(i) == {"node_id", "label"} for i in body["interrupted"])
                assert [i["node_id"] for i in body["interrupted"]] == ["await_quotes"]
                assert {"KILLED_BY_USER", "INTERRUPTED"} <= {w["code"] for w in body["warnings"]}
                assert all(set(w) == {"code", "message"} for w in body["warnings"])
                # the Amber agent (an MCP subscriber) is told
                ev = await asyncio.wait_for(sub.__anext__(), 5)
                assert getattr(ev, "uri", None) == f"amber://jobs/{job}", ev

            # ... and the agent that asks gets the truth in the frozen get_job_state shape
            env = await call(c, "get_job_state", {"job_id": job})
            assert env["result"]["status"] == "CANCELLED" and env["result"]["summary"].startswith("Killed by the user: changed my mind")
            assert "KILLED_BY_USER" in {w["code"] for w in env["warnings"]}
            await wait_status(c, job, "CANCELLED")

            # event log: exactly one JOB_CANCELLED, with killed_by
            [(_, _, _, payload, _)] = events(db, job, "JOB_CANCELLED")
            p = json.loads(payload)
            assert p["killed_by"] == "user" and p["reason"] == "changed my mind" and [i["node_id"] for i in p["interrupted"]] == ["await_quotes"]
            assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == sent, "a kill sends nothing"

            # second kill and unknown job
            again = await http.post(f"/jobs/{job}/kill", json={"reason": "again"})
            assert again.status_code == 409 and again.json() == {"error": "already_terminal", "status": "CANCELLED"}
            missing = await http.post("/jobs/job_" + "0" * 26 + "/kill", json={})
            assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"
            assert len(events(db, job, "JOB_CANCELLED")) == 1

            # the conversation says so: no prior thread -> a new one with the report
            threads = (await http.get("/assistant/threads")).json()
            assert len(threads) == 1
            detail = (await http.get(f"/assistant/threads/{threads[0]['id']}")).json()
            [msg] = [m for m in detail["messages"] if m["role"] == "assistant"]
            assert msg["content"].startswith(KILLED) and "“" in msg["content"] and job not in msg["content"]  # plain title, no raw id
            reply = msg["reply"]
            assert reply["outcome"]["kind"] == "killed" and reply["kill"]["job_id"] == job and reply["kill"]["killed_by"] == "user"
            assert [s["heading"] for s in reply["sections"][:3]] == ["Interrupted", "Already done", "Left as drafts"]
            assert reply["kill"]["event_seq"] == events(db, job, "JOB_CANCELLED")[0][0]
            assert "changed my mind" in msg["content"]
    finally:
        d.stop()


# ============================================================================== 5. conversation abort
async def test_kill_aborts_an_in_flight_chat_turn_about_the_job_and_posts_the_report(tmp_path, monkeypatch):
    from amberd import assistant_api
    from amberd.rest import build_api, mount_api
    from amberd.server import build_server

    monkeypatch.setenv("AMBER_ASSISTANT_ROUTINE_SCHEDULER", "0")
    entered, state = asyncio.Event(), {"cancelled": 0}

    async def generate(message, history, snapshot):  # the chat model, mid-generation
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            state["cancelled"] += 1
            raise

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    eng = make_engine(tmp_path)
    await eng.start()
    try:
        job = await open_job(eng, {"nodes": [APPROVE, SEND], "edges": [["approve", "send"]]}, "chat")
        await asyncio.wait_for(eng.run_until_quiescent(), 5)
        assert (await eng.job_state(job))["status"] == "WAITING_HUMAN"
        server = build_server(eng, templates={}, servers_cfg=[], router=None)
        app = mount_api(server.streamable_http_app(host="127.0.0.1"), build_api(eng, server))
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", timeout=20) as http:
            chat = asyncio.create_task(http.post("/api/assistant/chat", json={
                "message": "What is happening with this job?", "input_mode": "text", "page_context": {"job_id": job}}))
            await asyncio.wait_for(entered.wait(), 10)
            assert not chat.done()

            t0 = time.monotonic()
            killed = await http.post(f"/api/jobs/{job}/kill", json={"reason": "wrong vendor list"})
            assert killed.status_code == 200, killed.text
            assert killed.json()["killed_by"] == "user" and killed.json()["interrupted"][0]["node_id"] == "approve"
            r = await asyncio.wait_for(chat, 5)
            assert time.monotonic() - t0 < 5
            assert r.status_code == 409 and r.json()["error"]["code"] == "JOB_KILLED", r.text
            assert state["cancelled"] == 1, "the model generation itself was cancelled"

            threads = (await http.get("/api/assistant/threads")).json()
            assert len(threads) == 1
            msgs = (await http.get(f"/api/assistant/threads/{threads[0]['id']}")).json()["messages"]
            assistant = [m for m in msgs if m["role"] == "assistant"]
            assert len(assistant) == 1 and assistant[0]["content"].startswith(KILLED)
            assert assistant[0]["reply"]["outcome"]["kind"] == "killed"
            assert "wrong vendor list" in assistant[0]["content"]
            # the approval ticket the kill closed can no longer be used to send mail
            assert rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
            assert (await eng.job_state(job))["status"] == "CANCELLED"
    finally:
        await eng.close()


# ============================================================================== 6. report routing into existing threads
async def test_kill_report_goes_to_the_jobs_own_thread_once_and_only_to_users_who_can_see_the_job(tmp_path):
    from amberd import assistant_store as adb
    from amberd.kill import post_report

    db = tmp_path / "harness.db"
    eng = make_engine(tmp_path)
    await eng.start()
    try:
        job = await open_job(eng, {"nodes": [{"id": "d", "type": "derive"}], "edges": []}, "routing")
        await eng.cancel_job(job, reason="not needed", requested_by="pm", killed_by="user")
        owner = ("legacy", "legacy_static")

        def seed(c):
            adb.install(c)
            c.execute("INSERT INTO assistant_threads VALUES (?,?,?,?,?,?,?)",
                      ("t_job", *owner, "About the job", "2026-01-01T00:00:00+00:00", None, "p"))
            c.execute("INSERT INTO assistant_messages VALUES (?,?,?,?,?,?,?,?,?)",
                      ("m1", "t_job", "user", "how is it going", "text", "2026-01-01T00:00:00+00:00",
                       json.dumps({"job_id": job}), "[]", None))
            c.execute("INSERT INTO assistant_threads VALUES (?,?,?,?,?,?,?)",  # newer, unrelated: must not get it
                      ("t_other", *owner, "Other", "2026-06-01T00:00:00+00:00", None, "p"))
        await eng.store.tx(seed)
        assert await eng.store.tx(lambda c: post_report(c, owner, job)) == ["t_job"]
        assert await eng.store.tx(lambda c: post_report(c, owner, job)) == ["t_job"]  # a repeat never posts twice
        got = rows(db, "SELECT thread_id, content, jobs FROM assistant_messages WHERE role='assistant'")
        assert len(got) == 1 and got[0][0] == "t_job" and got[0][1].startswith(KILLED) and json.loads(got[0][2]) == [job]
        # the stored message is tagged with the job, so a user who cannot see the job does not see the report
        hidden = await eng.store.read(lambda c: adb.messages(c, owner, "t_job", visible=set()))
        shown = await eng.store.read(lambda c: adb.messages(c, owner, "t_job", visible={job}))
        assert [m["role"] for m in hidden] == ["user"] and [m["role"] for m in shown] == ["user", "assistant"]
        assert shown[1]["reply"]["outcome"]["kind"] == "killed" and "not needed" in shown[1]["content"]
    finally:
        await eng.close()
