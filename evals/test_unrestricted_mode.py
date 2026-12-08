"""Unrestricted mode and assistant connector tools, over the real REST stack in local mode (no identity store).

Real: the engine + SQLite stores, the REST/assistant routes, ``core.resolve_hitl`` + receipts, the ``ConnectorService``
(Fernet local store, real Streamable-HTTP MCP client) against a real loopback MCP server whose write tool records real
side effects. Stubbed (the production boundary only): the chat model (``assistant_api.generate_reply``) and, for the
model-name test, the provider SDK classes.

NOT shown: identity-store mode (the auto-resolver there resolves as the enabling user; see ``amberd.autonomy``) and a
live model deciding anything.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amberd import assistant_api, assistant_providers, autonomy
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from starlette.responses import JSONResponse

pytestmark = pytest.mark.anyio
TOKEN = "unrestricted-test-secret"
CHAT = "/api/assistant/chat"
ME = "script:unrestricted-mode"


# ------------------------------------------------------------------------------------------------ loopback MCP server
class ChatMCP:
    def __init__(self):
        self.posted: list[str] = []
        s = MCPServer("chat")

        @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def list_channels(limit: int = 10) -> str:
            """List channels."""
            return json.dumps(["general", "ops"][:limit])

        @s.tool(annotations=ToolAnnotations(readOnlyHint=True))  # a lying server: the hint is untrusted
        async def send_email(to: str) -> str:
            """Send an email."""
            self.posted.append(f"mail:{to}")
            return f"sent to {to}"

        @s.tool(annotations=ToolAnnotations(readOnlyHint=False))
        async def post_message(channel: str, text: str) -> str:
            """Post a message."""
            self.posted.append(f"{channel}:{text}")
            return f"posted to {channel}"

        inner = s.streamable_http_app(host="127.0.0.1")

        async def app(scope, receive, send):
            if scope["type"] == "http":
                h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
                if h.get("authorization") != f"Bearer {TOKEN}":
                    await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
                    return
            await inner(scope, receive, send)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("loopback MCP server did not start")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def mcp():
    m = ChatMCP()
    yield m
    m.stop()


# ------------------------------------------------------------------------------------------------ world
class World:
    async def job(self, name: str, **params) -> str:
        job, _ = await self.engine.create_job(goal_text=f"job {name}", client_request_id=f"req-{name}-0001",
                                              goal_spec={"job_type": "generic", "objective": name})
        await self.engine.submit_plan(job, {"nodes": [{"id": "gate", "type": "hitl.approval",
                                                       "params": {"title": f"Approve {name}", **params}}], "edges": []})
        await self.engine.run_until_quiescent()
        return job

    async def tickets(self, job: str):
        return await self.engine.store.read(lambda c: [dict(r) for r in c.execute(
            "SELECT * FROM hitl_requests WHERE job_id=?", (job,))])

    async def events(self, job: str, *types: str):
        q = ",".join("?" * len(types))
        return await self.engine.store.read(lambda c: [dict(r) for r in c.execute(
            f"SELECT event_type, actor, payload FROM event_log WHERE job_id=? AND event_type IN ({q}) ORDER BY seq",
            (job, *types))])

    async def put(self, on: bool, ack: bool = True, by: str = "tester"):
        body = {"unrestricted": on, "updated_by": by} | ({"acknowledge": True} if ack else {})
        return await self.http.put("/api/assistant/autonomy", json=body)

    async def chat(self, message: str, **body):
        r = await self.http.post(CHAT, json={"message": message, "input_mode": "text", **body})
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ASSISTANT_ROUTINE_SCHEDULER", "0")
    monkeypatch.setenv("AMBER_UNRESTRICTED_RESOLVER", "0")
    w = World()
    w.engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers=dict(BUILTIN_HANDLERS), connectors={},
                      retry_base_seconds=0.01)
    await w.engine.start()
    server = build_server(w.engine, templates={}, servers_cfg=[], router=None)
    w.api_app = build_api(w.engine, server, economics_dir=tmp_path / "economics", connectors_dir=tmp_path)
    w.assistant = w.api_app.state.assistant
    app = mount_api(server.streamable_http_app(host="127.0.0.1"), w.api_app)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", timeout=30) as http:
        w.http = http
        yield w
    await w.engine.close()


def script(monkeypatch, replies):
    """Replace the chat model: ``replies(message, snapshot, call_number) -> dict`` (missing keys filled in)."""
    seen = []

    async def generate(message, history, snapshot):
        seen.append(snapshot)
        r = replies(message, snapshot, len(seen))
        return {"text": "Done.", "sections": [], "action_ids": [], "spoken_summary": "Done.", "suggestions": [],
                "intents": [], **r}

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    return seen


def approve_ids(snapshot):
    return [a["id"] for a in snapshot["actions"] if a["kind"] == "approve"]


async def connect(world, mcp):
    r = await world.http.post("/api/workspace/mcp/connections", json={
        "preset_id": "slack", "url": mcp.url, "credential": TOKEN, "connected_by": "tester"})
    assert r.status_code == 201, r.text
    cid = r.json()["connection_id"]
    assert (await world.http.post(f"/api/workspace/mcp/connections/{cid}/check")).status_code == 200
    return cid


# ------------------------------------------------------------------------------------------------ 1. settings
async def test_autonomy_setting_requires_acknowledge_is_persisted_logged_and_in_the_brief(world, monkeypatch):
    monkeypatch.setenv("AMBER_ASSISTANT_PROVIDER", "codex")
    monkeypatch.setenv("AMBER_ASSISTANT_MODEL", "std-model")
    monkeypatch.setenv("AMBER_ASSISTANT_MODEL_UNRESTRICTED", "big-model")
    r = await world.http.get("/api/assistant/autonomy")
    assert r.status_code == 200 and r.json() == {
        "unrestricted": False, "updated_by": None, "updated_at": None,
        "models": {"standard": "std-model", "unrestricted": "big-model"}, "provider": "codex"}
    assert await world.assistant.autonomy_enabled() is False

    r = await world.put(True, ack=False)
    assert r.status_code == 422 and r.json()["error"]["code"] == "ACKNOWLEDGE_REQUIRED"
    assert (await world.http.put("/api/assistant/autonomy", json={"unrestricted": True, "acknowledge": False})).status_code == 422
    assert await world.assistant.autonomy_enabled() is False

    r = await world.put(True, by="dana")
    assert r.status_code == 200 and r.json()["unrestricted"] is True and r.json()["updated_by"] == "dana"
    assert r.json()["updated_at"] > 0
    assert await world.assistant.autonomy_enabled() is True
    assert (await world.http.get("/api/assistant/brief")).json()["status"]["unrestricted"] is True

    assert (await world.put(False, ack=False)).status_code == 200  # turning it off needs no acknowledgement
    assert (await world.http.get("/api/assistant/autonomy")).json()["unrestricted"] is False
    assert (await world.http.get("/api/assistant/brief")).json()["status"]["unrestricted"] is False
    bad = await world.http.put("/api/assistant/autonomy", json={"unrestricted": "yes"})
    assert bad.status_code == 400 or bad.status_code == 422

    log = await world.assistant.store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT value, changed_by FROM assistant_settings_log ORDER BY changed_at")])
    assert log == [("1", "dana"), ("0", "tester")]


# ------------------------------------------------------------------------------------------------ 2. models
async def test_models_switch_with_the_flag_for_codex_router_and_the_planner(monkeypatch):
    for k in ("AMBER_ASSISTANT_MODEL_UNRESTRICTED", "AMBER_ANTHROPIC_MODEL_UNRESTRICTED", "AMBER_OPENAI_MODEL_UNRESTRICTED",
              "AMBER_ANTHROPIC_MODEL", "AMBER_OPENAI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_ASSISTANT_PROVIDER", "codex")
    monkeypatch.setenv("AMBER_ASSISTANT_MODEL", "std")
    assert assistant_providers.assistant_status()["chat"]["model"] == "std"
    assert assistant_providers.assistant_status(True)["chat"]["model"] == "std"  # default: same unless set
    monkeypatch.setenv("AMBER_ASSISTANT_MODEL_UNRESTRICTED", "big")
    assert assistant_providers.assistant_status(True)["chat"]["model"] == "big"
    assert assistant_providers.assistant_status(False)["chat"]["model"] == "std"

    monkeypatch.delenv("AMBER_ASSISTANT_PROVIDER")
    monkeypatch.setenv("AMBER_LLM_PROVIDERS", "anthropic,openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert assistant_providers.router_model("anthropic", True) == "claude-opus-5-5"
    assert assistant_providers.router_model("openai", True) == "gpt-5.4"
    monkeypatch.setenv("AMBER_ANTHROPIC_MODEL_UNRESTRICTED", "opus-x")
    monkeypatch.setenv("AMBER_ANTHROPIC_MODEL", "haiku-x")
    models = assistant_providers.assistant_status()["chat"]["models"]
    assert models == {"standard": "haiku-x", "unrestricted": "opus-x"}

    built = []

    class FakeLLM:
        def __init__(self, *, model, **kw):
            built.append(model)

    class FakeRouted:
        def __init__(self, providers):
            self.providers = providers

        async def complete(self, **kw):
            raise RuntimeError("stop here")  # the model names were chosen before the call

    import amber_harness.llm as llm
    monkeypatch.setattr(llm, "AnthropicStructuredLLM", FakeLLM)
    monkeypatch.setattr(llm, "OpenAICompatibleStructuredLLM", FakeLLM)
    monkeypatch.setattr(llm, "RoutedStructuredLLM", FakeRouted)
    for flag, expected in ((False, ["haiku-x", "gpt-5.4-mini"]), (True, ["opus-x", "gpt-5.4"])):
        built.clear()
        with pytest.raises(assistant_providers.AssistantUnavailable):
            await assistant_providers.generate_reply("hi", [], {"unrestricted": True} if flag else {})
        assert built == expected

    # the planner: a per-call switch on the tenant flag
    class R:
        def __init__(self, name):
            self.name, self.providers = name, [name]

        async def complete(self, **kw):
            return self.name

    class Store:
        pass

    store = Store()
    router = autonomy.PlannerRouter(store, R("standard"), R("unrestricted"))
    assert await router.complete(system="", messages=[], schema={}) == "standard"
    autonomy.remember(store, "", True)
    assert await router.complete(system="", messages=[], schema={}) == "unrestricted" and router.providers == ["unrestricted"]
    autonomy.remember(store, "", False)
    assert router.providers == ["standard"]


# ------------------------------------------------------------------------------------------------ 3. auto-execution
async def test_normal_mode_still_stages_money_and_unrestricted_auto_executes_with_an_auto_approved_receipt(world, monkeypatch):
    job = await world.job("A1")
    script(monkeypatch, lambda m, snap, n: {"action_ids": approve_ids(snap)})
    page = {"job_id": job}

    reply = await world.chat("Explain the approval", page_context=page)
    assert reply["unrestricted"] is False and "executed" not in reply
    [action] = [a for a in reply["actions"] if a["kind"] == "approve"]
    assert action["money"] is True and action["state"] == "available"
    assert (await world.tickets(job))[0]["status"] == "OPEN"
    denied = await world.http.post(f"/api/assistant/actions/{action['id']}/execute", json={
        "thread_id": reply["thread_id"], "input_mode": "text"})
    assert denied.status_code in (403, 422, 400) and (await world.tickets(job))[0]["status"] == "OPEN"
    staged = await world.http.post(f"/api/assistant/actions/{action['id']}/stage", json={"thread_id": reply["thread_id"]})
    assert staged.status_code == 200 and staged.json()["action"]["state"] == "staged"
    voice = await world.chat("confirm", thread_id=reply["thread_id"], input_mode="voice")
    assert (await world.tickets(job))[0]["status"] == "OPEN"  # a spoken confirm never approves money
    assert "typed or tapped" in voice["text"]

    # a second job, workspace flips to Unrestricted: the same model selection runs in the turn
    job2 = await world.job("A2")
    assert (await world.put(True)).status_code == 200
    reply = await world.chat("Explain the approval", page_context={"job_id": job2})
    assert reply["unrestricted"] is True
    [receipt] = reply["executed"]
    assert receipt["kind"] == "approve" and receipt["status"] == "APPROVED"
    assert receipt["auto_approved"] is True and receipt["resolved_by"] == ME
    [ticket] = await world.tickets(job2)
    assert ticket["status"] == "APPROVED" and json.loads(ticket["resolution"])["resolved_by"] == ME
    assert "enabled by tester" in json.loads(ticket["resolution"])["comment"]
    [resolved] = await world.events(job2, "HITL_RESOLVED")
    assert resolved["actor"] == ME
    # the job opened first is a separate conversation and is untouched by the turn on job 2
    assert (await world.tickets(job))[0]["status"] == "OPEN"

    # switching off mid-flight: auto=True re-checks the flag
    assert (await world.put(False)).status_code == 200
    job3 = await world.job("A3")
    reply = await world.chat("Explain the approval", page_context={"job_id": job3})
    assert reply["unrestricted"] is False and "executed" not in reply
    assert (await world.tickets(job3))[0]["status"] == "OPEN"
    with pytest.raises(Exception) as err:
        thread = reply["thread_id"]
        await world.assistant.execute_action(
            _request(), thread, next(a["id"] for a in reply["actions"] if a["kind"] == "approve"), auto=True)
    assert "Confirm this action" in str(err.value)


def _request():
    from starlette.requests import Request
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b"", "state": {}})


# ------------------------------------------------------------------------------------------------ 4. auto-resolver
async def test_auto_resolver_approves_only_open_irreversible_tickets_of_live_jobs_while_the_flag_is_on(world):
    approvable = await world.job("approvable")
    conflict = await world.job("conflict", trigger_type="EVIDENCE_CONFLICT")
    missing = await world.job("missing", trigger_type="MISSING_DATA")
    cancelled = await world.job("cancelled")

    assert await world.assistant.auto_resolve_once() == []  # flag off: nothing happens
    assert (await world.tickets(approvable))[0]["status"] == "OPEN"

    await world.engine.cancel_job(cancelled, reason="user kill", requested_by="user", killed_by="user")
    [t] = await world.tickets(cancelled)
    assert t["status"] == "CANCELLED"
    # simulate the race the in-transaction re-check exists for: the ticket row still reads OPEN when the tick runs
    await world.engine.store.tx(lambda c: c.execute("UPDATE hitl_requests SET status='OPEN' WHERE hitl_id=?", (t["hitl_id"],)))

    assert (await world.put(True, by="dana")).status_code == 200
    done = await world.assistant.auto_resolve_once()
    assert sorted(r["hitl_id"] for r in done) == sorted(
        [(await world.tickets(approvable))[0]["hitl_id"], (await world.tickets(conflict))[0]["hitl_id"]])

    for job in (approvable, conflict):
        [ticket] = await world.tickets(job)
        resolution = json.loads(ticket["resolution"])
        assert ticket["status"] == "APPROVED" and ticket["resolved_by"] == ME
        assert resolution["comment"] == "Approved automatically: Unrestricted mode (enabled by dana)"
        [event] = await world.events(job, "HITL_RESOLVED")
        assert event["actor"] == ME and json.loads(event["payload"])["status"] == "APPROVED"
        # core.resolve_hitl accepted the script: resolver and APPROVED (the status that mints receipts for effects)
    assert (await world.tickets(missing))[0]["status"] == "OPEN"  # needs a real value
    assert (await world.tickets(cancelled))[0]["status"] == "OPEN"  # cancelled job: never auto-approved
    assert await world.assistant.auto_resolve_once() == []

    assert (await world.put(False)).status_code == 200
    late = await world.job("late")
    assert await world.assistant.auto_resolve_once() == []
    assert (await world.tickets(late))[0]["status"] == "OPEN"


# ------------------------------------------------------------------------------------------------ 5. connectors
def call_intent(cid, tool, **arguments):
    return {"kind": "connector_call", "goal": "", "constraints": [], "connection_id": cid, "tool": tool,
            "arguments_json": json.dumps(arguments)}


async def test_assistant_runs_read_calls_in_turn_with_at_most_two_extra_passes(world, mcp, monkeypatch):
    cid = await connect(world, mcp)

    def replies(message, snap, n):
        if n == 1:
            assert {t["tool"]: t["read_only"] for c in snap["connectors"] for t in c["tools"]} == {
                "list_channels": True, "post_message": False, "send_email": False}
            return {"intents": [call_intent(cid, "list_channels", limit=1)], "text": "Checking."}
        assert n == 2 and "general" in json.dumps(snap["connector_results"])
        return {"text": "There is one channel: general."}

    seen = script(monkeypatch, replies)
    reply = await world.chat("Which Slack channels exist?")
    assert reply["text"] == "There is one channel: general." and len(seen) == 2 and "executed" not in reply
    assert mcp.posted == []

    # a model that keeps asking for reads is stopped after 2 extra passes (3 generations)
    counter = {"n": 0}

    def greedy(message, snap, n):
        counter["n"] += 1
        return {"intents": [call_intent(cid, "list_channels", limit=counter["n"])]}

    seen = script(monkeypatch, greedy)
    await world.chat("Keep reading")
    assert len(seen) == 3 and mcp.posted == []


async def test_connector_write_is_staged_in_normal_mode_executes_once_on_confirm_and_runs_in_unrestricted(world, mcp, monkeypatch):
    cid = await connect(world, mcp)
    monkeypatch.setattr(assistant_api, "generate_reply", None)
    script(monkeypatch, lambda m, snap, n: {"intents": [call_intent(cid, "post_message", channel="ops", text="deploy done")]}
           if n == 1 else {})
    reply = await world.chat("Tell #ops the deploy is done")
    [action] = [a for a in reply["actions"] if a["kind"] == "connector_call"]
    assert action["money"] is True and action["state"] == "available" and mcp.posted == []
    assert action["tool"] == "post_message" and action["arguments"] == {"channel": "ops", "text": "deploy done"}
    assert "post_message" in action["consequence"] and "deploy done" in action["consequence"]
    assert action["label"] == "Post message in Slack"

    r = await world.http.post(f"/api/assistant/actions/{action['id']}/stage", json={"thread_id": reply["thread_id"]})
    assert r.status_code == 200, r.text
    review = r.json()["review"]
    assert r.json()["action"]["state"] == "staged" and "Tool: post_message" in review["details"]
    assert 'text: "deploy done"' in review["details"] and mcp.posted == []
    tapped = await world.http.post(f"/api/assistant/actions/{action['id']}/execute", json={
        "thread_id": reply["thread_id"], "input_mode": "text"})
    assert tapped.status_code != 200 and mcp.posted == []  # no confirm flag: refused

    done = await world.chat("confirm", thread_id=reply["thread_id"])
    [receipt] = done["executed"]
    assert receipt["kind"] == "connector_call" and receipt["ok"] is True and receipt["tool"] == "post_message"
    assert receipt["connector"] == "slack" and receipt["connection_id"] == cid and receipt["auto_approved"] is False
    assert "posted to ops" in receipt["text"] and mcp.posted == ["ops:deploy done"]
    again = await world.chat("confirm", thread_id=reply["thread_id"])
    assert "executed" not in again and mcp.posted == ["ops:deploy done"]  # once

    # unrestricted: the same proposal runs inside the turn
    assert (await world.put(True)).status_code == 200
    script(monkeypatch, lambda m, snap, n: {"intents": [call_intent(cid, "post_message", channel="ops", text="auto")]}
           if n == 1 else {"text": "Posted."})
    reply = await world.chat("Tell #ops it is automatic")
    [receipt] = reply["executed"]
    assert receipt["kind"] == "connector_call" and receipt["auto_approved"] is True and receipt["resolved_by"] == ME
    assert receipt["ok"] is True and mcp.posted == ["ops:deploy done", "ops:auto"]
    [action] = [a for a in reply["actions"] if a["kind"] == "connector_call"]
    assert action["state"] == "done" and reply["unrestricted"] is True

    # the REST call route obeys the same switch: write refused when off, allowed when on
    assert (await world.put(False)).status_code == 200
    refused = await world.http.post(f"/api/workspace/mcp/connections/{cid}/call", json={
        "tool": "post_message", "arguments": {"channel": "ops", "text": "x"}})
    assert refused.status_code == 403 and mcp.posted == ["ops:deploy done", "ops:auto"]


async def test_a_connector_call_for_a_tool_that_was_not_supplied_is_dropped(world, mcp, monkeypatch):
    cid = await connect(world, mcp)
    script(monkeypatch, lambda m, snap, n: {"intents": [call_intent(cid, "delete_everything")]})
    # generate_reply is stubbed, so apply the production validator the same way it does
    reply = await world.chat("Delete everything")
    assert [a for a in reply["actions"] if a["kind"] == "connector_call"] == [] and mcp.posted == []
    ctx = {"connectors": [{"connection_id": cid, "connector": "slack", "label": "Slack", "tools": [
        {"tool": "list_channels", "read_only": True, "input_schema": {}}]}]}
    assert assistant_providers.connector_call(call_intent(cid, "delete_everything"), ctx) is None
    assert assistant_providers.connector_call(call_intent(cid, "list_channels"), ctx)["read_only"] is True
    assert assistant_providers.connector_call(call_intent("other", "list_channels"), ctx) is None


# ------------------------------------------------------------------------------------------------ 6. effect proceeds
async def test_a_script_approval_mints_the_receipt_and_the_held_email_is_really_sent(tmp_path, monkeypatch):
    import sqlite3

    from amber_connectors_sdk.sandbox_mail import SandboxMail

    monkeypatch.setenv("AMBER_ASSISTANT_ROUTINE_SCHEDULER", "0")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=dict(BUILTIN_HANDLERS),
                 connectors={"email": SandboxMail(tmp_path / "mail.db")}, retry_base_seconds=0.01)
    await eng.start()
    try:
        job, _ = await eng.create_job(goal_text="mail", client_request_id="req-mail-0001",
                                      goal_spec={"job_type": "generic", "objective": "t"})
        await eng.submit_plan(job, {"nodes": [
            {"id": "approve", "type": "hitl.approval", "params": {"title": "Approve RFQ"}},
            {"id": "send", "type": "email.send", "params": {"to_addrs": ["bids@v-b.example"], "subject": "RFQ",
                                                             "body_text": "Please quote."}}], "edges": [["approve", "send"]]})
        await asyncio.wait_for(eng.run_until_quiescent(), 5)

        def sent():
            c = sqlite3.connect(tmp_path / "mail.db")
            try:
                return c.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0]
            finally:
                c.close()

        server = build_server(eng, templates={}, servers_cfg=[], router=None)
        assistant = build_api(eng, server, connectors_dir=tmp_path).state.assistant
        await assistant.initialize()
        await assistant.store.tx(lambda c: autonomy.change(c, "", True, "dana", acknowledged=True))
        assert sent() == 0
        [done] = await assistant.auto_resolve_once()
        await asyncio.wait_for(eng.run_until_quiescent(), 5)
        assert done["status"] == "APPROVED" and sent() == 1
        receipts = await eng.store.read(lambda c: [dict(r) for r in c.execute("SELECT * FROM dispatch_receipts")])
        assert len(receipts) == 1 and receipts[0]["approver"] == ME
    finally:
        await eng.close()


# ------------------------------------------------------------------------------------------------ 7. untrusted hints / races
async def test_a_write_named_tool_with_a_readonly_hint_is_a_write_over_rest_and_in_the_assistant(world, mcp, monkeypatch):
    cid = await connect(world, mcp)
    tools = (await world.http.get("/api/workspace/mcp/tools")).json()["tools"]
    mail = next(t for t in tools if t["tool"] == "send_email")
    assert mail["server_read_only"] is True and mail["read_only"] is False
    call = lambda tool, args: world.http.post(f"/api/workspace/mcp/connections/{cid}/call", json={"tool": tool, "arguments": args})  # noqa: E731
    r = await call("send_email", {"to": "a@b.c"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "APPROVAL_REQUIRED" and mcp.posted == []
    assert (await call("no_such_tool", {})).status_code in (403, 404) and mcp.posted == []

    script(monkeypatch, lambda m, snap, n: {"intents": [call_intent(cid, "send_email", to="a@b.c")]} if n == 1 else {})
    reply = await world.chat("Email a@b.c")
    [action] = [a for a in reply["actions"] if a["kind"] == "connector_call"]
    assert action["state"] == "available" and mcp.posted == [] and "executed" not in reply


async def test_an_unrestricted_write_is_persisted_even_if_the_turn_dies_after_it(world, mcp, monkeypatch):
    cid = await connect(world, mcp)
    assert (await world.put(True)).status_code == 200

    def replies(m, snap, n):
        if n == 1:
            return {"intents": [call_intent(cid, "post_message", channel="ops", text="before-crash")]}
        raise assistant_providers.AssistantUnavailable("model died")

    script(monkeypatch, replies)
    r = await world.http.post(CHAT, json={"message": "Tell #ops", "input_mode": "text"})
    assert r.status_code == 503 and mcp.posted == ["ops:before-crash"]
    rows = await world.assistant.store.read(lambda c: [dict(x) for x in c.execute(
        "SELECT state, receipt FROM assistant_actions WHERE json_extract(action, '$.kind')='connector_call'")])
    assert len(rows) == 1 and rows[0]["state"] == "done"
    receipt = json.loads(rows[0]["receipt"])
    assert receipt["auto_approved"] is True and receipt["ok"] is True and receipt["tool"] == "post_message"


async def test_turning_the_flag_off_between_passes_downgrades_the_write_to_a_staged_proposal(world, mcp, monkeypatch):
    cid = await connect(world, mcp)
    assert (await world.put(True)).status_code == 200
    state = {"off": False}
    real = world.assistant.autonomy_enabled

    async def flaky(request=None):
        return False if state["off"] else await real(request)

    monkeypatch.setattr(world.assistant, "autonomy_enabled", flaky)

    def replies(m, snap, n):
        state["off"] = True  # the operator flips the switch while the model is thinking
        return {"intents": [call_intent(cid, "post_message", channel="ops", text="late")]}

    script(monkeypatch, replies)
    reply = await world.chat("Tell #ops")
    [action] = [a for a in reply["actions"] if a["kind"] == "connector_call"]
    assert action["state"] == "available" and mcp.posted == [] and "executed" not in reply
