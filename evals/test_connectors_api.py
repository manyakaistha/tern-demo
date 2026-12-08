"""Workspace connectors over the real REST + auth stack (local mode: NO identity store, so the Fernet local store is used).

A real Streamable-HTTP MCP server (readOnlyHint annotations) and a real OAuth token endpoint run on loopback; nothing is mocked
inside amberd. The identity-store/Vault path is covered by ``test_e8_workspace_api.py``.
"""
from __future__ import annotations

import asyncio
import json
import socket
import stat
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
import uvicorn
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amberd import connectors as connectors_mod
from amberd.auth import BearerAuth
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pathlib import Path
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "connectors-test-token"
SECRET = "xoxp-super-secret-connector-token"
pytestmark = pytest.mark.anyio


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Loopback:
    def __init__(self, app):
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("loopback server did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


class ChatMCP(Loopback):
    """Bearer-gated MCP server with one read tool and one write tool; ``posted`` records real side effects."""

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
                if h.get("authorization") not in (f"Bearer {SECRET}", "Bearer oauth-access-1"):
                    await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
                    return
            await inner(scope, receive, send)
        super().__init__(app)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"


class TokenEndpoint(Loopback):
    def __init__(self):
        self.forms: list[dict[str, str]] = []

        async def token(request: Request):
            self.forms.append({k: v for k, v in (await request.form()).items()})
            return JSONResponse({"access_token": "oauth-access-1", "refresh_token": "oauth-refresh-1", "expires_in": 3600})
        super().__init__(Starlette(routes=[Route("/token", token, methods=["POST"])]))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/token"


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp

    async def api(self, method: str, path: str, **kw) -> httpx2.Response:
        return await self.http.request(method, self.base + "/api" + path, **kw)


@pytest.fixture
async def world(tmp_path):
    w = World(tmp_path)
    w.engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers=dict(BUILTIN_HANDLERS), connectors={},
                      pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)
    await w.engine.start()
    server = build_server(w.engine, templates={}, servers_cfg=[])
    w.api_app = build_api(w.engine, server, economics_dir=tmp_path / "economics", connectors_dir=tmp_path)
    app = BearerAuth(mount_api(server.streamable_http_app(host="127.0.0.1"), w.api_app), TOKEN)
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=2))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    w.base = f"http://127.0.0.1:{port}"
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30) as http:
        w.http = http
        yield w
    srv.should_exit = True
    await task
    await w.engine.close()


@pytest.fixture
def chat():
    m = ChatMCP()
    yield m
    m.stop()


def unlocked(world, enabled: bool) -> None:
    async def autonomy_enabled() -> bool:
        return enabled
    world.api_app.state.assistant.autonomy_enabled = autonomy_enabled  # the Unrestricted-mode switch the call route consults


async def connect(world, chat, token=SECRET, preset="slack"):
    r = await world.api("POST", "/workspace/mcp/connections", json={"preset_id": preset, "url": chat.url, "credential": token, "connected_by": "tester"})
    assert r.status_code == 201, r.text
    return r.json()


async def test_production_host_approval_is_checked_at_connect_check_and_call(world, chat, monkeypatch):
    monkeypatch.setenv("AMBER_ENV", "production")
    monkeypatch.delenv("AMBER_MCP_ALLOWED_HOSTS", raising=False)
    body = {"preset_id": "slack", "url": chat.url, "credential": SECRET}
    denied = await world.api("POST", "/workspace/mcp/connections", json=body)
    assert denied.status_code == 422 and "not approved" in denied.text
    monkeypatch.setenv("AMBER_MCP_ALLOWED_HOSTS", " other.example, 127.0.0.1 ")
    connection = await connect(world, chat)
    cid = connection["connection_id"]
    path = f"/workspace/mcp/connections/{cid}"
    checked = await world.api("POST", path + "/check")
    assert checked.status_code == 200 and checked.json()["health"]["state"] == "CONNECTED", checked.text
    unlocked(world, True)
    call = {"tool": "post_message", "arguments": {"channel": "ops", "text": "approved"}}
    sent = await world.api("POST", path + "/call", json=call)
    assert sent.status_code == 200 and sent.json()["ok"] and chat.posted == ["ops:approved"]
    monkeypatch.setenv("AMBER_MCP_ALLOWED_HOSTS", "other.example")
    for suffix, kwargs in (("/check", {}), ("/call", {"json": call})):
        denied = await world.api("POST", path + suffix, **kwargs)
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "HOST_NOT_APPROVED", denied.text
    assert chat.posted == ["ops:approved"]
    # The documented development default permits local synthetic MCP servers without an operator allowlist.
    monkeypatch.delenv("AMBER_ENV", raising=False)
    monkeypatch.delenv("AMBER_MCP_ALLOWED_HOSTS", raising=False)
    assert (await world.api("POST", path + "/call", json=call)).json()["ok"]
    assert chat.posted == ["ops:approved", "ops:approved"]


