"""Bearer auth on real HTTP and MCP job requests to an amberd subprocess."""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc, call  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


async def test_amberd_http_bearer_is_checked_before_the_transport(tmp_path):
    token = secrets.token_urlsafe(24)
    server = ServerProc("amberd.cli", tmp_path, [
        "--db", str(tmp_path / "harness.db"), "--mail-db", str(tmp_path / "mail.db"),
        "--config", str(ROOT / "config"),
    ], env={"AMBER_TOKEN": token})
    server.start()
    try:
        async with httpx2.AsyncClient() as http:
            for headers in ({}, {"Authorization": "Bearer invalid"}):
                response = await http.post(server.url, headers=headers, json={"jsonrpc": "2.0"})
                assert response.status_code == 401
                assert response.headers["WWW-Authenticate"] == "Bearer"
                sse = await http.get(server.url, headers={**headers, "Accept": "text/event-stream"})
                assert sse.status_code == 401

        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as authorized:
            async with streamable_http_client(server.url, http_client=authorized) as (read, write):
                async with ClientSession(read, write) as mcp:
                    await mcp.initialize()
                    tools = {tool.name for tool in (await mcp.list_tools()).tools}
                    assert {"create_procurement_job", "get_job_state"} <= tools
                    created = await call(mcp, "amber-computer", "create_procurement_job", {
                        "goal_text": "Investigate the switchgear data", "client_request_id": "wave3-auth",
                    })
                    state = await call(mcp, "amber-computer", "get_job_state", {"job_id": created["result"]["job_id"]})
                    assert state["result"]["job_id"] == created["result"]["job_id"]
    finally:
        server.stop()
    assert token not in (tmp_path / "amberd.cli.log").read_text()


def test_amberd_refuses_an_empty_token(tmp_path):
    """A set-but-empty AMBER_TOKEN must not start an open server (compare_digest(b"", b"") is True)."""
    import os
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "amberd.cli", "serve", "--db", str(tmp_path / "harness.db"),
         "--mail-db", str(tmp_path / "mail.db"), "--config", str(ROOT / "config"), "--port", "0"],
        env={**os.environ, "AMBER_TOKEN": "  "}, cwd=str(tmp_path), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "AMBER_TOKEN is set but empty" in proc.stderr


async def test_amberd_open_mode_without_token(tmp_path, monkeypatch):
    """Unset AMBER_TOKEN is the explicit local open mode: requests reach the MCP transport."""
    monkeypatch.delenv("AMBER_TOKEN", raising=False)
    server = ServerProc("amberd.cli", tmp_path, [
        "--db", str(tmp_path / "harness.db"), "--mail-db", str(tmp_path / "mail.db"),
        "--config", str(ROOT / "config"),
    ])
    server.start()
    try:
        async with httpx2.AsyncClient() as http:
            response = await http.post(server.url, json={"jsonrpc": "2.0"})
            assert response.status_code != 401
    finally:
        server.stop()
    assert "auth disabled" in (tmp_path / "amberd.cli.log").read_text()
