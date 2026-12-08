"""Settings -> Model connections through the real daemon (``amberd.cli serve``) and real HTTP.

No real CLI and no real key: fake ``claude`` / ``codex`` executables on PATH print canned results in the shapes of
``evals/fixtures_cli_usage``; the API-key path talks to a local Anthropic stub. Proves: a PUT switches the next chat
reply's provider with no restart; the saved choice wins over the environment; the Test endpoint reports ok, latency,
usage and login; usage lands in ``telemetry_spans`` (CLI imputed, API key billed); the key reaches the stub but never
the database, the logs or any response; non-admins get 403.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import httpx2
import pytest
from amber_schemas.validate import contract_text

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "evals" / "fixtures_cli_usage"
SENTINEL = "sk-ant-test-SENTINEL-0123456789abcdefZQ7x"
SETTINGS = "/api/settings/model-connection"
CHAT_REPLY = {"text": "Hello from the fake model.", "sections": [], "action_ids": [], "intents": [],
              "suggestions": [{"label": "Open jobs", "prompt": "Show my jobs"}, {"label": "Help", "prompt": "What can you do?"}],
              "spoken_summary": "Hello from the fake model."}

FAKE_CLAUDE = r'''
import json, os, sys
log = {log!r}
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "email": "private-person@example.invalid"}}))
    sys.exit(0)
stdin = sys.stdin.read()
schema = args[args.index("--json-schema") + 1] if "--json-schema" in args else ""
with open(log, "a") as f:
    f.write(json.dumps({{"argv": args, "api_key_in_env": "ANTHROPIC_API_KEY" in os.environ, "cwd_files": os.listdir("."),
                        "model": args[args.index("--model") + 1]}}) + "\n")
result = json.load(open({fixture!r}))
result["structured_output"] = {chat!r} if "suggestions" in schema else {{"ok": "yes"}}
print(json.dumps(result))
'''

FAKE_CODEX = r'''
import json, sys
log = {log!r}
args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
sys.stdin.read()
schema = open(args[args.index("--output-schema") + 1]).read()
with open(log, "a") as f:
    f.write(json.dumps({{"argv": args, "model": args[args.index("-m") + 1]}}) + "\n")
answer = {chat!r} if "suggestions" in schema else {{"ok": "yes"}}
open(args[args.index("-o") + 1], "w").write(json.dumps(answer))
for line in open({fixture!r}):
    print(line.rstrip())
'''


def free_port() -> int:
    for port in range(20700, 20800):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in 20700-20799")


class World:
    def __init__(self, path: Path):
        self.path = path
        self.db = path / "harness.db"
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript(contract_text("harness.sql"))
        self.config = path / "config"
        self.config.mkdir()
        shutil.copyfile(ROOT / "config/pricing.yaml", self.config / "pricing.yaml")
        self.bin = path / "bin"
        self.bin.mkdir()
        self.claude_log, self.codex_log = path / "claude-calls.jsonl", path / "codex-calls.jsonl"
        for name, template, log, fixture in (
            ("claude", FAKE_CLAUDE, self.claude_log, FIXTURES / "claude_code_haiku_result.json"),
            ("codex", FAKE_CODEX, self.codex_log, FIXTURES / "codex_cli_terra_low.jsonl"),
        ):
            # A /bin/sh wrapper: the interpreter path may contain spaces, which a shebang line cannot carry.
            script = self.path / f"fake_{name}.py"
            script.write_text(template.format(log=str(log), fixture=str(fixture), chat=CHAT_REPLY))
            exe = self.bin / name
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            exe.chmod(0o755)
        self.logs: list[Path] = []

    def calls(self, log: Path) -> list[dict]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def spans(self) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("SELECT name, model, input_tokens, output_tokens, cache_write_tokens, cost_usd, attrs "
                             "FROM telemetry_spans WHERE trace_id='assistant' ORDER BY started_at").fetchall()
        return [dict(r) | {"attrs": json.loads(r["attrs"] or "{}")} for r in rows]

    @contextmanager
    def daemon(self, extra_env: dict[str, str] | None = None, token: str | None = None):
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "TMPDIR", "HOME") if name in os.environ}
        # Only the fakes: every PATH directory holding a real claude/codex is dropped, so no real CLI can run.
        system = [d for d in os.environ.get("PATH", "").split(os.pathsep)
                  if d and not any((Path(d) / n).exists() for n in ("claude", "codex"))]
        env["PATH"] = os.pathsep.join([str(self.bin), *system])
        env.update(extra_env or {})
        port = free_port()
        log_path = self.path / f"daemon-{port}.log"
        self.logs.append(log_path)
        with log_path.open("w+") as log, httpx2.Client(base_url=f"http://127.0.0.1:{port}", timeout=60,
                                                        trust_env=False) as http:
            proc = subprocess.Popen([sys.executable, "-m", "amberd.cli", "serve", "--db", str(self.db),
                                     "--config", str(self.config), "--mail-db", str(self.path / "mail.db"),
                                     "--port", str(port)], cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 20
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        if http.get("/health/ready").status_code == 200:
                            break
                    except httpx2.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    log.seek(0)
                    pytest.fail(log.read())
                if token:
                    http.headers["Authorization"] = f"Bearer {token}"
                yield http
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)


def chat(http, message="Hello"):
    response = http.post("/api/assistant/chat", json={"message": message, "page_context": {"view": "chat"}})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_switch_provider_live_test_button_and_spans(world):
    # The environment selects codex and carries a decoy key; the saved setting must win, and the key must never
    # reach the Claude CLI child.
    with world.daemon({"AMBER_ASSISTANT_PROVIDER": "codex", "ANTHROPIC_API_KEY": "decoy-env-value"}) as http:
        view = http.get(SETTINGS).json()
        assert view["active"] == {"provider": "codex", "model": "gpt-6.1-terra", "source": "environment",
                                  "updated_by": None, "updated_at": None}
        codex = next(c for c in view["connections"] if c["id"] == "codex")
        assert "gpt-6.1-sol" in codex["models"] and "gpt-6.2-sol" not in codex["models"]
        assert next(c for c in view["connections"] if c["id"] == "claude_cli")["models"] == [
            "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"]

        first = chat(http)
        assert first["provider"] == "codex" and first["model"] == "gpt-6.1-terra"

        saved = http.put(SETTINGS, json={"provider": "claude_cli", "model": "claude-haiku-5-5"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["active"]["provider"] == "claude_cli" and saved.json()["active"]["source"] == "settings"
        second = chat(http)  # same daemon process: no restart
        assert second["provider"] == "claude_cli" and second["model"] == "claude-haiku-5-5"
        assert second["text"] == CHAT_REPLY["text"] and "_usage" not in second

        tested = http.post(SETTINGS + "/test", json={"provider": "claude_cli", "model": "claude-sonnet-5-5"})
        assert tested.status_code == 200, tested.text
        result = tested.json()
        assert result["ok"] is True and result["error"] is None and result["latency_ms"] >= 0
        assert result["usage"] == {"input_tokens": 2, "output_tokens": 133, "cache_read_tokens": 0, "cache_write_tokens": 1172}
        assert result["login"] == {"checked": True, "logged_in": True, "detail": "Logged in."}
        assert "private-person" not in tested.text  # login outcome only, never the CLI's output

        codex_test = http.post(SETTINGS + "/test", json={"provider": "codex", "model": "gpt-6.1-sol"}).json()
        assert codex_test["ok"] is True and codex_test["usage"]["input_tokens"] == 26137 and codex_test["login"]["logged_in"]
        assert http.post(SETTINGS + "/test", json={"provider": "codex", "model": "gpt-6.2-sol"}).status_code == 422

        # Clearing the saved choice hands control back to the environment.
        back = http.put(SETTINGS, json={"provider": None}).json()
        assert back["active"]["provider"] == "codex" and back["active"]["source"] == "environment"
        assert chat(http)["provider"] == "codex"

    claude_calls = world.calls(world.claude_log)
    assert claude_calls, "the fake claude CLI was never called"
    for call in claude_calls:
        argv = call["argv"]
        assert "--bare" not in argv and call["api_key_in_env"] is False and call["cwd_files"] == []
        assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
        assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
        assert "--disable-slash-commands" in argv and argv[argv.index("--output-format") + 1] == "json"
    assert [c["model"] for c in claude_calls] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert [c["model"] for c in world.calls(world.codex_log)] == ["gpt-6.1-terra", "gpt-6.1-sol", "gpt-6.1-terra"]

    spans = world.spans()
    names = [s["name"] for s in spans]
    assert names == ["assistant.chat.codex", "assistant.chat.claude_cli", "assistant.connection_test.claude_cli",
                     "assistant.connection_test.codex", "assistant.chat.codex"], names
    claude_span = spans[1]
    assert claude_span["model"] == "claude-haiku-5-5" and claude_span["input_tokens"] == 2
    assert claude_span["attrs"]["provider"] == "claude_code" and claude_span["attrs"]["basis"] == "imputed"
    assert spans[0]["attrs"]["provider"] == "codex_cli" and spans[0]["output_tokens"] == 31
    assert all(s["attrs"]["basis"] == "imputed" and s["cost_usd"] > 0 for s in spans), spans


class AnthropicStub:
    def __init__(self):
        self.requests: list[dict] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append({"path": self.path, "headers": dict(self.headers), "model": body.get("model")})
                schema = json.dumps(body.get("output_config", {}))
                answer = CHAT_REPLY if "suggestions" in schema else {"ok": "yes"}
                out = json.dumps({"id": "msg_stub", "type": "message", "role": "assistant", "model": body.get("model"),
                                  "content": [{"type": "text", "text": json.dumps(answer)}], "stop_reason": "end_turn",
                                  "stop_sequence": None,
                                  "usage": {"input_tokens": 1200, "output_tokens": 80, "cache_read_input_tokens": 0,
                                            "cache_creation_input_tokens": 0}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_api_key_reaches_only_the_stub_and_the_0600_file(world):
    stub = AnthropicStub()
    responses: list[str] = []
    try:
        with world.daemon({"ANTHROPIC_BASE_URL": stub.url}) as http:
            def call(method, path, **kw):
                response = http.request(method, path, **kw)
                responses.append(response.text)
                return response

            assert call("GET", SETTINGS).json()["active"]["source"] is None
            saved = call("PUT", SETTINGS, json={"api_key": SENTINEL})
            assert saved.status_code == 200, saved.text
            card = next(c for c in saved.json()["connections"] if c["id"] == "anthropic_key")
            assert card["key"] == {"configured": True, "last4": SENTINEL[-4:]}
            assert call("PUT", SETTINGS, json={"provider": "anthropic_key", "model": "claude-sonnet-5-5"}).status_code == 200
            assert call("GET", SETTINGS).json()["available"] is True

            reply = call("POST", "/api/assistant/chat", json={"message": "Hi", "page_context": {}})
            assert reply.status_code == 200, reply.text
            assert reply.json()["provider"] == "anthropic_key" and reply.json()["model"] == "claude-sonnet-5-5"
            tested = call("POST", SETTINGS + "/test", json={"provider": "anthropic_key", "model": "claude-haiku-5-5"}).json()
            assert tested["ok"] is True and tested["usage"]["input_tokens"] == 1200
            assert tested["login"]["logged_in"] is True and SENTINEL[-4:] in tested["login"]["detail"]
            call("GET", "/api/assistant/autonomy")

            key_file = next(world.path.glob("amber-anthropic-key*.secret"))
            assert stat.S_IMODE(key_file.stat().st_mode) == 0o600 and key_file.read_text() == SENTINEL
            # anthropic SDK 2.x sends an explicit api_key as "Authorization: Bearer <key>".
            assert len(stub.requests) == 2, stub.requests
            assert all(r["headers"].get("Authorization") == f"Bearer {SENTINEL}" for r in stub.requests)
            assert all(SENTINEL not in json.dumps({k: v for k, v in r["headers"].items() if k != "Authorization"})
                       for r in stub.requests)
            assert [r["model"] for r in stub.requests] == ["claude-sonnet-5-5", "claude-haiku-5-5"]

            spans = world.spans()
            assert [s["name"] for s in spans] == ["assistant.chat.anthropic_key", "assistant.connection_test.anthropic_key"]
            assert spans[0]["attrs"]["provider"] == "anthropic" and spans[0]["attrs"]["basis"] == "billed"
            assert spans[0]["cost_usd"] and spans[0]["cost_usd"] > 0

            # The key can be replaced and removed.
            assert call("PUT", SETTINGS, json={"api_key": SENTINEL + "B"}).json()["connections"][1]["key"]["last4"] == "Q7xB"
            removed = call("PUT", SETTINGS, json={"remove_key": True}).json()
            assert removed["connections"][1]["key"] == {"configured": False, "last4": None} and removed["available"] is False
            assert not key_file.exists()
            failed = call("POST", SETTINGS + "/test", json={"provider": "anthropic_key"}).json()
            assert failed["ok"] is False and "No API key" in failed["error"]
    finally:
        stub.close()

    # Grep every file the daemon wrote (db, WAL, logs) and every response for the sentinel: nothing anywhere.
    hits = [p for p in world.path.rglob("*") if p.is_file() and SENTINEL.encode()[:30] in p.read_bytes()]
    assert hits == [], hits
    assert not any(SENTINEL[:30] in text for text in responses)


def test_non_admin_cannot_change_the_connection(tmp_path):
    from amberd.identity.models import Role
    from amberd.identity.store import IdentityStore

    world = World(tmp_path)
    ids = IdentityStore(tmp_path / "identity.db")
    try:
        tenant = ids.create_tenant("Test workspace")
        project = ids.create_project(tenant, "Project A")
        admin, reader = ids.create_user(tenant, "admin@example.invalid"), ids.create_user(tenant, "reader@example.invalid")
        ids.grant(tenant, admin, "*", Role.ADMIN)
        ids.grant(tenant, reader, project, Role.OPERATOR)
        admin_key, reader_key = ids.issue_api_key(tenant, admin), ids.issue_api_key(tenant, reader)
    finally:
        ids.close()
    with world.daemon({"AMBER_IDENTITY_DB": str(tmp_path / "identity.db")}) as http:
        reader_h, admin_h = {"Authorization": f"Bearer {reader_key}"}, {"Authorization": f"Bearer {admin_key}"}
        assert http.get(SETTINGS).status_code == 401
        assert http.get(SETTINGS, headers=reader_h).status_code == 200
        for body in ({"provider": "claude_cli"}, {"api_key": SENTINEL}):
            denied = http.put(SETTINGS, json=body, headers=reader_h)
            assert denied.status_code == 403, denied.text
        assert http.post(SETTINGS + "/test", json={"provider": "claude_cli"}, headers=reader_h).status_code == 403
        assert not list(tmp_path.glob("amber-anthropic-key*.secret"))
        ok = http.put(SETTINGS, json={"provider": "claude_cli", "model": "claude-opus-5-5"}, headers=admin_h)
        assert ok.status_code == 200, ok.text
        assert http.get(SETTINGS, headers=reader_h).json()["active"]["model"] == "claude-opus-5-5"


def test_chat_usage_appears_on_usage_and_spend(world):
    """Settings -> Usage & spend reads /v1/usage: the chat's tokens show there (static-token, whole-workspace view)."""
    with world.daemon({"AMBER_TOKEN": "local-test-token"}, token="local-test-token") as http:
        assert http.put(SETTINGS, json={"provider": "claude_cli", "model": "claude-haiku-5-5"}).status_code == 200
        chat(http)
        assert http.put(SETTINGS, json={"provider": "codex", "model": "gpt-6.1-terra"}).status_code == 200
        chat(http)
        report = http.get("/v1/usage", params={"from": "2026-01-01T00:00:00Z"})
        assert report.status_code == 200, report.text
        body = report.json()
        providers = {row["provider"]: row for row in body["by_provider"]}
        assert set(providers) == {"claude_code", "codex_cli"}
        assert providers["claude_code"]["input_tokens"] == 2 and providers["claude_code"]["output_tokens"] == 133
        assert body["totals"]["calls"] == 2 and body["totals"]["basis_calls"]["imputed"] == 2
        assert body["totals"]["imputed_usd"] > 0 and body["by_job"] == []
        models = {(row["model"], row["basis"]) for row in body["by_model"]}
        assert models == {("claude-haiku-5-5", "imputed"), ("gpt-6.1-terra", "imputed")}