async def test_catalog_lists_the_apps_and_never_leaks_oauth_config(world):
    r = await world.api("GET", "/workspace/connectors")
    body = r.json()
    assert r.status_code == 200 and body["connections"] == []
    assert [c["preset_id"] for c in body["catalog"]] == ["gmail", "m365", "slack", "jira", "linear", "custom"]
    assert next(c for c in body["catalog"] if c["preset_id"] == "m365")["label"] == "Outlook / Microsoft 365"
    assert all(c["oauth_available"] is False and "oauth" not in c for c in body["catalog"])
    presets = (await world.api("GET", "/workspace/mcp/presets")).json()
    assert {"gmail", "slack", "jira", "linear", "m365", "custom"} == {p["preset_id"] for p in presets["presets"]}


async def test_connect_with_a_token_and_no_identity_store_seals_it_check_discovers_tools_and_disconnect_destroys_it(world, chat):
    conn = await connect(world, chat)
    assert conn["credential_present"] is True and conn["label"] == "Slack" and conn["connected_by"] == "tester"
    assert conn["health"]["state"] == "DISCONNECTED" and SECRET not in json.dumps(conn)
    cid = conn["connection_id"]
    # sealed at rest: not plaintext in the sqlite file, key file is owner-only
    db_bytes = (world.tmp / "connectors.db").read_bytes() + b"".join(p.read_bytes() for p in world.tmp.glob("connectors.db-*"))
    assert SECRET.encode() not in db_bytes
    assert stat.S_IMODE((world.tmp / "connectors.key").stat().st_mode) == 0o600

    chk = await world.api("POST", f"/workspace/mcp/connections/{cid}/check")
    assert chk.status_code == 200 and SECRET not in chk.text
    c = chk.json()
    assert c["health"]["state"] == "CONNECTED" and c["status"] == "CHECKED"
    assert {t["name"]: t["read_only"] for t in c["tools"]} == {"list_channels": True, "post_message": False, "send_email": False}
    assert c["toolsets"][0]["tools"] == ["list_channels", "post_message", "send_email"]
    listed = (await world.api("GET", "/workspace/connectors")).json()["connections"]
    assert [x["connection_id"] for x in listed] == [cid] and SECRET not in json.dumps(listed)
    assert (await world.api("GET", "/workspace/mcp/connections")).json()["connections"][0]["connection_id"] == cid

    tools = (await world.api("GET", "/workspace/mcp/tools")).json()["tools"]
    assert {(t["tool"], t["read_only"], t["connector"], t["connection_id"]) for t in tools} == {
        ("list_channels", True, "slack", cid), ("post_message", False, "slack", cid), ("send_email", False, "slack", cid)}
    assert next(t for t in tools if t["tool"] == "post_message")["input_schema"]["required"] == ["channel", "text"]

    local_sql = connectors_mod.sqlite3.connect(world.tmp / "connectors.db")
    assert local_sql.execute("SELECT count(*) FROM local_secrets").fetchone()[0] == 1

    assert (await world.api("DELETE", f"/workspace/mcp/connections/{cid}")).json() == {"deleted": True, "connection_id": cid}
    assert local_sql.execute("SELECT count(*) FROM local_secrets").fetchone()[0] == 0  # secret destroyed, not just unlinked
    local_sql.close()
    assert (await world.api("GET", "/workspace/connectors")).json()["connections"] == []
    assert (await world.api("DELETE", f"/workspace/mcp/connections/{cid}")).status_code == 404
    assert (await world.api("POST", f"/workspace/mcp/connections/{cid}/check")).status_code == 404


