"""``/api/activity`` over a REAL engine, store and uvicorn app: nested steps, live in-flight state, SSE, scoping, cancel.

The tool call goes through the real ``amber_harness.outbound._call`` (so the ``MCP_CALL_STARTED`` event and the
``MCP_CALL`` span are the ones production writes); only the specialist behind it is a tiny gated stand-in so the test can
observe the page *while the call is in flight*, then let it finish. Nothing in the activity payload is simulated: every
assertion is checked against rows the engine persisted.
"""
from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
from pathlib import Path

import httpx2
import pytest
import uvicorn
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import _call
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amberd.auth import BearerAuth
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "activity-test-token"
pytestmark = pytest.mark.anyio


class GatedSpecialist:
    """A specialist endpoint that answers only when the test opens the gate (the real ``_call`` wraps it)."""

    server = "doc-parser"
    breaker_open = False

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call(self, tool: str, args: dict, parent_span_id: str | None = None) -> dict:
        self.entered.set()
        await self.release.wait()
        return {"status": "OK", "result": {"parsed": True}}


class FetchQuote:
    node_type, version, side_effecting = "test.fetch_quote", "0", False
    specialist: GatedSpecialist

    async def run(self, ctx, params):
        env = await _call(ctx, {"doc-parser": self.specialist}, "doc-parser", "parse_quote", {"doc": "q1"})
        return {"parsed": env["result"]["parsed"]}


@pytest.fixture
async def world(tmp_path):
    w = type("W", (), {})()
    w.specialist = GatedSpecialist()
    fetch = FetchQuote()
    fetch.specialist = w.specialist
    w.db = tmp_path / "harness.db"
    w.engine = Engine(HarnessStore(w.db), handlers={**BUILTIN_HANDLERS, "test.fetch_quote": fetch}, connectors={},
                      pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)
    await w.engine.start()
    w.job, _ = await w.engine.create_job(goal_text="Procure the switchgear package", client_request_id="act-req-0001",
                                         goal_spec={"job_type": "generic", "objective": "t"})
    await w.engine.submit_plan(w.job, {
        "nodes": [{"id": "fetch", "type": "test.fetch_quote"},
                  {"id": "gate", "type": "hitl.approval", "params": {"title": "Approve the award"}},
                  {"id": "final", "type": "derive"}],
        "edges": [["fetch", "gate"], ["gate", "final"]]})
    server = build_server(w.engine, templates={}, servers_cfg=[])
    w.api_app = build_api(w.engine, server, economics_dir=tmp_path / "economics")
    app = BearerAuth(mount_api(server.streamable_http_app(host="127.0.0.1"), w.api_app), TOKEN)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=2))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    w.base = f"http://127.0.0.1:{port}"
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20) as http:
        w.http = http
        yield w
    w.specialist.release.set()
    srv.should_exit = True
    await task
    await w.engine.close()


def sql(w, q: str, *a):
    c = sqlite3.connect(w.db)
    try:
        return c.execute(q, a).fetchall()
    finally:
        c.close()


async def activity(w) -> dict:
    r = await w.http.get(w.base + "/api/activity")
    assert r.status_code == 200, r.text
    [job] = [j for j in r.json()["jobs"] if j["job_id"] == w.job]
    return job


def step(job: dict, node_id: str) -> dict:
    return next(s for s in job["steps"] if s["id"] == f"node:{node_id}")


async def test_in_flight_tool_call_nests_under_its_node_then_finishes(world):
    run = asyncio.create_task(world.engine.run_until_quiescent())
    await asyncio.wait_for(world.specialist.entered.wait(), 10)

    # --- while the specialist call is in flight: recorded start event, no span yet
    [(started_seq,)] = sql(world, "SELECT seq FROM event_log WHERE event_type='MCP_CALL_STARTED' AND node_id='fetch'")
    assert sql(world, "SELECT COUNT(*) FROM telemetry_spans WHERE span_kind='MCP_CALL'") == [(0,)]
    live = await activity(world)
    fetch = step(live, "fetch")
    assert live["status"] == "RUNNING" and live["killable"] is True and live["title"] == "Procure the switchgear package"
    assert fetch["status"] == "running" and fetch["label"] == "Fetch"  # no friendly label registered for this test node id
    [call] = fetch["children"]
    assert call["kind"] == "tool_call" and call["status"] == "running" and call["ended_at"] is None
    assert call["label"] == "Document reader: parse quote" and call["meta"]["tool"] == "parse_quote"
    assert call["started_at"] and call["duration_ms"] is None  # elapsed is the client's job, from the recorded start
    assert live["current"]["label"] == call["label"] and live["current"]["path"] == [fetch["label"]]
    assert live["counts"]["running"] == 1 and live["counts"]["pending"] == 2 and live["counts"]["calls"] == 1
    assert [s["status"] for s in live["steps"] if s["kind"] == "node"] == ["running", "pending", "pending"]
    assert started_seq  # the running state is backed by a real event row

    # --- the SSE stream opens on the same state, then pushes the update when the call ends
    async with world.http.stream("GET", world.base + "/api/activity/stream") as stream:
        lines = stream.aiter_lines()

        async def next_event() -> tuple[str, dict]:
            name = None
            async for line in lines:
                if line.startswith("event: "):
                    name = line[7:]
                elif line.startswith("data: ") and name:
                    return name, json.loads(line[6:])
            raise AssertionError("stream ended")

        name, hello = await asyncio.wait_for(next_event(), 10)
        assert name == "hello" and step(next(j for j in hello["jobs"] if j["job_id"] == world.job), "fetch")["status"] == "running"
        world.specialist.release.set()
        await asyncio.wait_for(run, 20)
        pushed = None
        while pushed is None or pushed["job"]["status"] != "WAITING_HUMAN":
            name, pushed = await asyncio.wait_for(next_event(), 10)
            assert name == "job" and pushed["job"]["job_id"] == world.job

    # --- after: the call is done with the span's recorded duration; the approval nests under its gate node
    done = await activity(world)
    fetch, gate = step(done, "fetch"), step(done, "gate")
    [call] = fetch["children"]
    [(span_ms, span_status)] = sql(world, "SELECT duration_ms, status FROM telemetry_spans WHERE span_kind='MCP_CALL'")
    assert fetch["status"] == "done" and call["status"] == "done" and span_status == "OK"
    assert call["duration_ms"] == span_ms and call["ended_at"]
    assert gate["status"] == "waiting" and [c["kind"] for c in gate["children"]] == ["approval"]
    assert gate["children"][0]["status"] == "waiting" and "decision" in gate["children"][0]["detail"].lower()
    assert done["status"] == "WAITING_HUMAN" and done["open_hitl"] == 1 and done["current"]["kind"] == "approval"
    assert [s["kind"] for s in done["steps"][:2]] == ["system", "plan"]  # Job created, then the plan
    assert pushed["job"]["last_event_seq"] == done["last_event_seq"]


