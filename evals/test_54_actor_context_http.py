"""#54: the authenticated actor reaches ``create_procurement_job`` on a REAL HTTP server, bound per request.

Why this exists: ``CURRENT_ACTOR`` is a contextvar, but MCP Streamable HTTP tool calls run in tasks spawned from the session
manager's lifespan task group, so a contextvar set in ASGI middleware either never arrives or (stateful sessions) is the FIRST
request's. ``IdentityAuth`` therefore records the resolved ``ActorScope`` per JSON-RPC message in the ASGI scope state and
``register_tool`` binds it from ``ServerRequestContext.request`` around that one ``fn(args)`` call.

Real code under test: ``amberd.cli._serve_http`` (the function ``amberd serve`` runs: ``build_api`` + ``mount_api`` +
``identity_auth_from_env`` + ``uvicorn.Server``) on a free localhost port, real HTTP (the ``mcp`` Client and raw httpx), real
``Engine``/SQLite, the real E1 identity store with API keys minted at runtime. Fakes: the model (deterministic ``FakeLLM``,
no network) and the read tools' fixture data, exactly as ``test_54_planner_budgets.py``. ASGI transport is never used.
Assertions read persisted rows: budget usage per project, job scope registration, plan nodes, HITL tickets.
"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

import amberd.cli as cli
from amberd.identity.budgets import Budgets
from amberd.identity.models import Permission, Role

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_54_planner_budgets import GOAL, FakeLLM, IdWorld  # noqa: E402

pytestmark = pytest.mark.anyio
PROTO = "2025-06-18"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("AMBER_ADAPTIVE_PLANNER", "AMBER_CATALOG_PLANNER", "AMBER_LLM_PROVIDERS", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
              "AMBER_LLM_RECORD", "AMBER_LLM_REPLAY_DIR", "AMBER_TOKEN", "AMBER_ALLOW_STATIC_TOKEN", "AMBER_IDENTITY_DB"):
        monkeypatch.delenv(k, raising=False)


class Live:
    """``amberd``'s own ``_serve_http`` on a free port; ``uvicorn.Server`` is subclassed only to be able to stop it."""

    def __init__(self, w: IdWorld, monkeypatch) -> None:
        self.w = w
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.servers: list[uvicorn.Server] = []
        outer = self

        class Capturing(uvicorn.Server):
            def __init__(self, *a: Any, **k: Any) -> None:
                super().__init__(*a, **k)
                outer.servers.append(self)

        monkeypatch.setattr(uvicorn, "Server", Capturing)
        self.task = asyncio.create_task(cli._serve_http(w.server, "127.0.0.1", self.port, engine=w.engine))

    async def up(self) -> None:
        for _ in range(200):
            if self.task.done():
                self.task.result()
            if self.servers and self.servers[0].started:
                return
            await asyncio.sleep(0.05)
        raise TimeoutError("amberd HTTP server did not start")

    async def stop(self) -> None:
        for s in self.servers:
            s.should_exit = True
        await asyncio.wait_for(self.task, 15)


async def boot(tmp_path, monkeypatch, *, identity: bool = True, **kw) -> tuple[IdWorld, Live]:
    w = IdWorld(tmp_path, llm=FakeLLM(), with_identity=identity, **kw)
    if identity:
        monkeypatch.setenv("AMBER_IDENTITY_DB", w.id_path)
        w.store.create_project("tA", "Beta", "pBeta")
        w.store.create_project("tA", "Gamma", "pGamma")
    await w.engine.start()
    live = Live(w, monkeypatch)
    await live.up()
    return w, live


def user(w: IdWorld, name: str, project: str, role: Role) -> str:
    uid = w.store.create_user("tA", name, f"{name}@x.example")
    w.store.grant("tA", uid, project, role)
    w.users[name] = uid
    key = w.store.issue_api_key("tA", uid)
    if role is Role.PROJECT_MANAGER and project not in w.mandated:  # the project's own mandate: send mail to the owner
        w.az.create_mandate(w.store.authenticate_api_key(key), project, action_types={Permission.SEND_MESSAGE},
                            allowed_recipients={"pat@owner.example", "sam@gc.example"}, max_usd="0.00",
                            expires_at=time.time() + 86_400 * 365)
        w.mandated.add(project)
    return key


def mcp_client(live: Live, key: str, project: str | None) -> Client:
    h = {"Authorization": f"Bearer {key}", **({"X-Amber-Project": project} if project else {})}
    return Client(streamable_http_client(f"{live.base}/mcp", http_client=httpx2.AsyncClient(headers=h, timeout=30)))


def args(req: str, goal: str = GOAL) -> dict[str, Any]:
    return {"goal_text": goal, "client_request_id": req, "max_usd": 5.0}