async def test_a_wrong_token_is_auth_expired_and_bad_urls_are_refused(world, chat):
    bad = await connect(world, chat, token="wrong")
    c = (await world.api("POST", f"/workspace/mcp/connections/{bad['connection_id']}/check")).json()
    assert c["health"]["state"] == "AUTH_EXPIRED" and c["tools"] == []
    for url in ("http://insecure.example/mcp", "https://user:pw@host.example/mcp", "https://169.254.169.254/x", ""):
        r = await world.api("POST", "/workspace/mcp/connections", json={"preset_id": "custom", "url": url, "credential": SECRET})
        assert r.status_code == 422 and SECRET not in r.text, url


async def test_read_tools_run_write_tools_need_approval_unless_unrestricted_and_bad_arguments_are_422(world, chat):
    cid = (await connect(world, chat))["connection_id"]
    await world.api("POST", f"/workspace/mcp/connections/{cid}/check")
    call = lambda tool, args: world.api("POST", f"/workspace/mcp/connections/{cid}/call", json={"tool": tool, "arguments": args})  # noqa: E731

    ok = await call("list_channels", {"limit": 1})
    assert ok.status_code == 200, ok.text
    res = ok.json()
    assert res["ok"] is True and res["is_error"] is False and res["outcome_unknown"] is False and json.loads(res["text"]) == ["general"]
    assert res["connection_id"] == cid and res["tool"] == "list_channels" and res["called_at"] > 0 and SECRET not in ok.text

    unlocked(world, False)
    refused = await call("post_message", {"channel": "ops", "text": "hi"})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "APPROVAL_REQUIRED"
    assert chat.posted == []  # refused BEFORE anything reached the remote server

    assert (await call("list_channels", {"limit": "many"})).status_code == 422  # schema: limit must be an integer
    assert (await call("post_message", {"channel": "ops"})).status_code == 403  # write tools are gated before argument checks
    assert (await call("nope", {})).status_code == 404
    assert (await world.api("POST", "/workspace/mcp/connections/mcp_nope/call", json={"tool": "x", "arguments": {}})).status_code == 404

    unlocked(world, True)
    assert (await call("post_message", {"channel": "ops"})).status_code == 422  # still validated when unrestricted
    done = await call("post_message", {"channel": "ops", "text": "hi"})
    assert done.status_code == 200 and done.json()["ok"] is True and chat.posted == ["ops:hi"]


