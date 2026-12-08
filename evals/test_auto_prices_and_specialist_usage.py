"""End-to-end verification for automatic LiteLLM pricing and specialist usage span propagation.

Runs real ``amberd`` and real ``mcp-spec-compliance`` HTTP subprocesses on loopback ports
20300-20399 only, with zero real model calls, zero metered API keys, and zero network access.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml
from amber_connectors_sdk.blobs import BlobStore
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.outbound import outbound_handlers
from amber_harness.price_sync import AutoPriceCatalog, save_cached_catalog
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amber_schemas.validate import contract_text
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.llm import MODEL, request_key
from amber_specialist_common.sources import SourceSet, render_units
from amberd.identity.models import Role
from amberd.identity.store import IdentityStore
from mcp_spec_compliance.claude_impl import REQ_SYSTEM, req_schema

ROOT = Path(__file__).resolve().parents[1]
LITELLM_FIXTURE = ROOT / "evals" / "fixtures" / "litellm_prices_2026-12-08.json"
PORT_MIN, PORT_MAX = 20300, 20399
_USED_PORTS: set[int] = set()


def alloc_port() -> int:
    """Allocate an unused loopback port strictly within 20300-20399."""
    for port in range(PORT_MIN, PORT_MAX + 1):
        if port in _USED_PORTS:
            continue
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            _USED_PORTS.add(port)
            return port
    raise RuntimeError("all ports in 20300-20399 are in use")


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal child env with no metered API keys."""
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR", "HOME") if k in os.environ}
    if extra:
        env.update(extra)
    return env


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def write_servers_yaml(config_dir: Path, entries: list[dict[str, Any]]) -> None:
    (config_dir / "servers.yaml").write_text(yaml.safe_dump({"servers": entries}, sort_keys=False), encoding="utf-8")