async def test_stopping_a_job_marks_interrupted_work_cancelled(world):
    run =asyncio.create_task(world.engine.run_until_quiescent())
    await asyncio.wait_for(world.specialist.entered.wait(), 10)
    world.specialist.release.set()
    await asyncio.wait_for(run, 20)  # parked at the approval gate
    await world.engine.cancel_job(world.job, reason="Changed my mind", requested_by="manager")
    job = await activity(world)
    assert job["status"] == "CANCELLED" and job["killable"] is False and job["current"] is None and job["ended_at"]
    assert job["cancellation"]["reason"] == "Changed my mind"
    assert [s["status"] for s in job["steps"] if s["kind"] == "node"] == ["done", "cancelled", "cancelled"]
    assert [i["node_id"] for i in job["cancellation"]["interrupted"]] == ["gate"]  # only work that had started
    assert next(s for s in job["steps"] if s["kind"] == "system" and s["meta"]["event_type"] == "JOB_CANCELLED")["detail"] == "Changed my mind"
    assert step(job, "gate")["children"][0]["status"] == "cancelled"


async def test_activity_is_auth_gated_and_filtered_to_the_principals_jobs(world):
    async with httpx2.AsyncClient(timeout=10) as anon:
        for path in ("/api/activity", "/api/activity/stream"):
            assert (await anon.get(world.base + path)).status_code == 401, path
    activity_route = next(r for r in world.api_app.routes if r.path == "/activity")

    def request(allowed: set[str] | None) -> Request:  # the ASGI state identity auth attaches for tenant principals
        state = {} if allowed is None else {"amber_activity_jobs": allowed}
        return Request({"type": "http", "method": "GET", "path": "/api/activity", "query_string": b"", "headers": [], "state": state})

    assert [j["job_id"] for j in json.loads((await activity_route.endpoint(request(None))).body)["jobs"]] == [world.job]
    assert [j["job_id"] for j in json.loads((await activity_route.endpoint(request({world.job}))).body)["jobs"]] == [world.job]
    assert json.loads((await activity_route.endpoint(request({"job_other_tenant"}))).body)["jobs"] == []


async def test_activity_serves_a_plain_english_story_next_to_the_step_tree(world):
    """The same persisted steps, folded for a manager: phases, a headline sentence, and no engineering words."""
    before = await activity(world)
    story = before["story"]
    # A job type the story module has no template for is split at its approval: work / your approval / wrap-up.
    assert [(p["label"], p["status"]) for p in story["phases"]] == [("Get started", "upcoming"), ("Your approval", "upcoming"), ("Wrap up", "upcoming")]
    run = asyncio.create_task(world.engine.run_until_quiescent())
    await asyncio.wait_for(world.specialist.entered.wait(), 10)
    live = (await activity(world))["story"]
    assert live["headline"] == {"kind": "running", "text": "Tern is working on the next step.", "at": None}
    assert live["phases"][0]["status"] == "current" and live["phases"][0]["focus"] is True
    world.specialist.release.set()
    await asyncio.wait_for(run, 10)
    waiting = (await activity(world))["story"]
    assert waiting["headline"]["kind"] == "needs_you" and waiting["headline"]["text"] == "Waiting on you: approve the award."
    assert waiting["needs_you"]["hitl_id"].startswith("hitl_")
    assert [p["status"] for p in waiting["phases"]] == ["done", "current", "upcoming"] and waiting["phases"][1]["needs_you"] is True
