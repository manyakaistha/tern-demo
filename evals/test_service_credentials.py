"""Exercise outbound MCP credentials and recovery over local HTTP with a real specialist."""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from amber_connectors_sdk.blobs import BlobStore
from amber_harness.engine import Engine
from amber_harness.mcp_pool import McpEndpoint
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amberd.production import Operations, Profile
from mcp_doc_parser.server import build_server
from starlette.responses import JSONResponse, RedirectResponse


class AuthServer:
    def __init__(self, path: Path, redirect: str | None = None):
        self.token = "secret-initial"
        self.seen = []
        self.redirect = redirect
        inner = build_server(path).streamable_http_app(host="127.0.0.1")

        async def app(scope, receive, send):
            if scope["type"] == "http":
                headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
                self.seen.append(headers)
                if self.redirect:
                    await RedirectResponse(self.redirect, status_code=307)(scope, receive, send)
                    return
                if headers.get("authorization") != f"Bearer {self.token}":
                    await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                    return
            await inner(scope, receive, send)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.http = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.http.run, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self):
        self.thread.start()
        for _ in range(200):
            if self.http.started:
                return self
            time.sleep(.025)
        raise RuntimeError("specialist server failed to start")

    def stop(self):
        self.http.should_exit = True
        self.thread.join(10)
        assert not self.thread.is_alive()


@pytest.mark.anyio
async def test_authenticated_service_pin_call_rotate_and_refresh(tmp_path, monkeypatch, caplog):
    server = AuthServer(tmp_path / "blobs").start()
    endpoint = McpEndpoint("mcp-doc-parser", server.url, timeout_s=3, failure_threshold=1,
                           breaker_seconds=.05, bearer_token_env="TEST_SERVICE_TOKEN")
    engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers=BUILTIN_HANDLERS)
    await engine.start()
    try:
        monkeypatch.delenv("TEST_SERVICE_TOKEN", raising=False)
        with pytest.raises(Exception):
            await endpoint.pin()
        await asyncio.sleep(.08)
        monkeypatch.setenv("TEST_SERVICE_TOKEN", "wrong-token")
        with pytest.raises(Exception):
            await endpoint.pin()
        await asyncio.sleep(.08)
        monkeypatch.setenv("TEST_SERVICE_TOKEN", server.token)
        hashes = await endpoint.pin()
        assert "parse_email" in hashes
        blob = BlobStore(tmp_path / "blobs")
        artifact, _ = blob.put_bytes(b"From: a@example.invalid\nTo: b@example.invalid\nSubject: hello\n\nSample quote\n")
        answer = await endpoint.call("parse_email", {"artifact_id": artifact})
        assert answer["status"] != "ERROR" and endpoint.healthy
        # Invalidate the old session by rejecting the old credential, then rotate and refresh.
        server.token = "secret-rotated"
        with pytest.raises(Exception):
            await endpoint.call("parse_email", {"artifact_id": artifact})
        assert not endpoint.healthy
        monkeypatch.setenv("TEST_SERVICE_TOKEN", server.token)
        await asyncio.sleep(.08)
        ops = Operations(engine, None, {"mcp-doc-parser": endpoint}, Profile(True, "http://127.0.0.1", 0, frozenset({"mcp-doc-parser"})))
        await ops.refresh_services(force=True)
        assert endpoint.healthy and (await ops.snapshot())["status"] == "ready"
        assert all(v not in caplog.text for v in ("secret-initial", "secret-rotated", "wrong-token"))
    finally:
        await endpoint.close()
        await engine.close()
        server.stop()


@pytest.mark.anyio
async def test_service_credential_is_not_forwarded_on_redirect(tmp_path, monkeypatch):
    target = AuthServer(tmp_path / "target").start()
    redirect = AuthServer(tmp_path / "redirect", redirect=target.url).start()
    monkeypatch.setenv("TEST_SERVICE_TOKEN", "secret-redirect")
    endpoint = McpEndpoint("mcp-doc-parser", redirect.url, timeout_s=3, bearer_token_env="TEST_SERVICE_TOKEN")
    try:
        with pytest.raises(Exception):
            await endpoint.pin()
        assert redirect.seen and not target.seen
    finally:
        await endpoint.close()
        redirect.stop()
        target.stop()