async def test_a_readonly_hint_on_a_write_named_tool_is_ignored_and_unknown_tools_never_run(world, chat):
    cid = (await connect(world, chat))["connection_id"]
    await world.api("POST", f"/workspace/mcp/connections/{cid}/check")
    call = lambda tool, args: world.api("POST", f"/workspace/mcp/connections/{cid}/call", json={"tool": tool, "arguments": args})  # noqa: E731
    unlocked(world, False)
    r = await call("send_email", {"to": "a@b.c"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "APPROVAL_REQUIRED" and chat.posted == []
    assert (await call("ghost_tool", {})).status_code in (403, 404) and chat.posted == []
    tools = (await world.api("GET", "/workspace/mcp/tools")).json()["tools"]
    mail = next(t for t in tools if t["tool"] == "send_email")
    assert mail["server_read_only"] is True and mail["read_only"] is False
    unlocked(world, True)
    assert (await call("send_email", {"to": "a@b.c"})).status_code == 200 and chat.posted == ["mail:a@b.c"]


async def test_oauth_without_a_client_id_is_409_and_unknown_app_too(world, monkeypatch):
    monkeypatch.delenv("AMBER_OAUTH_SLACK_CLIENT_ID", raising=False)
    r = await world.api("POST", "/workspace/connectors/slack/oauth/start", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "OAUTH_NOT_CONFIGURED"
    assert (await world.api("POST", "/workspace/connectors/custom/oauth/start", json={})).status_code == 409
    assert (await world.api("POST", "/workspace/connectors/nope/oauth/start")).status_code == 409


async def test_oauth_authorization_code_pkce_flow_creates_a_sealed_checked_connection(world, chat, monkeypatch):
    tok = TokenEndpoint()
    try:
        monkeypatch.setenv("AMBER_OAUTH_SLACK_CLIENT_ID", "client-123")
        monkeypatch.setenv("AMBER_OAUTH_SLACK_CLIENT_SECRET", "client-secret-xyz")
        monkeypatch.setitem(connectors_mod.preset("slack")["oauth"], "token_url", tok.url)
        monkeypatch.setitem(connectors_mod.preset("slack"), "url", chat.url)
        assert next(c for c in (await world.api("GET", "/workspace/connectors")).json()["catalog"] if c["preset_id"] == "slack")["oauth_available"] is True

        redirect = f"{world.base}/api/workspace/connectors/oauth/callback"
        start = await world.api("POST", "/workspace/connectors/slack/oauth/start", json={"redirect_uri": redirect})
        assert start.status_code == 200, start.text
        u = urlsplit(start.json()["url"])
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        assert u.netloc == "slack.com" and q["client_id"] == "client-123" and q["code_challenge_method"] == "S256"
        assert q["redirect_uri"] == redirect and q["response_type"] == "code" and q["state"] and q["code_challenge"]

        async with httpx2.AsyncClient(timeout=30) as anon:  # the provider's redirect carries NO bearer token
            assert (await anon.get(f"{world.base}/api/workspace/connectors", )).status_code == 401  # everything else is still gated
            bogus = await anon.get(f"{world.base}/api/workspace/connectors/oauth/callback", params={"state": "unknown", "code": "c"})
            assert bogus.status_code == 400 and "tern-connector-failed" in bogus.text
            page = await anon.get(f"{world.base}/api/workspace/connectors/oauth/callback", params={"state": q["state"], "code": "auth-code-1"})
            assert page.status_code == 200 and "Connected. You can close this window." in page.text
            assert "window.opener" in page.text and "tern-connector-connected" in page.text and "oauth-access-1" not in page.text
            replay = await anon.get(f"{world.base}/api/workspace/connectors/oauth/callback", params={"state": q["state"], "code": "auth-code-1"})
            assert replay.status_code == 400  # state is single use

        [form] = tok.forms
        assert form["grant_type"] == "authorization_code" and form["code"] == "auth-code-1" and form["client_secret"] == "client-secret-xyz"
        assert form["redirect_uri"] == redirect and len(form["code_verifier"]) >= 43  # PKCE verifier reached the token endpoint

        [conn] = (await world.api("GET", "/workspace/connectors")).json()["connections"]
        assert conn["preset_id"] == "slack" and conn["credential_present"] is True
        assert conn["health"]["state"] == "CONNECTED" and [t["name"] for t in conn["tools"]] == ["list_channels", "post_message", "send_email"]
        assert "oauth-access-1" not in json.dumps(conn) and "oauth-refresh-1" not in json.dumps(conn)
        files = b"".join(p.read_bytes() for p in world.tmp.glob("connectors.db*"))
        assert b"oauth-access-1" not in files and b"oauth-refresh-1" not in files
    finally:
        tok.stop()


async def test_expired_oauth_state_is_refused(world, monkeypatch):
    monkeypatch.setenv("AMBER_OAUTH_LINEAR_CLIENT_ID", "client-9")
    monkeypatch.setattr(connectors_mod, "OAUTH_TTL_S", -1.0)  # the state is born already expired
    start = await world.api("POST", "/workspace/connectors/linear/oauth/start", json={"redirect_uri": "http://127.0.0.1:1/cb"})
    state = parse_qs(urlsplit(start.json()["url"]).query)["state"][0]
    async with httpx2.AsyncClient(timeout=30) as anon:
        r = await anon.get(f"{world.base}/api/workspace/connectors/oauth/callback", params={"state": state, "code": "c"})
    assert r.status_code == 400
