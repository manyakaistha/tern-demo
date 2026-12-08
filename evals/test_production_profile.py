"""Production admission and identity checks against real local subprocesses and HTTP."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from urllib import error, request
import pytest
import yaml
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from amber_connectors_sdk.proc import terminate_tree
from amber_specialist_common.testing import ServerProc as SpecialistProc
from amberd.identity.models import Role
from amberd.identity.store import IdentityStore

ROOT = Path(__file__).resolve().parents[1]


class Response:
    def __init__(self, response):
        self.status_code = response.status
        self.text = response.read().decode()

    def json(self):
        return json.loads(self.text)


class Http:
    @staticmethod
    def get(url, headers=None, timeout=5):
        try:
            return Response(request.urlopen(request.Request(url, headers=headers or {}), timeout=timeout))
        except error.HTTPError as exc:
            return Response(exc)

    @staticmethod
    def post(url, json, headers=None):
        data = __import__("json").dumps(json).encode()
        req = request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            return Response(request.urlopen(req, timeout=5))
        except error.HTTPError as exc:
            return Response(exc)


httpx = Http()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(("AMBER_", "VITE_"))
            and k not in {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"}}


def cli(args, env):
    return subprocess.run([sys.executable, "-m", "amberd.cli", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=40)


def wait_http(url, proc):
    end = time.monotonic() + 35
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"daemon exited before ready: {proc.returncode}")
        try:
            if httpx.get(url + "/health/live", timeout=0.5).status_code == 200:
                return
        except (error.URLError, TimeoutError):
            pass
        time.sleep(.1)
    raise AssertionError("daemon did not start")


def test_production_admission_and_http(tmp_path):
    base_env = clean_env()
    daemon_port = port()
    origin = f"http://127.0.0.1:{daemon_port}"
    ui_port = port()
    ui_origin = f"http://127.0.0.1:{ui_port}"
    state = tmp_path / "state"
    init = cli(["bootstrap", "--state-dir", str(state), "--tenant-name", "Test tenant", "--project-name", "Test project",
                "--admin-subject", "tester@example.invalid", "--public-url", ui_origin], base_env)
    assert init.returncode == 0, init.stderr
    meta = json.loads(init.stdout)
    credential_file = Path(meta["credential_file"])
    environment_file = Path(meta["environment_file"])
    secret = credential_file.read_text().strip()
    assert secret and secret not in init.stdout and secret not in init.stderr
    if os.name != "nt":
        assert state.stat().st_mode & 0o777 == 0o700
        for file in (credential_file, environment_file, state / "identity.db"):
            assert file.stat().st_mode & 0o777 == 0o600
    env = base_env | {line.split("=", 1)[0]: json.loads(line.split("=", 1)[1])
                      for line in environment_file.read_text().splitlines()}
    env["AMBER_HEALTH_PROBE_SECONDS"] = "0.2"
    assert env["AMBER_VAULT_KEYS"] not in init.stdout + init.stderr
    config = tmp_path / "config"
    shutil.copytree(ROOT / "config", config)
    doc = SpecialistProc("mcp_doc_parser", tmp_path)
    doc.start()
    try:
        cfg = yaml.safe_load((config / "servers.yaml").read_text())
        row = next(s for s in cfg["servers"] if s["server"] == "mcp-doc-parser")
        row.update(enabled=True, url=doc.url, failure_threshold=1, breaker_seconds=1)
        (config / "servers.yaml").write_text(yaml.safe_dump(cfg))
        options = ["--db", str(state / "harness.db"), "--blob-dir", str(state / "blobs"), "--config", str(config)]
        checked = cli(["check", *options], env)
        assert checked.returncode == 0, checked.stderr
        assert json.loads(checked.stdout)["required_servers"] == ["mcp-doc-parser"]
        for changed, extra in [({"AMBER_IDENTITY_DB": ""}, []), ({"AMBER_TOKEN": "forbidden"}, []),
                               ({}, ["--clock-file", str(tmp_path / "clock")]), ({}, ["--eval-fixtures"]),
                               ({"AMBER_REQUIRED_SERVERS": "missing"}, []),
                               ({"AMBER_CHAOS_KILL": "after_send@remind:V-B"}, [])]:
            refused_port = port()
            refused = cli(["serve", *options, "--port", str(refused_port), *extra], env | changed)
            assert refused.returncode == 2 and "PRODUCTION_CONFIG" in refused.stderr
            with socket.socket() as sock:
                assert sock.connect_ex(("127.0.0.1", refused_port)) != 0
        store = IdentityStore(str(state / "identity.db"))
        try:
            tenant2 = store.create_tenant("Other")
            project2 = store.create_project(tenant2, "Private")
            user2 = store.create_user(tenant2, "other@example.invalid")
            store.grant(tenant2, user2, project2, Role.ADMIN)
            key2 = store.issue_api_key(tenant2, user2, ttl_seconds=3600)
        finally:
            store.close()
        log = (tmp_path / "daemon.log").open("w+")
        proc = subprocess.Popen([sys.executable, "-m", "amberd.cli", "serve", *options, "--port", str(daemon_port),
                                 "--economics-dir", str(state / "economics")], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            wait_http(origin, proc)
            assert httpx.get(origin + "/health/live").json() == {"status": "live"}
            ready = httpx.get(origin + "/health/ready")
            assert ready.status_code == 200 and ready.json() == {"status": "ready"}
            assert httpx.get(origin + "/api/jobs").status_code == 401
            assert httpx.post(origin + "/mcp", json={}).status_code == 401
            assert httpx.get(origin + "/api/session", headers={"Authorization": "Bearer invalid"}).status_code == 401
            h = {"Authorization": f"Bearer {secret}"}
            session = httpx.get(origin + "/api/session", headers=h)
            assert session.status_code == 200, session.text
            body = session.json()
            assert body["authenticated"] and body["tenant_id"] == meta["tenant_id"]
            assert [p["project_id"] for p in body["projects"]] == [meta["project_id"]]
            assert secret not in session.text
            other = httpx.get(origin + "/api/session", headers={"Authorization": f"Bearer {key2}"}).json()
            assert other["tenant_id"] == tenant2 and [p["project_id"] for p in other["projects"]] == [project2]
            assert httpx.get(origin + "/api/jobs", headers=h).status_code == 200
            rotated_path = tmp_path / "rotated.key"
            issued = cli(["issue-key", "--identity-db", str(state / "identity.db"), "--tenant-id", meta["tenant_id"],
                          "--user-id", meta["admin_user_id"], "--out", str(rotated_path), "--ttl-days", "1"], env)
            assert issued.returncode == 0, issued.stderr
            new_key = rotated_path.read_text().strip()
            new_h = {"Authorization": f"Bearer {new_key}"}
            assert httpx.get(origin + "/api/session", headers=new_h).status_code == 200
            revoked = cli(["revoke-key", "--identity-db", str(state / "identity.db"),
                           "--key-id", json.loads(issued.stdout)["key_id"]], env)
            assert revoked.returncode == 0, revoked.stderr
            assert httpx.get(origin + "/api/session", headers=new_h).status_code == 401
            assert httpx.get(origin + "/api/operations", headers=h).status_code == 200

            async def create_job():
                transport = httpx2.AsyncClient(headers={"Authorization": f"Bearer {secret}",
                                                        "X-Amber-Project": meta["project_id"]}, timeout=20)
                async with Client(streamable_http_client(origin + "/mcp", http_client=transport)) as client:
                    result = await client.call_tool("create_procurement_job", {"goal_text": "Investigate site deliveries",
                                                                               "client_request_id": "profile-e2e"})
                    return result.structured_content
            created = asyncio.run(create_job())
            assert created["status"] != "ERROR", created
            job = created["result"]["job_id"]
            incident_result = httpx.get(origin + f"/api/jobs/{job}/reliability", headers=h)
            assert incident_result.status_code == 200
            incidents = incident_result.json()["incidents"]
            assert incidents
            incident_id = incidents[0]["incident_id"]
            ack_path = origin + f"/api/jobs/{job}/incidents/{incident_id}/ack"
            ack = httpx.post(ack_path, {"comment": "Reviewing", "actor": "spoofed"}, headers=h)
            assert ack.status_code == 200, ack.text
            assert ack.json()["incident"]["acknowledged_by"] == body["actor"]
            assert ack.json()["acknowledgement_is_resolution"] is False
            other_h = {"Authorization": f"Bearer {key2}"}
            assert httpx.get(origin + f"/api/jobs/{job}/reliability", headers=other_h).status_code in (403, 404)
            assert httpx.post(ack_path, {"comment": "wrong tenant"}, headers=other_h).status_code in (403, 404)
            assert job not in httpx.get(origin + "/api/jobs", headers=other_h).text
            assert httpx.get(origin + "/api/jobs", headers=h | {"Origin": "https://evil.invalid"}).status_code == 403
            assert httpx.get(origin + "/api/jobs", headers=h | {"Host": "evil.invalid"}).status_code == 400
            vite = ROOT / "apps/mission_control/node_modules/.bin/vite"
            playwright = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright-core"
            browser_report = tmp_path / "browser-verification.json"
            browser_available = vite.exists() and playwright.exists() and Path("/usr/bin/chromium").exists()
            browser_report.write_text(json.dumps({"browser_verification": "NOT_RUN"}))
            if os.environ.get("AMBER_REQUIRE_BROWSER") == "1":
                assert browser_available, f"browser tooling unavailable: {browser_report}"
            if browser_available:
                ui = subprocess.Popen([str(vite), "--host", "127.0.0.1", "--port", str(ui_port), "--strictPort"],
                                      cwd=ROOT / "apps/mission_control", env=base_env | {"VITE_AMBERD_URL": origin},
                                      stdout=log, stderr=log)
                try:
                    deadline = time.monotonic() + 20
                    while True:
                        try:
                            if httpx.get(ui_origin, timeout=.5).status_code == 200:
                                break
                        except (error.URLError, TimeoutError):
                            pass
                        assert time.monotonic() < deadline and ui.poll() is None, "UI did not start"
                        time.sleep(.1)
                    report = tmp_path / "browser-proof.json"
                    browser = subprocess.run([sys.executable, str(ROOT / "scripts/verify_session.py"), "--url", ui_origin,
                                              "--credential-file", str(credential_file), "--out", str(report)],
                                             cwd=ROOT, env=base_env, capture_output=True, text=True, timeout=180)
                    assert browser.returncode == 0, browser.stdout + browser.stderr
                    assert json.loads(report.read_text())["status"] == "PASSED"
                    browser_report.write_text(json.dumps({"browser_verification": "VERIFIED", "proof": str(report)}))
                finally:
                    terminate_tree(ui)
                    ui.wait(20)
            print(f"browser verification evidence: {browser_report}")
            doc.stop()
            deadline = time.monotonic() + 20
            while httpx.get(origin + "/health/ready", timeout=5).status_code != 503:
                assert time.monotonic() < deadline, "readiness did not detect service outage"
                time.sleep(.3)
            doc.start()
            deadline = time.monotonic() + 20
            while httpx.get(origin + "/health/ready", timeout=5).status_code != 200:
                assert time.monotonic() < deadline, "readiness did not recover after service restart"
                time.sleep(.3)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
            rc = proc.wait(30)
            log.flush()
            log.seek(0)
            shutdown_log = log.read()
            log.close()
        assert rc == 0, shutdown_log
        assert "amberd shutdown complete" in shutdown_log
        assert "Traceback (most recent call last)" not in shutdown_log
        from amber_harness.store import HarnessStore
        reclaimed = HarnessStore(state / "harness.db")
        reclaimed.close()
        # A configured required endpoint that cannot be pinned must fail before binding.
        doc.stop()
        failure_port = port()
        missing = cli(["serve", *options, "--port", str(failure_port)], env)
        assert missing.returncode == 2 and "must pin" in missing.stderr
        with socket.socket() as sock:
            assert sock.connect_ex(("127.0.0.1", failure_port)) != 0
        # Development remains open locally with all default services disabled.
        dev_port = port()
        dev_url = f"http://127.0.0.1:{dev_port}"
        dev_log = (tmp_path / "development.log").open("w+")
        dev = subprocess.Popen([sys.executable, "-m", "amberd.cli", "serve", "--db", str(tmp_path / "dev.db"),
                                "--blob-dir", str(tmp_path / "dev-blobs"), "--config", str(ROOT / "config"),
                                "--mail-db", str(tmp_path / "dev-mail.db"), "--port", str(dev_port)],
                               cwd=ROOT, env=base_env, stdout=dev_log, stderr=dev_log)
        try:
            wait_http(dev_url, dev)
            assert httpx.get(dev_url + "/api/session").json()["mode"] == "development"
            assert httpx.get(dev_url + "/api/jobs").status_code == 200
        finally:
            terminate_tree(dev)
            dev.wait(20)
            dev_log.close()
    finally:
        doc.stop()