def wait_port(port: int, proc: subprocess.Popen[Any], log_file: Any, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    log_file.seek(0)
    pytest.fail(f"process on port {port} did not become ready:\n{log_file.read()}")


def wait_http_ready(http: httpx2.Client, proc: subprocess.Popen[Any], log_file: Any, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            if http.get("/health/ready").status_code == 200:
                return
        except httpx2.TransportError:
            pass
        time.sleep(0.05)
    log_file.seek(0)
    pytest.fail(f"amberd did not become ready:\n{log_file.read()}")


def wait_job_terminal(db: Path, job_id: str, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with closing(sqlite3.connect(db)) as c:
            row = c.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row and row[0] in ("SUCCEEDED", "FAILED", "CANCELLED", "WAITING_HUMAN"):
                return str(row[0])
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach a terminal state within {timeout}s")


@contextmanager
def run_specialist(module: str, *, port: int, log_path: Path, env: dict[str, str]):
    with log_path.open("w+") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", module, "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, env=env, stdout=log, stderr=log,
        )
        try:
            wait_port(port, proc, log)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@contextmanager
def run_amberd(*, db: Path, blob_dir: Path, config_dir: Path, mail_db: Path, port: int, log_path: Path, env: dict[str, str]):
    with log_path.open("w+") as log, httpx2.Client(
        base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False
    ) as http:
        proc = subprocess.Popen(
            [sys.executable, "-m", "amberd.cli", "serve",
             "--db", str(db), "--blob-dir", str(blob_dir), "--config", str(config_dir),
             "--mail-db", str(mail_db), "--port", str(port)],
            cwd=ROOT, env=env, stdout=log, stderr=log,
        )
        try:
            wait_http_ready(http, proc, log)
            yield http
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def setup_identity(path: Path) -> tuple[Path, dict[str, str]]:
    id_db = path / "identity.db"
    ids = IdentityStore(id_db)
    try:
        tenant = ids.create_tenant("Workspace A")
        project = ids.create_project(tenant, "Project A")
        admin = ids.create_user(tenant, "admin@example.invalid")
        ids.grant(tenant, admin, "*", Role.ADMIN)
        admin_key = ids.issue_api_key(tenant, admin)

        other_tenant = ids.create_tenant("Workspace B")
        other_project = ids.create_project(other_tenant, "Project B")
        other_admin = ids.create_user(other_tenant, "other@example.invalid")
        ids.grant(other_tenant, other_admin, other_project, Role.ADMIN)
        other_key = ids.issue_api_key(other_tenant, other_admin)
        return id_db, {
            "tenant": tenant, "project": project, "admin": admin, "admin_key": admin_key,
            "other_tenant": other_tenant, "other_project": other_project, "other_key": other_key,
        }
    finally:
        ids.close()


def seed_spec_job(db: Path, blob_dir: Path, config_dir: Path, spec_ref: str, *, job_key: str,
                  id_db: Path, tenant: str, project: str) -> str:
    async def _seed() -> str:
        eng = Engine(HarnessStore(db, blob_dir=blob_dir), handlers=outbound_handlers({}),
                     pricing=Pricing.load(config_dir / "pricing.yaml"))
        try:
            job_id, _ = await eng.create_job(
                goal_text=f"Extract spec {job_key}",
                client_request_id=job_key,
                goal_spec={"job_type": "generic", "objective": f"Extract spec {job_key}"},
            )
            await eng.submit_plan(job_id, {
                "nodes": [{
                    "id": "extract_spec",
                    "type": "mcp.call",
                    "max_attempts": 1,
                    "params": {
                        "server": "mcp-spec-compliance",
                        "tool": "extract_requirements",
                        "args": {"spec_ref": spec_ref},
                    },
                }],
            })
            return job_id
        finally:
            await eng.close()

    job_id = asyncio.run(_seed())
    ids = IdentityStore(id_db)
    try:
        ids.register_resource("job", job_id, tenant, project)
    finally:
        ids.close()
    return job_id


def make_spec_doc_and_response() -> tuple[dict[str, Any], dict[str, Any]]:
    doc = (
        T.Doc("spec_26_24_13")
        .block(1, "SECTION 26 24 13 - SWITCHBOARDS Revision A")
        .block(1, "2.1.A Interrupting Rating: minimum 65 kAIC at 480V [R-01] [CRITICAL]")
        .block(1, "2.1.B Main Bus Ampacity: minimum 3000 A [R-02] [CRITICAL]")
        .build()
    )
    response = {
        "requirements": [
            {
                "clause": "2.1.A",
                "req_id": "R-01",
                "param": "interrupting_rating_kA_480V",
                "value_text": "minimum 65 kAIC at 480V",
                "op": ">=",
                "critical": True,
                "unit_id": "d0/b1",
                "quote": "2.1.A Interrupting Rating: minimum 65 kAIC at 480V [R-01] [CRITICAL]",
            },
            {
                "clause": "2.1.B",
                "req_id": "R-02",
                "param": "main_bus_ampacity_A",
                "value_text": "minimum 3000 A",
                "op": ">=",
                "critical": True,
                "unit_id": "d0/b2",
                "quote": "2.1.B Main Bus Ampacity: minimum 3000 A [R-02] [CRITICAL]",
            },
        ]
    }
    return doc, response


# ============================================================================================= 1. Replay specialist e2e
def test_real_amberd_and_specialist_replay_recording_usage(tmp_path: Path) -> None:
    """Real amberd + real mcp-spec-compliance served from a replay recording in tmp_path."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copyfile(ROOT / "config/pricing.yaml", config_dir / "pricing.yaml")
    shutil.copytree(ROOT / "config/templates", config_dir / "templates")

    blob_dir = tmp_path / "blobs"
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    db = tmp_path / "harness.db"
    id_db, ids = setup_identity(tmp_path)

    store = BlobStore(blob_dir)
    spec_doc, llm_response = make_spec_doc_and_response()
    spec_ref = put_json(store, spec_doc)

    # Create the exact replay recording in tmp_path (zero real model calls).
    src = SourceSet([spec_doc], [spec_ref])
    messages = [{"role": "user", "content": f"SPEC\n{render_units(src)}"}]
    cache_key = request_key(MODEL, REQ_SYSTEM, messages, req_schema())
    recorded_usage = {
        "calls": 1,
        "input_tokens": 1200,
        "cache_read_tokens": 450,
        "cache_write_tokens": 200,
        "output_tokens": 180,
        "reasoning_tokens": 35,
        "models": [MODEL],
        "provider": "anthropic",
    }
    (replay_dir / f"{cache_key}.json").write_text(
        json.dumps({"key": cache_key, "provider": "anthropic", "model": MODEL,
                    "response": llm_response, "usage": recorded_usage}, sort_keys=True),
        encoding="utf-8",
    )

    spec_port = alloc_port()
    amberd_port = alloc_port()
    write_servers_yaml(config_dir, [{
        "server": "mcp-spec-compliance",
        "kind": "specialist",
        "url": f"http://127.0.0.1:{spec_port}/mcp",
        "enabled": True,
        "timeout_s": 30,
    }])

    job_id = seed_spec_job(db, blob_dir, config_dir, spec_ref, job_key="replay-spec-1",
                           id_db=id_db, tenant=ids["tenant"], project=ids["project"])

    spec_env = clean_env({
        "AMBER_BLOB_DIR": str(blob_dir),
        "AMBER_CONFIG_DIR": str(config_dir),
        "AMBER_SPEC_EXTRACTOR": "claude",
        "AMBER_LLM_REPLAY_DIR": str(replay_dir),
    })
    amberd_env = clean_env({
        "AMBER_IDENTITY_DB": str(id_db),
        "AMBER_AUTO_PRICES": "0",
    })

    with (
        run_specialist("mcp_spec_compliance", port=spec_port, log_path=tmp_path / "spec.log", env=spec_env),
        run_amberd(db=db, blob_dir=blob_dir, config_dir=config_dir, mail_db=tmp_path / "mail.db",
                   port=amberd_port, log_path=tmp_path / "amberd.log", env=amberd_env) as http,
    ):
        status = wait_job_terminal(db, job_id)
        assert status == "SUCCEEDED"

        resp = http.get(
            "/v1/usage",
            params={"from": "2020-01-01T00:00:00Z", "to": "2035-01-01T00:00:00Z", "bucket": "day"},
            headers=bearer(ids["admin_key"]),
        )
        assert resp.status_code == 200, resp.text
        report = resp.json()

    totals = report["totals"]
    assert totals["calls"] == 1
    assert totals["replay_calls"] == 1
    assert totals["cost_usd"] == 0.0
    assert totals["input_tokens"] == 0
    assert totals["output_tokens"] == 0
    assert totals["recorded_input_tokens"] == 1200
    assert totals["recorded_cache_read_tokens"] == 450
    assert totals["recorded_cache_write_tokens"] == 200
    assert totals["recorded_output_tokens"] == 180
    assert totals["recorded_reasoning_tokens"] == 35
    assert totals["recorded_total_tokens"] == 1200 + 450 + 200 + 180

    assert len(report["by_provider"]) == 1
    assert report["by_provider"][0]["provider"] == "replay"
    assert report["by_provider"][0]["recorded_cache_read_tokens"] == 450
    assert report["by_provider"][0]["recorded_cache_write_tokens"] == 200
    assert report["by_model"][0]["model"] == MODEL
    assert report["by_model"][0]["basis"] == "replay"
    assert report["by_model"][0]["provider"] == "replay"


# ============================================================================== 2. Live-shape + schema-invalid stub e2e
def test_real_amberd_and_specialist_tokens_provider_and_error_usage(tmp_path: Path) -> None:
    """Real amberd + real mcp-spec-compliance using a stub claude CLI (no real model) verifies:
    - cache_read, cache_write, reasoning, provider, reported_cost_usd all land in MCP_CALL spans & /v1/usage;
    - schema-invalid model replies STILL record specialist usage on the ERROR span rather than losing tokens.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copyfile(ROOT / "config/pricing.yaml", config_dir / "pricing.yaml")
    shutil.copytree(ROOT / "config/templates", config_dir / "templates")

    blob_dir = tmp_path / "blobs"
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    db = tmp_path / "harness.db"
    id_db, ids = setup_identity(tmp_path)

    store = BlobStore(blob_dir)
    spec_ok, ok_payload = make_spec_doc_and_response()
    spec_ok_ref = put_json(store, spec_ok)

    spec_err = (
        T.Doc("spec_err_case")
        .block(1, "SECTION 26 24 13 - SWITCHBOARDS Revision B")
        .block(1, "2.1.A Interrupting Rating: minimum 100 kAIC at 480V [R-01] [CRITICAL]")
        .build()
    )
    spec_err_ref = put_json(store, spec_err)

    # Create a stub `claude` binary in tmp_path/bin: returns valid structured_output for Revision A
    # and schema-invalid structured_output for Revision B (reproducing the stub-run failure gap).
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub_py = tmp_path / "stub_claude.py"
    stub_py.write_text(
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        f"OK_PAYLOAD = {json.dumps(ok_payload)!r}\n"
        "if 'Revision B' in prompt:\n"
        "    out = {\n"
        "        'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '',\n"
        "        'structured_output': {'requirements': 'schema-invalid-by-design'},\n"
        "        'total_cost_usd': 0.0031,\n"
        "        'usage': {'input_tokens': 900, 'cache_read_input_tokens': 100,\n"
        "                  'cache_creation_input_tokens': 50, 'cache_creation': {'ephemeral_1h_input_tokens': 20}, 'output_tokens': 75,\n"
        "                  'output_tokens_details': {'thinking_tokens': 10}},\n"
        "    }\n"
        "else:\n"
        "    out = {\n"
        "        'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '',\n"
        "        'structured_output': json.loads(OK_PAYLOAD),\n"
        "        'total_cost_usd': 0.0081,\n"
        "        'usage': {'input_tokens': 1500, 'cache_read_input_tokens': 600,\n"
        "                  'cache_creation_input_tokens': 300, 'cache_creation': {'ephemeral_1h_input_tokens': 100}, 'output_tokens': 220,\n"
        "                  'output_tokens_details': {'thinking_tokens': 45}},\n"
        "    }\n"
        "sys.stdout.write(json.dumps(out) + '\\n')\n",
        encoding="utf-8",
    )
    stub_exe = bindir / "claude"
    stub_exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub_py}" "$@"\n', encoding="utf-8")
    stub_exe.chmod(stub_exe.stat().st_mode | stat.S_IEXEC)

    spec_port = alloc_port()
    amberd_port = alloc_port()
    write_servers_yaml(config_dir, [{
        "server": "mcp-spec-compliance",
        "kind": "specialist",
        "url": f"http://127.0.0.1:{spec_port}/mcp",
        "enabled": True,
        "timeout_s": 30,
    }])

    job_ok = seed_spec_job(db, blob_dir, config_dir, spec_ok_ref, job_key="live-shape-ok",
                           id_db=id_db, tenant=ids["tenant"], project=ids["project"])
    job_err = seed_spec_job(db, blob_dir, config_dir, spec_err_ref, job_key="live-shape-err",
                            id_db=id_db, tenant=ids["tenant"], project=ids["project"])

    spec_env = clean_env({
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
        "AMBER_BLOB_DIR": str(blob_dir),
        "AMBER_CONFIG_DIR": str(config_dir),
        "AMBER_SPEC_EXTRACTOR": "claude_code",
        "AMBER_CLAUDE_MODEL": MODEL,
        "AMBER_LLM_REPLAY_DIR": str(replay_dir),
    })
    amberd_env = clean_env({
        "AMBER_IDENTITY_DB": str(id_db),
        "AMBER_AUTO_PRICES": "0",
    })

    with (
        run_specialist("mcp_spec_compliance", port=spec_port, log_path=tmp_path / "spec.log", env=spec_env),
        run_amberd(db=db, blob_dir=blob_dir, config_dir=config_dir, mail_db=tmp_path / "mail.db",
                   port=amberd_port, log_path=tmp_path / "amberd.log", env=amberd_env) as http,
    ):
        assert wait_job_terminal(db, job_ok) == "SUCCEEDED"
        assert wait_job_terminal(db, job_err) == "FAILED"

        resp = http.get(
            "/v1/usage",
            params={"from": "2020-01-01T00:00:00Z", "to": "2035-01-01T00:00:00Z", "bucket": "day"},
            headers=bearer(ids["admin_key"]),
        )
        assert resp.status_code == 200, resp.text
        report = resp.json()

    # Verify both spans landed in SQLite with every field intact.
    with closing(sqlite3.connect(db)) as c:
        rows = c.execute(
            "SELECT trace_id, status, attrs FROM telemetry_spans WHERE span_kind='MCP_CALL' ORDER BY started_at"
        ).fetchall()
    by_job = {trace_id: (status, json.loads(attrs)["specialist_usage"]) for trace_id, status, attrs in rows}
    assert by_job[job_ok][0] == "OK"
    assert by_job[job_ok][1]["cache_read_tokens"] == 600
    assert by_job[job_ok][1]["cache_write_tokens"] == 300
    assert by_job[job_ok][1]["cache_write_1h_tokens"] == 100
    assert by_job[job_ok][1]["reasoning_tokens"] == 45
    assert by_job[job_ok][1]["provider"] == "claude_code"
    assert by_job[job_ok][1]["reported_cost_usd"] == pytest.approx(0.0081)

    assert by_job[job_err][0] == "ERROR"
    assert by_job[job_err][1]["llm_calls"] == 1
    assert by_job[job_err][1]["input_tokens"] == 900
    assert by_job[job_err][1]["cache_read_tokens"] == 100
    assert by_job[job_err][1]["cache_write_tokens"] == 50
    assert by_job[job_err][1]["cache_write_1h_tokens"] == 20
    assert by_job[job_err][1]["output_tokens"] == 75
    assert by_job[job_err][1]["reasoning_tokens"] == 10
    assert by_job[job_err][1]["provider"] == "claude_code"
    assert by_job[job_err][1]["reported_cost_usd"] == pytest.approx(0.0031)

    # Verify /v1/usage aggregates both calls accurately with provider=claude_code and basis=imputed.
    totals = report["totals"]
    assert totals["calls"] == 2
    assert totals["error_calls"] == 1
    assert totals["input_tokens"] == 1500 + 900
    assert totals["cache_read_tokens"] == 600 + 100
    assert totals["cache_write_tokens"] == 300 + 50
    assert totals["cache_write_1h_tokens"] == 120
    assert totals["output_tokens"] == 220 + 75
    assert totals["reasoning_tokens"] == 45 + 10
    assert totals["total_tokens"] == (1500 + 900) + (600 + 100) + (300 + 50) + (220 + 75)
    assert totals["reported_usd"] == pytest.approx(0.0081 + 0.0031)
    # claude-sonnet-5-5: $2/M in, $0.10/M cache_read, $2.50/M cache_write, $10/M out
    expected_cost = (2400 * 2.0 + 700 * 0.10 + 230 * 2.50 + 120 * 4.0 + 295 * 10.0) / 1_000_000
    assert totals["imputed_usd"] == pytest.approx(expected_cost)
    assert totals["cost_usd"] == pytest.approx(expected_cost)
    assert totals["cache_savings_usd"] == pytest.approx(700 * (2.0 - 0.10) / 1_000_000)

    assert len(report["by_provider"]) == 1
    assert report["by_provider"][0]["provider"] == "claude_code"
    assert len(report["by_model"]) == 1
    assert report["by_model"][0]["model"] == MODEL
    assert report["by_model"][0]["provider"] == "claude_code"
    assert report["by_model"][0]["basis"] == "imputed"
    assert report["by_model"][0]["priced"] is True


# ============================================================================== 3. Automatic price fill, override, reset
def test_automatic_price_fill_override_reset_and_offline_disable(tmp_path: Path) -> None:
    """Real amberd with a trimmed pricing.yaml + cached LiteLLM catalog proves:
    - missing-from-file models appearing in usage get automatic prices with source='automatic' and fetched_date;
    - file > automatic and override > file > automatic precedence hold;
    - PUT reset removes override and restores source='automatic' with automatic rates;
    - AMBER_AUTO_PRICES=0 disables automatic fill; missing cache starts cleanly offline.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copytree(ROOT / "config/templates", config_dir / "templates")
    write_servers_yaml(config_dir, [])
    # Pricing file intentionally keeps only claude-sonnet-5-5 (omitting gpt-6.2-sol and gpt-5.4-mini).
    (config_dir / "pricing.yaml").write_text(
        "pricing_version: minimal-2026-12-08\n"
        "cache_write_multiplier: 1.25\n"
        "models:\n"
        "  claude-sonnet-5-5: {input: 2.50, output: 12.00, cache_read: 0.15, cache_write: 3.00}\n",
        encoding="utf-8",
    )

    cache_path = tmp_path / "litellm_cache.json"
    save_cached_catalog(
        cache_path,
        json.loads(LITELLM_FIXTURE.read_text(encoding="utf-8")),
        fetched_at="2026-12-08T10:00:00.000000Z",
        source_url="https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
    )

    db = tmp_path / "harness.db"
    blob_dir = tmp_path / "blobs"
    with closing(sqlite3.connect(db)) as c:
        c.executescript(contract_text("harness.sql"))
    id_db, ids = setup_identity(tmp_path)

    async def seed_usage() -> tuple[str, str]:
        eng = Engine(HarnessStore(db, blob_dir=blob_dir), handlers={}, pricing=Pricing.load(config_dir / "pricing.yaml"))
        try:
            job_a, _ = await eng.create_job(goal_text="Auto price job A", client_request_id="auto-a",
                                            goal_spec={"job_type": "generic", "objective": "Auto price job A"})
            job_b, _ = await eng.create_job(goal_text="Other tenant job", client_request_id="auto-b",
                                            goal_spec={"job_type": "generic", "objective": "Other tenant job"})

            def write(c: Any) -> None:
                rows = [
                    # Subscription model missing from pricing.yaml -> filled from automatic catalog (gpt-6.2-sol).
                    ("s-auto-sub", job_a, "LLM", "codex_cli.exec", "gpt-6.2-sol", 1_000_000, 500_000, 200_000, 100_000,
                     0.0, "2026-12-08T11:00:00Z", "OK", {"provider": "codex_cli", "cost_unavailable": True}),
                    # Metered specialist model missing from pricing.yaml -> filled from automatic catalog (gpt-5.4-mini).
                    ("s-auto-spec", job_a, "MCP_CALL", "mcp-bid-leveler/extract_quote", None, 0, 0, 0, 0,
                     0.0, "2026-12-08T11:05:00Z", "OK", {
                         "specialist_usage": {
                             "llm_calls": 1, "models": ["gpt-5.4-mini"], "provider": "openai",
                             "input_tokens": 1_000_000, "cache_read_tokens": 0, "cache_write_tokens": 0,
                             "output_tokens": 100_000, "cost_unavailable": True, "basis": "unpriced",
                         }
                     }),
                    # Unknown model absent everywhere -> must stay unpriced, never $0.
                    ("s-unknown", job_a, "LLM", "openai.chat", "totally-unknown-model", 500, 0, 0, 100,
                     0.0, "2026-12-08T11:10:00Z", "OK", {"provider": "openai", "cost_unavailable": True}),
                    # File-priced model -> file rates ($2.50/$12.00) must beat LiteLLM automatic ($2.00/$10.00).
                    ("s-file", job_a, "LLM", "claude_code.run", "claude-sonnet-5-5", 100_000, 0, 0, 10_000,
                     0.0, "2026-12-08T11:15:00Z", "OK", {"provider": "claude_code"}),
                ]
                c.executemany(
                    "INSERT INTO telemetry_spans (span_id,trace_id,span_kind,name,model,input_tokens,cache_read_tokens,"
                    "cache_write_tokens,output_tokens,cost_usd,started_at,status,attrs) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(*row[:-1], json.dumps(row[-1])) for row in rows],
                )

            await eng.store.tx(write)
            return job_a, job_b
        finally:
            await eng.close()

    job_a, job_b = asyncio.run(seed_usage())
    store_ids = IdentityStore(id_db)
    try:
        store_ids.register_resource("job", job_a, ids["tenant"], ids["project"])
        store_ids.register_resource("job", job_b, ids["other_tenant"], ids["other_project"])
    finally:
        store_ids.close()

    window = {"from": "2026-12-08T00:00:00Z", "to": "2026-12-09T00:00:00Z", "bucket": "day"}
    admin_hdr = bearer(ids["admin_key"])
    other_hdr = bearer(ids["other_key"])

    # 1. Start amberd with cached LiteLLM catalog.
    port1 = alloc_port()
    env1 = clean_env({
        "AMBER_IDENTITY_DB": str(id_db),
        "AMBER_PRICE_CACHE_PATH": str(cache_path),
    })
    with run_amberd(db=db, blob_dir=blob_dir, config_dir=config_dir, mail_db=tmp_path / "mail.db",
                    port=port1, log_path=tmp_path / "amberd-1.log", env=env1) as http:
        prices = http.get("/v1/usage/prices", headers=admin_hdr).json()
        # File beats automatic for claude-sonnet-5-5.
        assert prices["models"]["claude-sonnet-5-5"]["source"] == "file"
        assert prices["models"]["claude-sonnet-5-5"]["input"] == 2.50
        # Automatic fills models seen in usage and missing from file/overrides, with fetched_date.
        assert prices["models"]["gpt-6.2-sol"]["source"] == "automatic"
        assert prices["models"]["gpt-6.2-sol"]["fetched_date"] == "2026-12-08"
        assert (prices["models"]["gpt-6.2-sol"]["input"], prices["models"]["gpt-6.2-sol"]["output"],
                prices["models"]["gpt-6.2-sol"]["cache_read"], prices["models"]["gpt-6.2-sol"]["cache_write"]) == (
            2.0, 10.0, 0.1, 2.5
        )
        assert prices["models"]["gpt-5.4-mini"]["source"] == "automatic"
        assert prices["models"]["gpt-5.4-mini"]["fetched_date"] == "2026-12-08"
        assert (prices["models"]["gpt-5.4-mini"]["input"], prices["models"]["gpt-5.4-mini"]["output"],
                prices["models"]["gpt-5.4-mini"]["cache_read"], prices["models"]["gpt-5.4-mini"]["cache_write"]) == (
            0.75, 4.5, 0.075, None
        )
        # Unused catalog models and unknown models are not added.
        assert "gpt-6-astra" not in prices["models"]
        assert "totally-unknown-model" not in prices["models"]
        # Other tenant does not see Tenant A's usage-triggered automatic models.
        other_prices = http.get("/v1/usage/prices", headers=other_hdr).json()
        assert "gpt-6.2-sol" not in other_prices["models"]
        assert "gpt-5.4-mini" not in other_prices["models"]

        # Usage report prices gpt-6.2-sol (imputed) and gpt-5.4-mini (billed), leaves totally-unknown-model unpriced.
        report = http.get("/v1/usage", params=window, headers=admin_hdr).json()
        by_model = {m["model"]: m for m in report["by_model"]}
        # gpt-6.2-sol: 1M*2.0 + 0.5M*0.1 + 0.2M*2.5 + 0.1M*10.0 = 2.0 + 0.05 + 0.5 + 1.0 = 3.55
        assert by_model["gpt-6.2-sol"]["basis"] == "imputed"
        assert by_model["gpt-6.2-sol"]["cost_usd"] == pytest.approx(3.55)
        # gpt-5.4-mini: 1M*0.75 + 0.1M*4.5 = 0.75 + 0.45 = 1.20
        assert by_model["gpt-5.4-mini"]["basis"] == "billed"
        assert by_model["gpt-5.4-mini"]["cost_usd"] == pytest.approx(1.20)
        # claude-sonnet-5-5: file rate 0.1M*2.5 + 0.01M*12.0 = 0.25 + 0.12 = 0.37
        assert by_model["claude-sonnet-5-5"]["cost_usd"] == pytest.approx(0.37)
        assert [u["model"] for u in report["unpriced"]] == ["totally-unknown-model"]

        # 2. Override gpt-6.2-sol -> override beats automatic.
        put_override = http.put(
            "/v1/usage/prices",
            json={"models": {"gpt-6.2-sol": {"input": 5.0, "output": 20.0, "cache_read": 0.5, "cache_write": 6.0}}},
            headers=admin_hdr,
        )
        assert put_override.status_code == 200, put_override.text
        overridden = put_override.json()
        assert overridden["models"]["gpt-6.2-sol"]["source"] == "override"
        assert overridden["models"]["gpt-6.2-sol"]["input"] == 5.0

        report_over = http.get("/v1/usage", params=window, headers=admin_hdr).json()
        sol_over = next(m for m in report_over["by_model"] if m["model"] == "gpt-6.2-sol")
        # 1M*5.0 + 0.5M*0.5 + 0.2M*6.0 + 0.1M*20.0 = 5.0 + 0.25 + 1.2 + 2.0 = 8.45
        assert sol_over["cost_usd"] == pytest.approx(8.45)

        # 3. Reset to automatic -> override removed and automatic price reappears with fetched_date.
        put_reset = http.put("/v1/usage/prices", json={"reset": ["gpt-6.2-sol"]}, headers=admin_hdr)
        assert put_reset.status_code == 200, put_reset.text
        reset_body = put_reset.json()
        assert reset_body["models"]["gpt-6.2-sol"]["source"] == "automatic"
        assert reset_body["models"]["gpt-6.2-sol"]["fetched_date"] == "2026-12-08"
        assert reset_body["models"]["gpt-6.2-sol"]["input"] == 2.0
        assert http.get("/v1/usage/prices", headers=admin_hdr).json()["models"]["gpt-6.2-sol"]["source"] == "automatic"

        report_reset = http.get("/v1/usage", params=window, headers=admin_hdr).json()
        sol_reset = next(m for m in report_reset["by_model"] if m["model"] == "gpt-6.2-sol")
        assert sol_reset["cost_usd"] == pytest.approx(3.55)

    # 4. Disable automatic prices via AMBER_AUTO_PRICES=0 -> even with cache file present, auto models stay unpriced.
    port2 = alloc_port()
    env_disabled = clean_env({
        "AMBER_IDENTITY_DB": str(id_db),
        "AMBER_PRICE_CACHE_PATH": str(cache_path),
        "AMBER_AUTO_PRICES": "0",
    })
    with run_amberd(db=db, blob_dir=blob_dir, config_dir=config_dir, mail_db=tmp_path / "mail.db",
                    port=port2, log_path=tmp_path / "amberd-2.log", env=env_disabled) as http:
        prices_off = http.get("/v1/usage/prices", headers=admin_hdr).json()
        assert "gpt-6.2-sol" not in prices_off["models"]
        assert "gpt-5.4-mini" not in prices_off["models"]
        rep_off = http.get("/v1/usage", params=window, headers=admin_hdr).json()
        assert sorted(u["model"] for u in rep_off["unpriced"]) == ["gpt-5.4-mini", "gpt-6.2-sol", "totally-unknown-model"]

    # 5. Offline / no cache file -> starts cleanly without blocking or failing.
    port3 = alloc_port()
    env_no_cache = clean_env({
        "AMBER_IDENTITY_DB": str(id_db),
        "AMBER_PRICE_CACHE_PATH": str(tmp_path / "does-not-exist.json"),
    })
    with run_amberd(db=db, blob_dir=blob_dir, config_dir=config_dir, mail_db=tmp_path / "mail.db",
                    port=port3, log_path=tmp_path / "amberd-3.log", env=env_no_cache) as http:
        prices_nc = http.get("/v1/usage/prices", headers=admin_hdr).json()
        assert list(prices_nc["models"].keys()) == ["claude-sonnet-5-5"]


# ============================================================================== 4. At-most-once-a-day reload cadence
def test_auto_price_catalog_reloads_at_most_once_per_day(tmp_path: Path) -> None:
    cache_path = tmp_path / "daily_cache.json"
    clock = SimClock("2026-12-08T08:00:00Z")
    save_cached_catalog(
        cache_path,
        {"custom-auto": {"input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}},
        fetched_at="2026-12-08T08:00:00.000000Z",
        source_url="https://example.invalid/prices.json",
    )

    cat = AutoPriceCatalog(cache_path=cache_path, enabled=True, clock=clock)
    first = cat.lookup("custom-auto")
    assert first is not None and first.input == 1.0 and first.fetched_date == "2026-12-08"

    # Update cache on disk after 12 hours: still within 1 day, so it must NOT reload yet.
    clock.advance(hours=12)
    save_cached_catalog(
        cache_path,
        {"custom-auto": {"input_cost_per_token": 3e-6, "output_cost_per_token": 9e-6}},
        fetched_at="2026-12-09T09:00:00.000000Z",
        source_url="https://example.invalid/prices.json",
    )
    mid = cat.lookup("custom-auto")
    assert mid is not None and mid.input == 1.0 and mid.fetched_date == "2026-12-08"

    # Cross the 24-hour boundary: reloads once and picks up the new cached catalog.
    clock.advance(hours=13)
    refreshed = cat.lookup("custom-auto")
    assert refreshed is not None and refreshed.input == 3.0 and refreshed.fetched_date == "2026-12-09"