def usage(w: IdWorld, project: str) -> int:
    return Budgets(w.store).usage("tA", project)[1]


async def job_nodes(w: IdWorld, job: str) -> int:
    return len(w.db("SELECT 1 FROM dag_nodes WHERE job_id=?", job))


def is_gap(w: IdWorld, job: str) -> bool:
    return any("capability gap" in t.lower().replace("_", " ") for (t,) in w.db("SELECT title FROM hitl_requests WHERE job_id=?", job))


async def teardown(w: IdWorld, live: Live) -> None:
    await live.stop()
    await w.done()


# ======================================================================== (a) authenticated create reaches planning
async def test_a_mcp_streamable_http_create_is_planned_with_the_authenticated_actor(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        key = user(w, "mia", "pAlpha", Role.PROJECT_MANAGER)
        async with mcp_client(live, key, "pAlpha") as c:
            env = (await c.call_tool("create_procurement_job", args("req-http-a-0001"))).structured_content
        assert env["status"] != "ERROR", env
        job = env["result"]["job_id"]
        assert await job_nodes(w, job) > 0 and not is_gap(w, job), "authenticated create fell to the fail-closed gap"
        assert w.llm.calls == ["goal", "plan"]
        assert usage(w, "pAlpha") > 0 and usage(w, "pBeta") == 0, "model spend was not billed to the caller's project"
        assert w.store.resource_scope("job", job)["project_id"] == "pAlpha"
    finally:
        await teardown(w, live)


async def test_a_rest_post_api_jobs_is_planned_with_the_authenticated_actor(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        key = user(w, "rae", "pAlpha", Role.PROJECT_MANAGER)
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:
            r = await h.post("/api/jobs", json=args("req-http-a-0002"), headers={"Authorization": f"Bearer {key}",
                                                                                "X-Amber-Project": "pAlpha"})
            assert r.status_code == 200, r.text
            job = r.json()["result"]["job_id"]
            assert await job_nodes(w, job) > 0 and not is_gap(w, job)
            assert usage(w, "pAlpha") > 0 and usage(w, "pBeta") == 0
            # the same REST request without a credential never reaches the tool
            assert (await h.post("/api/jobs", json=args("req-http-a-0003"))).status_code == 401
    finally:
        await teardown(w, live)


# ======================================================================== (b) principals never bleed into each other
async def rpc(h: httpx2.AsyncClient, key: str, project: str | None, body: dict[str, Any], sid: str | None) -> httpx2.Response:
    hd = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
          "MCP-Protocol-Version": PROTO, **({"X-Amber-Project": project} if project else {}), **({"Mcp-Session-Id": sid} if sid else {})}
    return await h.post("/mcp", json=body, headers=hd)


def payload(r: httpx2.Response) -> dict[str, Any]:
    text = r.text
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        text = next(ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:"))
    return json.loads(text)


async def test_b_two_principals_on_one_mcp_session_each_get_their_own_actor(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        k_alpha = user(w, "pam", "pAlpha", Role.PROJECT_MANAGER)
        k_beta = user(w, "ben", "pBeta", Role.PROJECT_MANAGER)
        w.mandated.add("pGamma")  # pGamma has NO stored mandate: the planner's authority gate must refuse its mail step
        k_gamma = user(w, "gus", "pGamma", Role.PROJECT_MANAGER)
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": PROTO, "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
            r = await rpc(h, k_alpha, None, init, None)
            assert r.status_code == 200, r.text
            sid = r.headers["mcp-session-id"]  # a STATEFUL session, first request authenticated as pam
            await rpc(h, k_alpha, None, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)

            async def create(key: str, project: str, req: str, rid: int) -> str:
                r = await rpc(h, key, project, {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {
                    "name": "create_procurement_job", "arguments": args(req)}}, sid)
                assert r.status_code == 200, r.text
                env = payload(r)["result"]["structuredContent"]
                assert env["status"] != "ERROR", env
                return env["result"]["job_id"]

            j1 = await create(k_alpha, "pAlpha", "req-http-b-0001", 2)
            j2 = await create(k_beta, "pBeta", "req-http-b-0002", 3)   # same session, other principal and project
            j3 = await create(k_gamma, "pGamma", "req-http-b-0003", 4)  # same session, a project with no mandate
            j4 = await create(k_alpha, "pAlpha", "req-http-b-0004", 5)  # back to the first principal
        assert [await job_nodes(w, j) > 0 for j in (j1, j2, j3, j4)] == [True, True, False, True]
        assert is_gap(w, j3) and not is_gap(w, j2)
        a, b, g = usage(w, "pAlpha"), usage(w, "pBeta"), usage(w, "pGamma")
        assert b > 0 and a == 2 * b and g == b, (a, b, g)  # alpha: j1+j4; beta: j2; gamma: j3 -- never the first request's project
        scopes = {j: w.store.resource_scope("job", j)["project_id"] for j in (j1, j2, j3, j4)}
        assert scopes == {j1: "pAlpha", j2: "pBeta", j3: "pGamma", j4: "pAlpha"}
    finally:
        await teardown(w, live)


async def test_b_concurrent_sessions_keep_actors_apart(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        k_alpha = user(w, "pam", "pAlpha", Role.PROJECT_MANAGER)
        k_beta = user(w, "ben", "pBeta", Role.PROJECT_MANAGER)

        async def one(key: str, project: str, req: str):
            async with mcp_client(live, key, project) as c:
                return (await c.call_tool("create_procurement_job", args(req))).structured_content

        envs = await asyncio.gather(*(one(k, p, f"req-http-b-1{i}{n}") for n in range(2)
                                      for i, (k, p) in enumerate([(k_alpha, "pAlpha"), (k_beta, "pBeta")])))
        assert all(e["status"] != "ERROR" for e in envs), envs
        for e, p in zip(envs, ["pAlpha", "pBeta"] * 2, strict=True):
            assert w.store.resource_scope("job", e["result"]["job_id"])["project_id"] == p
            assert await job_nodes(w, e["result"]["job_id"]) > 0
        assert usage(w, "pAlpha") == usage(w, "pBeta") > 0
    finally:
        await teardown(w, live)


# ======================================================================== fail closed / unauthenticated
async def test_fail_closed_identity_configured_unauthenticated_and_foreign_project_never_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:
            r = await rpc(h, "ak_not_a_key", "pAlpha", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": PROTO, "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}, None)
            assert r.status_code == 401
        key = user(w, "pam", "pAlpha", Role.PROJECT_MANAGER)
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:  # a project the caller holds no role in
            r = await rpc(h, key, "pBeta", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "create_procurement_job", "arguments": args("req-http-f-0001")}}, None)
        assert r.status_code == 403 and w.llm.calls == [], "a denied create must not reach any model call"
        # in-process (no HTTP request, no identity layer in front): identity configured => fail closed, as PR #59 tests assert
        async with Client(w.server) as c:
            env = (await c.call_tool("create_procurement_job", args("req-http-f-0002"))).structured_content
        assert await job_nodes(w, env["result"]["job_id"]) == 0 and is_gap(w, env["result"]["job_id"])
    finally:
        await teardown(w, live)


# ======================================================================== (c) flag off, identity configured
async def test_c_flag_off_with_identity_the_shipped_create_path_still_works(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "0")  # adaptive is the default for untemplated goals; this is the opt-out
    w, live = await boot(tmp_path, monkeypatch)
    w.users, w.mandated = {}, {"pAlpha"}
    try:
        key = user(w, "pam", "pAlpha", Role.PROJECT_MANAGER)
        async with mcp_client(live, key, "pAlpha") as c:
            env = (await c.call_tool("create_procurement_job", args("req-http-c-0001"))).structured_content
        assert env["status"] != "ERROR", env
        job = env["result"]["job_id"]
        assert await job_nodes(w, job) == 0 and is_gap(w, job) and w.llm.calls == ["goal"], "flag off must not plan"
        assert w.store.resource_scope("job", job)["project_id"] == "pAlpha"
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:
            r = await h.post("/api/jobs", json=args("req-http-c-0002"), headers={"Authorization": f"Bearer {key}",
                                                                                "X-Amber-Project": "pAlpha"})
            assert r.status_code == 200, r.text
    finally:
        await teardown(w, live)


# ======================================================================== (d) no identity configured
async def test_d_no_identity_configured_behavior_is_unchanged_over_http(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_ADAPTIVE_PLANNER", "1")
    w, live = await boot(tmp_path, monkeypatch, identity=False)
    try:
        async with Client(f"{live.base}/mcp") as c:  # open local mode: no auth header at all
            env = (await c.call_tool("create_procurement_job", args("req-http-d-0001"))).structured_content
        assert env["status"] != "ERROR", env
        assert await job_nodes(w, env["result"]["job_id"]) > 0, "no identity: planned without an authority gate, as before"
        async with httpx2.AsyncClient(base_url=live.base, timeout=30) as h:
            r = await h.post("/api/jobs", json=args("req-http-d-0002"))
            assert r.status_code == 200, r.text
            assert await job_nodes(w, r.json()["result"]["job_id"]) > 0
    finally:
        await teardown(w, live)
