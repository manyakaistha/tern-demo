"""Read real usage rows through the amberd CLI, SQLite actor, and loopback HTTP auth."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from amber_harness.actor_context import ActorScope, acting_as
from amber_harness.engine import Engine
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amber_schemas.validate import contract_text
from amberd.identity.models import Role
from amberd.identity.store import IdentityStore

ROOT = Path(__file__).resolve().parents[1]
MODEL = "claude-sonnet-5-5"
WINDOW = {"from": "2026-12-01T00:00:00Z", "to": "2026-12-03T00:00:00Z"}
PRICES = "/v1/usage/prices"
REPORT = "/v1/usage"


def loopback_port():
    for port in range(19100, 19200):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("all usage test ports are in use")


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class World:
    def __init__(self, path):
        self.path = path
        self.db = path / "harness.db"
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript(contract_text("harness.sql"))
        self.config = path / "config"
        self.config.mkdir()
        shutil.copyfile(ROOT / "config/pricing.yaml", self.config / "pricing.yaml")
        self.identity_db = path / "identity.db"
        ids = IdentityStore(self.identity_db)
        try:
            self.tenant = ids.create_tenant("Test workspace")
            self.project = ids.create_project(self.tenant, "Project A")
            self.hidden_project = ids.create_project(self.tenant, "Project B")
            self.admin = ids.create_user(self.tenant, "admin@example.invalid")
            reader = ids.create_user(self.tenant, "reader@example.invalid")
            ids.grant(self.tenant, self.admin, "*", Role.ADMIN)
            ids.grant(self.tenant, reader, self.project, Role.OPERATOR)
            self.admin_key = ids.issue_api_key(self.tenant, self.admin)
            self.reader_key = ids.issue_api_key(self.tenant, reader)
            other = ids.create_tenant("Other workspace")
            other_project = ids.create_project(other, "Other project")
            other_admin = ids.create_user(other, "other@example.invalid")
            ids.grant(other, other_admin, other_project, Role.ADMIN)
            self.other_key = ids.issue_api_key(other, other_admin)

            self.jobs = asyncio.run(self.seed())
            for job, (tenant, project) in zip(self.jobs, [(self.tenant, self.project),
                                                         (self.tenant, self.hidden_project), (other, other_project)], strict=True):
                ids.register_resource("job", job, tenant, project)
        finally:
            ids.close()

    def __engine(self):
        return Engine(HarnessStore(self.db), handlers={}, pricing=Pricing.load(self.config / "pricing.yaml"))

    async def observe(self, engine, job, *, model=MODEL, replay=False):
        usage = SimpleNamespace(calls=1, models=[model], input_tokens=2000, cache_read_tokens=1000,
                                cache_write_tokens=400, output_tokens=100, reasoning_tokens=30,
                                provider="claude_code", subscription=True, reported_cost_usd=0.012, replay=replay)
        with acting_as(ActorScope(f"user:{self.admin}", self.tenant, self.project)):
            await engine.spans.observe_llm(job, "planner.goal", usage, 10)

    async def seed(self):
        engine = self.__engine()
        try:
            jobs = []
            for label in ("Visible job", "Other project job", "Other workspace job"):
                job, _ = await engine.create_job(goal_text=label, client_request_id=label,
                                                 goal_spec={"job_type": "generic", "objective": label})
                jobs.append(job)
            await self.observe(engine, jobs[0])

            def write(c):
                c.execute("UPDATE telemetry_spans SET started_at='2026-12-01T10:19:00.000000Z'")
                rows = [
                    ("billed", jobs[0], "LLM", "anthropic.messages", MODEL, 1000, 500, 200, 300, 0.00555,
                     "2026-12-01T00:00:00Z", "OK", {"reasoning_tokens": 70}),
                    ("reported", jobs[0], "MCP_CALL", "specialist/tool", None, 0, 0, 0, 0, 0,
                     "2026-12-01T10:25:00Z", "ERROR", {"specialist_usage": {"llm_calls": 1, "models": ["reported-model"],
                         "provider": "openai", "reported_cost_usd": 0.09, "input_tokens": 100, "output_tokens": 50}}),
                    ("replay", jobs[0], "LLM", "offline", MODEL, 300, 100, 20, 40, 5.0,
                     "2026-12-02T02:00:00Z", "OK", {"replayed": True, "reasoning_tokens": 5}),
                    ("unpriced", jobs[0], "LLM", "groq.chat", "missing-model", 90, 0, 0, 10, 0,
                     "2026-12-02T02:10:00Z", "OK", {"cost_unavailable": True}),
                    ("specialist", jobs[0], "MCP_CALL", "specialist/anthropic", None, 0, 0, 0, 0, 0,
                     "2026-12-02T02:30:00Z", "OK", {"specialist_usage": {"llm_calls": 2, "models": [MODEL],
                         "cost_usd": 0.0003, "input_tokens": 100, "output_tokens": 10}}),
                    ("upper", jobs[0], "LLM", "anthropic.messages", MODEL, 1, 0, 0, 0, 10.0,
                     WINDOW["to"], "OK", {}),
                    ("hidden", jobs[1], "LLM", "anthropic.messages", MODEL, 100, 0, 0, 0, 0.0002,
                     "2026-12-02T02:40:00Z", "OK", {}),
                    ("other", jobs[2], "LLM", "anthropic.messages", MODEL, 200, 0, 0, 0, 0.0004,
                     "2026-12-02T02:40:00Z", "OK", {}),
                ]
                c.executemany(
                    "INSERT INTO telemetry_spans (span_id,trace_id,span_kind,name,model,input_tokens,cache_read_tokens,"
                    "cache_write_tokens,output_tokens,cost_usd,started_at,status,attrs) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(*row[:-1], json.dumps(row[-1])) for row in rows],
                )

            await engine.store.tx(write)
            return jobs
        finally:
            await engine.close()

    async def record_after_update(self):
        engine = self.__engine()
        try:
            await self.observe(engine, self.jobs[0], model="my-alias")
            await self.observe(engine, self.jobs[0], replay=True)
        finally:
            await engine.close()

    @contextmanager
    def daemon(self, *, auth=True):
        # Only local identity keys created in memory by this fixture are available to the daemon.
        env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "TMPDIR") if name in os.environ}
        if auth:
            env["AMBER_IDENTITY_DB"] = str(self.identity_db)
        port = loopback_port()
        with (self.path / f"daemon-{port}.log").open("w+") as log, httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False
        ) as http:
            proc = subprocess.Popen([sys.executable, "-m", "amberd.cli", "serve",
                                     "--db", str(self.db), "--config", str(self.config),
                                     "--mail-db", str(self.path / "mail.db"), "--port", str(port)],
                                    cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 15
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
                yield http
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_usage_window_and_scoping(world):
    with world.daemon() as http:
        assert http.get(REPORT).status_code == 401
        assert http.get(PRICES).status_code == 401
        assert http.get(REPORT, params=WINDOW | {"bucket": "week"}, headers=bearer(world.admin_key)).status_code == 422
        assert http.get(REPORT, params=WINDOW | {"project": world.hidden_project},
                        headers=bearer(world.reader_key)).status_code == 403
        response = http.get(REPORT, params=WINDOW | {"bucket": "hour"}, headers=bearer(world.reader_key))
        assert response.status_code == 200, response.text
        report = response.json()
        totals = report["totals"]
        assert report["window"] == WINDOW | {"bucket": "hour"}
        assert {k: totals[k] for k in ("calls", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
                                      "reasoning_tokens", "total_tokens", "replay_calls", "unpriced_calls", "error_calls")} == {
            "calls": 7, "input_tokens": 3290, "cache_read_tokens": 1500, "cache_write_tokens": 600, "output_tokens": 470,
            "reasoning_tokens": 100, "total_tokens": 5860, "replay_calls": 1, "unpriced_calls": 1, "error_calls": 1,
        }
        assert totals["cost_usd"] == 0.01195
        assert totals["imputed_usd"] == 0.0061 and totals["billed_usd"] == 0.00585 and totals["reported_usd"] == 0.102
        assert totals["cost_by_type"] == {"input": 0.0062, "cache_read": 0.00015, "cache_write": 0.0015, "cache_write_1h": 0.0, "output": 0.0041}
        assert totals["cache_savings_usd"] == 0.00285
        assert totals["cache_hit_rate"] == pytest.approx(1500 / 5390)
        assert totals["recorded_total_tokens"] == 460 and totals["recorded_reasoning_tokens"] == 5
        assert [job["job_id"] for job in report["by_job"]] == [world.jobs[0]]
        assert report["by_job"][0]["project"] == world.project and report["by_job"][0]["title"] == "Visible job"
        assert {(s["bucket_start"], s["provider"], s["calls"], s["cost_usd"]) for s in report["series"]} == {
            ("2026-12-01T00:00:00Z", "anthropic", 1, 0.00555), ("2026-12-01T10:00:00Z", "claude_code", 1, 0.0061),
            ("2026-12-01T10:00:00Z", "openai", 1, 0.0), ("2026-12-02T02:00:00Z", "replay", 1, 0.0),
            ("2026-12-02T02:00:00Z", "groq", 1, None), ("2026-12-02T02:00:00Z", "anthropic", 2, 0.0003),
        }
        assert [(m["basis"], m["cost_usd"], m["priced"]) for m in report["by_model"] if m["model"] == "missing-model"] == [
            ("unpriced", None, False)]
        assert report["unpriced"] == [{"model": "missing-model", "provider": "groq", "calls": 1, "total_tokens": 100}]
        assert {m["basis"] for m in report["by_model"]} == {"billed", "imputed", "reported", "replay", "unpriced"}

        admin = http.get("/api" + REPORT, params=WINDOW, headers=bearer(world.admin_key)).json()
        assert sorted(j["job_id"] for j in admin["by_job"]) == sorted(world.jobs[:2])
        assert {s["bucket_start"] for s in admin["series"]} == {"2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"}
        other = http.get(REPORT, params=WINDOW, headers=bearer(world.other_key)).json()
        assert [j["job_id"] for j in other["by_job"]] == [world.jobs[2]]
        filtered = http.get(REPORT, params=WINDOW | {"provider": "claude_code", "model": MODEL},
                            headers=bearer(world.admin_key)).json()
        assert filtered["totals"]["calls"] == 1 and filtered["totals"]["cost_usd"] == 0.0061
        empty = http.get(REPORT, params=WINDOW | {"to": WINDOW["from"]}, headers=bearer(world.admin_key)).json()
        assert all(empty[k] == [] for k in ("by_model", "by_provider", "series", "by_job", "unpriced"))
        assert empty["totals"]["cost_by_type"] == dict.fromkeys(("input", "output", "cache_read", "cache_write", "cache_write_1h"), 0.0)
        assert empty["totals"]["calls"] == empty["totals"]["total_tokens"] == empty["totals"]["cost_usd"] == 0

    with world.daemon(auth=False) as http:
        assert http.get(REPORT).status_code == 401
        assert http.get(PRICES).status_code == 401


def test_prices_persist_and_reprice_imputed_usage(world):
    admin, reader = bearer(world.admin_key), bearer(world.reader_key)
    rates = {"input": 4, "output": 10, "cache_read": 0.1, "cache_write": 8, "cache_write_1h": 12}
    update = {"models": {MODEL: rates}, "mappings": {"my-alias": MODEL}}
    with world.daemon() as http:
        base = http.get(PRICES, headers=reader).json()
        assert base["models"][MODEL]["source"] == "file" and base["models"][MODEL]["cache_write"] == 2.5
        assert http.put(PRICES, json=update, headers=reader).status_code == 403
        assert http.put(PRICES, json={"models": {MODEL: rates | {"cache_write": -1}}}, headers=admin).status_code == 422
        assert http.put(PRICES, json={"models": {MODEL: rates | {"cache_write_1h": -1}}}, headers=admin).status_code == 422
        assert http.put(PRICES, json={"mappings": {"a": "b", "b": "a"}}, headers=admin).status_code == 422
        response = http.put(PRICES, json=update, headers=admin)
        assert response.status_code == 200, response.text
        updated = response.json()
        assert updated["pricing_version"] == base["pricing_version"] + "+overrides-1"
        assert updated["models"][MODEL] == rates | {"source": "override", "source_note": "Workspace override"}
        assert updated["mappings"] == {"my-alias": MODEL}
        assert http.put(PRICES, json=update, headers=admin).json() == updated
        assert http.get(PRICES, headers=bearer(world.other_key)).json() == base
        report = http.get(REPORT, params=WINDOW, headers=reader).json()
        assert report["pricing_version"] == updated["pricing_version"] and report["imputed_at_current_prices"]
        assert report["totals"]["imputed_usd"] == 0.0123 and report["totals"]["billed_usd"] == 0.00585
        assert report["totals"]["cache_savings_usd"] == 0.00485

    asyncio.run(world.record_after_update())
    with world.daemon() as http:
        assert http.get(PRICES, headers=reader).json() == updated
        with closing(sqlite3.connect(world.db)) as c:
            obs = c.execute("SELECT cost_usd, attrs FROM telemetry_spans WHERE name='planner.goal' ORDER BY started_at").fetchall()
            audit = c.execute("SELECT revision, actor, models, mappings FROM usage_price_overrides").fetchall()
        assert [cost for cost, _ in obs] == [0.0061, 0.0123, 0.0]
        assert json.loads(obs[1][1])["pricing_version"] == updated["pricing_version"]
        assert json.loads(obs[2][1])["recorded_output_tokens"] == 100
        assert len(audit) == 1 and audit[0][:2] == (1, f"user:{world.admin}")
        assert json.loads(audit[0][2]) == update["models"] and json.loads(audit[0][3]) == update["mappings"]
        reset = http.put(PRICES, json={"reset": [MODEL, "my-alias"]}, headers=admin).json()
        assert reset == base | {"pricing_version": base["pricing_version"] + "+overrides-2"}


def test_invalid_price_updates_are_422_and_leave_catalog_unchanged(world):
    rates = {"input": 1, "output": 2, "cache_read": 0.1}
    with world.daemon() as http:
        headers = bearer(world.admin_key)
        before = http.get(PRICES, headers=headers).json()
        for rate in (-1, True, "1", None, [], {}):
            response = http.put(PRICES, json={"models": {MODEL: rates | {"input": rate}}}, headers=headers)
            assert response.status_code == 422, (rate, response.text)
        for rate in ("NaN", "Infinity", "-Infinity", "1e999"):
            response = http.put(PRICES, content='{"models":{"' + MODEL + '":{"input":' + rate
                                + ',"output":2,"cache_read":0.1}}}', headers=headers)
            assert response.status_code == 422, (rate, response.text)
        for body in ("{", "[]", "null", '{"models":{" ":{}}}'):
            response = http.put(PRICES, content=body, headers=headers)
            assert response.status_code == 422, (body, response.text)
        assert http.get(PRICES, headers=headers).json() == before


def test_story_export_requires_job_read_access(world):
    with world.daemon() as http:
        for suffix in ("", "?format=html"):
            path = f"/api/jobs/{world.jobs[0]}/story{suffix}"
            assert http.get(path).status_code == 401
            visible = http.get(path, headers=bearer(world.reader_key))
            assert visible.status_code == 200, visible.text
            assert "Visible job" in visible.text and "Other project job" not in visible.text
            assert "Other workspace job" not in visible.text
            assert http.get(f"/api/jobs/{world.jobs[1]}/story{suffix}",
                            headers=bearer(world.reader_key)).status_code == 403
            assert http.get(f"/api/jobs/{world.jobs[2]}/story{suffix}",
                            headers=bearer(world.admin_key)).status_code == 404
            assert http.get(path, headers=bearer(world.other_key)).status_code == 404
