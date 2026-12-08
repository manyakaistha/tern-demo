"""Unfamiliar goals by default: a goal with NO job template goes to the adaptive planner whenever a planner model is
configured, and is never a silent failure when none is.

``test_connected_unfamiliar_goal_plans_parks_and_sends_only_after_approval`` is the end-to-end proof through the REAL
daemon: ``python -m amberd.cli serve`` plus four real MCP server subprocesses (mcp-erp, mcp-email, mcp-schedule,
mcp-vendor-intel) on ports 19700-19799, the held-out goal A submitted through the inbound MCP
``create_procurement_job`` tool with NO overrides and NO planner flag set. The planner answer comes from the committed,
frozen held-out replay fixtures (``evals/held_out/replay``); no model key exists in any process and the provider is
replay-only, so a miss can only become a ticket, never a live call.

Stated limits of that proof:
  * the replay key covers the catalog of exactly {mcp-erp, mcp-email, mcp-schedule, mcp-vendor-intel}. Enabling
    ``mcp-schedule-risk`` (also a planner server) changes the prompt and therefore the key; that request is NOT recorded
    (``MISSING_KEY_WITH_SCHEDULE_RISK`` below) and the job would open a PLANNER_UNAVAILABLE ticket instead;
  * goal classification (``parse_goal``'s model call) has no recording for this goal; the replay-only provider misses and
    the deterministic classifier (``generic``) is used, exactly as offline. ``classify_key()`` computes that key;
  * the ERP directory gets two project-party rows the goal names (Project Manager, Superintendent). That is TEST
    DIRECTORY DATA written into the temp ``erp.db`` before the ERP server starts, not a model recording: without it the
    deterministic validator (V7) correctly refuses a send to a role with no address;
  * no identity store is configured in the daemon, so the per-actor authority gate (V9: RBAC + mandates) is not exercised
    on this connected path; the approval gate (V4) and the dispatch path are. V9 is covered in-process by
    ``test_e7_adaptive_planning.py`` (auditor scenario) and ``test_54_actor_context_http.py``.
"""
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
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from amber_connectors_sdk.proc import kill_tree, terminate_tree
from amber_connectors_sdk.tools import ToolFailure
from amber_harness.brand import PRODUCT_NAME
from amber_harness.engine import Engine
from amber_harness.llm import RoutedStructuredLLM, structured_llm_from_env
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import McpCall
from amber_harness.planner import steering
from amber_harness.planner.adaptive import build_request
from amber_harness.planner.capabilities import CapabilityCatalog
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amber_harness.templates import load_templates
from amber_specialist_common.llm import MODEL, LlmResult, LlmUsage, request_key
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from held_out import harness as held_out_harness  # noqa: E402
from held_out import scenarios  # noqa: E402
from held_out.support import REPLAY_DIR, World  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.anyio

GOAL = scenarios.GOAL_A  # frozen held-out scenario (a): no shipped template covers it
CONNECTED_SERVERS = ("mcp-erp", "mcp-email", "mcp-schedule", "mcp-vendor-intel")
APPROVAL_TITLE = "Approve go/no-go request to the Project Manager"
PM_EMAIL, SUPER_EMAIL = "pm@alpha-connected.sandbox.invalid", "super@alpha-connected.sandbox.invalid"
KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY")
PRICING = Pricing.load(ROOT / "config" / "pricing.yaml")
GOAL_FIELDS = ("package_id", "spec_section", "budget_cap_usd", "order_by_date", "required_on_site_date", "vendor_pool")


def planner_key(servers: set[str] | None, *, model: str = MODEL) -> str:
    """The adaptive planner's replay key for GOAL as the connected path sends it (generic, nothing grounded, no gate)."""
    spec = {"job_type": "generic", "objective": GOAL}
    return request_key(model, *build_request(GOAL, spec, CapabilityCatalog(servers)))


# ------------------------------------------------------------------------------------------------- process world
def free_ports(n: int) -> list[int]:
    """n currently free ports inside the assigned 19700-19799 range (never an ephemeral port)."""
    out = []
    for p in range(19700, 19800):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                continue
        out.append(p)
        if len(out) == n:
            return out
    raise AssertionError("not enough free ports in 19700-19799: the connected proof did not run")


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Hermetic: no AMBER_* setting and no provider key leaks in from the caller."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AMBER_", "VITE_")) and k not in KEYS}
    return {**env, **(extra or {})}


class Proc:
    def __init__(self, module: str, cwd: Path, args: list[str], port: int, env: dict[str, str]) -> None:
        self.module, self.cwd, self.args, self.port, self.env = module, cwd, args, port, env
        self.proc: subprocess.Popen | None = None
        self.log_path = cwd / f"{module}.log"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> None:
        log = self.log_path.open("ab")
        self.proc = subprocess.Popen([sys.executable, "-m", self.module, "serve", *self.args, "--port", str(self.port)],
                                     stdout=log, stderr=log, env=self.env, cwd=str(self.cwd))
        log.close()
        deadline = time.time() + 40
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.module} exited:\n{self.log_path.read_text()[-2000:]}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise TimeoutError(f"{self.module} did not come up on {self.port}:\n{self.log_path.read_text()[-2000:]}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            terminate_tree(self.proc)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(self.proc)
                self.proc.wait(10)


def rows(db: Path, sql: str, *args: Any) -> list[tuple]:
    with sqlite3.connect(db, timeout=15) as c:
        return c.execute(sql, args).fetchall()


async def tool(c: Client, name: str, args: dict[str, Any], *, timeout: float = 60) -> dict[str, Any]:
    r = await c.call_tool(name, args, read_timeout_seconds=timeout)
    sc = r.structured_content
    assert sc is not None and sc["status"] != "ERROR", (name, sc or r.content)
    return sc


async def until(c: Client, job: str, pred, *, timeout: float = 45.0) -> dict[str, Any]:
    end = asyncio.get_running_loop().time() + timeout
    while True:
        st = (await tool(c, "get_job_state", {"job_id": job}))["result"]
        if pred(st):
            return st
        assert st["status"] != "FAILED", st
        assert asyncio.get_running_loop().time() < end, f"timed out; last state: {json.dumps(st)[:1500]}"
        await asyncio.sleep(0.2)


def outbound(mail_db: Path) -> list[tuple]:
    return rows(mail_db, "SELECT to_addrs, subject FROM mail_messages WHERE direction='OUTBOUND' ORDER BY rowid")


# ================================================================================================ connected proof
@contextmanager
def connected_world(tmp_path: Path, planner_env: dict[str, str]):
    """Seed the ERP (+ the two named project parties), start the four MCP servers and amberd on 19700-19799 with ONLY
    those servers enabled, the shipped templates and pricing, and ``planner_env`` as the daemon's model settings.
    Yields (amberd MCP url, harness db, mail db)."""
    blobs, erp, mail = tmp_path / "blobs", tmp_path / "erp.db", tmp_path / "mail.db"
    harness_db = tmp_path / "harness.db"
    env = child_env()
    seeded = subprocess.run([sys.executable, "-m", "mcp_erp", "seed", "--db", str(erp)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60)
    assert seeded.returncode == 0, seeded.stderr
    with sqlite3.connect(erp) as c:  # TEST DIRECTORY DATA (see module docstring), not a recording
        c.executemany("INSERT INTO project_parties(role, display_name, email, status) VALUES (?,?,?,'ACTIVE')",
                      [("Project Manager", "Pat (PM)", PM_EMAIL), ("Superintendent", "Sam (Super)", SUPER_EMAIL)])
        assert {r[0] for r in c.execute("SELECT vendor_id FROM vendors")} >= {"V-A", "V-B"}
    p_erp, p_mail, p_sched, p_vi, p_amberd = free_ports(5)
    procs = {
        "mcp-erp": Proc("mcp_erp", tmp_path, ["--db", str(erp), "--blob-dir", str(blobs)], p_erp, env),
        "mcp-email": Proc("mcp_email", tmp_path, ["--db", str(mail), "--blob-dir", str(blobs), "--erp-db", str(erp)],
                          p_mail, env),
        "mcp-schedule": Proc("mcp_schedule", tmp_path, ["--db", str(tmp_path / "schedule.db"), "--blob-dir", str(blobs)],
                             p_sched, env),
        "mcp-vendor-intel": Proc("mcp_vendor_intel", tmp_path, ["--blob-dir", str(blobs), "--erp-db", str(erp)], p_vi, env),
    }
    started: list[Proc] = []
    try:
        for p in procs.values():
            p.start()
            started.append(p)
        config = tmp_path / "config"
        (config / "templates").mkdir(parents=True)
        for f in (ROOT / "config/templates").iterdir():
            shutil.copy(f, config / "templates" / f.name)
        shutil.copy(ROOT / "config/pricing.yaml", config / "pricing.yaml")
        servers = yaml.safe_load((ROOT / "config/servers.yaml").read_text())
        for row in servers["servers"]:
            row["enabled"] = row["server"] in procs
            if row["server"] in procs:
                row["url"] = procs[row["server"]].url
        (config / "servers.yaml").write_text(yaml.safe_dump(servers))
        amberd = Proc("amberd.cli", tmp_path, ["--db", str(harness_db), "--blob-dir", str(blobs), "--config", str(config),
                                               "--retry-base-seconds", "0.02"], p_amberd, child_env(planner_env))
        amberd.start()
        started.append(amberd)
        yield amberd.url, harness_db, mail
    finally:
        for p in reversed(started):
            p.stop()


@pytest.mark.e2e
@pytest.mark.parametrize("stop_on_confirmation", [False, True])
async def test_connected_unfamiliar_goal_plans_parks_and_sends_only_after_approval(tmp_path, monkeypatch, stop_on_confirmation):
    for k in KEYS + ("AMBER_LLM_RECORD", "AMBER_ADAPTIVE_PLANNER", "AMBER_CATALOG_PLANNER"):
        monkeypatch.delenv(k, raising=False)
    # Replay unchanged frozen answers under the evolved prompt; never rewrite or re-freeze the held-out suite.
    replay = held_out_harness.stage_frozen_replay(tmp_path / "replay")
    key = planner_key(set(CONNECTED_SERVERS))
    assert (replay / f"{key}.json").is_file(), f"missing replay key {key}"
    if stop_on_confirmation:
        # A new hand-authored regression variant, confined to this test's disposable replay directory.
        # The frozen held-out answer remains unchanged and still exercises its original timer behavior.
        path = replay / f"{key}.json"
        record = json.loads(path.read_text())
        loop = next(n for n in record["response"]["nodes"] if n["type"] == "loop")
        params = json.loads(loop["params_json"])
        params["until_event"] = "gap"
        params["body"][0].update(type="wait.event", params={
            "where": {"kind": "confirmation"}, "reply_to": "email_pm", "timeout_after": {"days": 3}})
        loop["params_json"] = json.dumps(params)
        record["source"] = "hand-authored until_event regression variant; not a live recording"
        path.write_text(json.dumps(record))
    assert held_out_harness.frozen_problems() == []
    replay_before = sorted(p.name for p in REPLAY_DIR.iterdir())
    # The planner model: replay-only Anthropic provider (no key anywhere), reading the committed held-out answers.
    replay_env = {"AMBER_LLM_PROVIDERS": "anthropic", "AMBER_ANTHROPIC_MODEL": MODEL, "AMBER_LLM_REPLAY_DIR": str(replay)}
    with connected_world(tmp_path, replay_env) as (url, harness_db, mail):
        async with Client(url) as c:
            created = await tool(c, "create_procurement_job", {"goal_text": GOAL, "client_request_id": "unfamiliar-0001"})
            res = created["result"]
            job = res["job_id"]
            assert res["goal_spec"]["job_type"] == "generic" and res["created"] is True
            assert "plan_hitl_id" not in res  # no template plan gate: this is the adaptive plan
            st = await until(c, job, lambda s: any(t["title"] == APPROVAL_TITLE for t in s["open_hitl"]))

            # Planned: the held-out plan A expanded into real DAG nodes (reads, approval, effect, bounded loop, sink).
            nodes = dict(rows(harness_db, "SELECT node_id, node_type FROM dag_nodes WHERE job_id=?", job))
            assert nodes["parties"] == "mcp.call" and nodes["ask"] == "hitl.approval"
            assert nodes["email_pm"] == "effect.email" and nodes["done"] == "complete.check"
            assert sum(t == "effect.email" for t in nodes.values()) == 3  # email_pm + 2 loop reminders, all gated
            assert sum(t == "mcp.call" and n != "parties" for n, t in nodes.items()) == 4  # 2 vendors x 2 reads
            # Parked for approval; nothing sent, no ledger row, no gap ticket.
            assert [t["title"] for t in st["open_hitl"]] == [APPROVAL_TITLE]
            status = dict(rows(harness_db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job))
            assert status["email_pm"] not in {"RUNNING", "SUCCEEDED"}
            assert outbound(mail) == []
            assert rows(harness_db, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", job) == [(0,)]
            # The real reads ran against the real servers (vendor-intel over the seeded ERP).
            assert all(status[n] == "SUCCEEDED" for n, t in nodes.items() if t == "mcp.call")

            ticket = next(t for t in st["open_hitl"] if t["title"] == APPROVAL_TITLE)
            await tool(c, "resolve_hitl_approval", {"hitl_id": ticket["hitl_id"], "decision_nonce": ticket["decision_nonce"],
                                                    "decision": "approve", "resolved_by": "script:unfamiliar-connected"})
            await until(c, job, lambda s: dict(rows(harness_db, "SELECT node_id, status FROM dag_nodes WHERE job_id=?",
                                                    job)).get("email_pm") == "SUCCEEDED")
            sent = outbound(mail)
            assert len(sent) == 1 and PM_EMAIL in sent[0][0] and "PKG-7" in sent[0][1], sent
            # The reminder loop waits 3 (real) days behind its own approvals: nothing else goes out.
            await asyncio.sleep(1.0)
            assert len(outbound(mail)) == 1
            assert rows(harness_db, "SELECT status FROM idempotency_ledger WHERE job_id=?", job) == [("COMMITTED",)]
            if stop_on_confirmation:
                [(message_id,)] = rows(harness_db, "SELECT external_ref FROM idempotency_ledger WHERE job_id=?", job)
                await tool(c, "submit_external_event", {"job_id": job, "event_kind": "webhook", "dedupe_key": "confirmed",
                    "payload": {"kind": "confirmation", "in_reply_to": message_id}})
                st = await until(c, job, lambda s: s["status"] == "SUCCEEDED")
                assert not st["open_hitl"] and len(outbound(mail)) == 1
                assert rows(harness_db, "SELECT status FROM dag_nodes WHERE job_id=? AND node_id IN"
                            " ('nudge_mail__i1', 'nudge_mail__i2')", job) == [("SKIPPED",), ("SKIPPED",)]
    assert sorted(p.name for p in REPLAY_DIR.iterdir()) == replay_before  # the replay-only run recorded nothing
    log = (tmp_path / "amberd.cli.log").read_text()
    assert "Traceback" not in log, log[-3000:]


LIVE_PROVIDER = os.environ.get("AMBER_UNFAMILIAR_LIVE", "")
# Settings the subscription CLIs read (child_env strips every AMBER_* variable, so these are passed through by name).
CLI_PASSTHROUGH = ("AMBER_CLAUDE_MODEL", "AMBER_CODEX_MODEL", "AMBER_CODEX_EFFORT", "AMBER_CODEX_HOME",
                   "AMBER_CLI_LLM_CONCURRENCY", "AMBER_CLI_LLM_TIMEOUT_S")


@pytest.mark.live
@pytest.mark.skipif(LIVE_PROVIDER not in {"claude_code", "codex_cli"},
                    reason="OWNER ONLY: set AMBER_UNFAMILIAR_LIVE=claude_code|codex_cli and AMBER_UNFAMILIAR_RECORD_DIR")
async def test_live_recording_run(tmp_path):
    """OWNER GATE (a real subscription CLI model; never run by CI or by agents): the SAME connected path, recording every
    model answer it gets into a fresh directory. Asserts only what must hold for ANY model answer: the job is never a
    silent failure (a plan parked behind approval, or a typed ticket) and nothing is sent before a human approves."""
    rec = Path(os.environ["AMBER_UNFAMILIAR_RECORD_DIR"]).resolve()
    assert not rec.exists() or not any(rec.iterdir()), f"{rec} must be a fresh (absent or empty) directory"
    planner_env = {"AMBER_LLM_PROVIDERS": LIVE_PROVIDER, "AMBER_LLM_RECORD": "1", "AMBER_LLM_REPLAY_DIR": str(rec),
                   **{k: os.environ[k] for k in CLI_PASSTHROUGH if k in os.environ}}
    # One create holds two sequential CLI calls (classify + plan), each up to AMBER_CLI_LLM_TIMEOUT_S (default 180 s).
    cli_timeout = float(os.environ.get("AMBER_CLI_LLM_TIMEOUT_S", "180"))
    try:
        with connected_world(tmp_path, planner_env) as (url, harness_db, mail):
            async with Client(url) as c:
                created = await tool(c, "create_procurement_job", {"goal_text": GOAL, "client_request_id": "unfamiliar-live-0001"},
                                     timeout=2 * cli_timeout + 120)
                job = created["result"]["job_id"]
                st = await until(c, job, lambda s: bool(s["open_hitl"]) or s["status"] == "FAILED", timeout=600)
                print(f"\nlive {LIVE_PROVIDER}: job {job} status {st['status']} opened {[t['title'] for t in st['open_hitl']]}")
                assert outbound(mail) == [] and rows(harness_db, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?",
                                                     job) == [(0,)]
                assert st["open_hitl"], "the job neither parked for approval nor opened a ticket"
    finally:  # the recordings are the point of the run: always report them, even if an assertion above failed
        recorded = sorted(p.name for p in rec.glob("*.json")) if rec.exists() else []
        print(f"recorded {len(recorded)} answer(s) into {rec}: {recorded}")
    assert recorded, "the live run recorded nothing"


# The requests the connected path would send that are NOT recorded (reported, never fabricated).
MISSING_KEY_WITH_SCHEDULE_RISK = planner_key(set(CONNECTED_SERVERS) | {"mcp-schedule-risk"})


async def classify_key() -> str:
    """Key of ``parse_goal``'s classification request on the connected path (amberd drops ``procure_package`` when the
    procurement servers are not all enabled, which changes the job_type enum in the schema)."""
    from amber_harness.llm import LlmUnavailable
    from amber_harness.planner.goals import parse_goal
    seen: dict[str, Any] = {}

    class Capture:
        async def complete(self, *, system, messages, schema):
            seen.update(system=system, messages=messages, schema=schema)
            raise LlmUnavailable("capture only")

    templates = load_templates(ROOT / "config" / "templates")
    templates.pop("procure_package", None)
    gs, _ = await parse_goal(GOAL, {}, templates, Capture())
    assert gs["job_type"] == "generic"  # the deterministic fallback the connected run used
    return request_key(MODEL, seen["system"], seen["messages"], seen["schema"])


async def test_report_unrecorded_request_keys():
    key = await classify_key()
    assert not (REPLAY_DIR / f"{key}.json").exists()
    assert not (REPLAY_DIR / f"{MISSING_KEY_WITH_SCHEDULE_RISK}.json").exists()
    print(f"\ngoal classification key (NOT recorded; deterministic fallback used): {key}"
          f"\nadaptive planner key with mcp-schedule-risk enabled (NOT recorded): {MISSING_KEY_WITH_SCHEDULE_RISK}")


# ================================================================================================ in-process routing
class PricedWorld(World):
    """The held-out world (fixture specialist data, real engine/SQLite/SandboxMail) with the shipped pricing table, as
    amberd runs it: the budget guard prices every planner call against it."""

    def _engine(self) -> Engine:
        return Engine(HarnessStore(self.tmp / "harness.db"), handlers={**BUILTIN_HANDLERS, "mcp.call": McpCall(self.endpoints)},
                      connectors=self.connectors, clock=self.clock, pricing=PRICING, retry_base_seconds=0.01)


class CountingLLM:
    """A priced provider that answers the goal classification (nothing grounded) and the planner (held-out plan A)."""

    model = MODEL

    def __init__(self, tokens: tuple[int, int] = (10, 10)) -> None:
        self.calls: list[str] = []
        self.tokens = tokens

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        usage = LlmUsage(calls=1, input_tokens=self.tokens[0], output_tokens=self.tokens[1], models=[MODEL])
        if "outcome" in schema.get("properties", {}):
            self.calls.append("plan")
            return LlmResult(scenarios.PLAN_A, usage)
        self.calls.append("goal")
        return LlmResult({"job_type": "generic", **dict.fromkeys(GOAL_FIELDS)}, usage)


@pytest.fixture
def clean_env(monkeypatch):
    for k in KEYS + ("AMBER_LLM_RECORD", "AMBER_ADAPTIVE_PLANNER", "AMBER_CATALOG_PLANNER", "AMBER_LLM_PROVIDERS",
                     "AMBER_LLM_REPLAY_DIR", "AMBER_ANTHROPIC_MODEL", "AMBER_CLAUDE_MODEL", "AMBER_IDENTITY_DB"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


async def _create(w: World, router: Any, *, req: str = "unfamiliar-req-1", max_usd: float = 5.0) -> tuple[str, dict]:
    from amberd import server as srv
    server = srv.build_server(w.engine, templates=load_templates(ROOT / "config" / "templates"), servers_cfg=[],
                              endpoints=w.endpoints, router=router)
    async with Client(server) as c:
        env = await tool(c, "create_procurement_job", {"goal_text": GOAL, "client_request_id": req, "max_usd": max_usd})
        job = env["result"]["job_id"]
        return job, (await tool(c, "get_job_state", {"job_id": job}))["result"]


@pytest.fixture
async def world(tmp_path):
    w = PricedWorld(tmp_path)
    await w.engine.start()
    yield w
    await w.close()


def counts(w: World, job: str) -> dict[str, int]:
    db = w.tmp / "harness.db"
    return {"nodes": rows(db, "SELECT COUNT(*) FROM dag_nodes WHERE job_id=?", job)[0][0],
            "ledger": rows(db, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", job)[0][0], "mail": w.mail_count()}


async def test_default_route_plans_with_a_configured_model_and_no_flag(clean_env, world):
    llm = CountingLLM()
    job, st = await _create(world, RoutedStructuredLLM([llm]))
    assert llm.calls == ["goal", "plan"], "no flag set: the adaptive planner is the default for an untemplated goal"
    nodes = dict(rows(world.tmp / "harness.db", "SELECT node_id, node_type FROM dag_nodes WHERE job_id=?", job))
    assert nodes["email_pm"] == "effect.email" and nodes["ask"] == "hitl.approval"
    assert counts(world, job)["ledger"] == 0 and world.mail_count() == 0


async def test_no_model_configured_opens_a_clear_ticket_and_sends_nothing(clean_env, world):
    job, st = await _create(world, None)
    [t] = st["open_hitl"]
    assert t["title"] == "Capability gap: no template and no planner model configured for job type 'generic'"
    assert "no planner model is configured" in t["question"] and "Nothing was sent" in t["question"]
    assert counts(world, job) == {"nodes": 0, "ledger": 0, "mail": 0}


async def test_configured_model_without_a_recording_is_a_ticket_not_a_silent_failure(clean_env, world, tmp_path):
    # Replay-only provider (no key) over an EMPTY replay dir: the planner request misses and nothing is fabricated.
    clean_env.setenv("AMBER_LLM_PROVIDERS", "anthropic")
    clean_env.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path / "empty-replay"))
    job, st = await _create(world, structured_llm_from_env())
    [t] = st["open_hitl"]
    assert t["title"] == f"CAPABILITY_GAP: {PRODUCT_NAME} cannot plan this job safely"
    assert "no recorded response" in t["question"] and "Nothing was sent" in t["question"]
    assert counts(world, job) == {"nodes": 0, "ledger": 0, "mail": 0}


async def test_explicit_opt_out_never_calls_the_planner(clean_env, world):
    clean_env.setenv("AMBER_ADAPTIVE_PLANNER", "0")
    llm = CountingLLM()
    job, st = await _create(world, RoutedStructuredLLM([llm]))
    assert llm.calls == ["goal"]
    [t] = st["open_hitl"]
    assert t["title"].startswith("Capability gap: no catalog plan") and counts(world, job)["nodes"] == 0


async def test_budget_guard_runs_before_the_default_planner_call(clean_env, world):
    # One classification call costs $0.07 at config/pricing.yaml (10000 in x $2 + 5000 out x $10 per MTok on
    # claude-sonnet-5-5) > max_usd 0.05 (the contract minimum), so the guard refuses the planner call BEFORE the provider.
    llm = CountingLLM(tokens=(10_000, 5_000))
    job, st = await _create(world, RoutedStructuredLLM([llm]), max_usd=0.05)
    assert llm.calls == ["goal"], "the planner must not be called once the job budget is spent"
    [t] = st["open_hitl"]
    assert t["title"].startswith("BUDGET_EXCEEDED") and counts(world, job) == {"nodes": 0, "ledger": 0, "mail": 0}


async def test_replans_are_capped_before_any_model_call(clean_env, world):
    llm = CountingLLM()
    job, _ = await _create(world, RoutedStructuredLLM([llm]))
    clean_env.setenv("AMBER_ADAPTIVE_PLANNER", "1")  # steering replans stay explicit opt-in
    clean_env.setattr(steering, "MAX_PLAN_REVISIONS", 0)
    before = list(llm.calls)
    with pytest.raises(ToolFailure) as e:
        await steering.steer(world.engine, job, "Change the plan: skip the reminders", True, "pm",
                             router=RoutedStructuredLLM([llm]), endpoints=world.endpoints, available_servers=set(world.endpoints))
    assert e.value.code == "CONFLICT" and "re-planned" in str(e.value)
    assert llm.calls == before, "the planner was called past the replan cap"


async def test_recording_mode_records_this_path_then_replays_it(clean_env, world, tmp_path):
    """``AMBER_LLM_PROVIDERS=claude_code AMBER_LLM_RECORD=1 AMBER_LLM_REPLAY_DIR=<fresh>`` records exactly the requests this
    path sends. The CLI itself is STUBBED (``_call``): no real model or CLI runs here."""
    from amber_specialist_common import cli_providers
    rec = tmp_path / "fresh-recordings"
    clean_env.setenv("AMBER_LLM_PROVIDERS", "claude_code")
    clean_env.setenv("AMBER_LLM_RECORD", "1")
    clean_env.setenv("AMBER_LLM_REPLAY_DIR", str(rec))
    stub = CountingLLM()

    async def fake_call(self, *, system, messages, schema, cwd):
        r = await stub.complete(system=system, messages=messages, schema=schema)
        return r.data, LlmUsage(calls=1, input_tokens=10, output_tokens=10, models=[self.model], subscription=True)

    clean_env.setattr(cli_providers.ClaudeCodeStructuredLLM, "_call", fake_call)
    job, st = await _create(world, structured_llm_from_env())
    assert stub.calls == ["goal", "plan"]
    key = planner_key(set(world.endpoints), model=f"claude_code:{MODEL}")
    recorded = json.loads((rec / f"{key}.json").read_text())
    assert recorded["provider"] == "claude_code" and recorded["response"] == scenarios.PLAN_A
    assert len(list(rec.glob("*.json"))) == 2  # goal classification + adaptive plan
    assert not any("CAPABILITY_GAP" in t["title"] or "Capability gap" in t["title"] for t in st["open_hitl"])
    spans = rows(world.tmp / "harness.db", "SELECT name, cost_usd FROM telemetry_spans WHERE trace_id=? AND span_kind='LLM'", job)
    assert {n for n, _ in spans} == {"planner.goal", "planner.adaptive"} and all(c is not None for _, c in spans)

    # Replay of that fresh recording: recording off and the CLI stub now fails if reached.
    clean_env.delenv("AMBER_LLM_RECORD")

    async def no_call(self, **kw):
        raise AssertionError("replay must not reach the CLI")

    clean_env.setattr(cli_providers.ClaudeCodeStructuredLLM, "_call", no_call)
    job2, _ = await _create(world, structured_llm_from_env(), req="unfamiliar-req-2")
    nodes = dict(rows(world.tmp / "harness.db", "SELECT node_id, node_type FROM dag_nodes WHERE job_id=?", job2))
    assert nodes.get("email_pm") == "effect.email"


# ================================================================================================ production admission
def test_production_admission_accepts_the_new_default(tmp_path):
    """A valid production config with a planner provider configured (adaptive default ON, flag unset) is admitted, and so
    is the explicit opt-out; the planner default adds no production refusal."""
    from amberd.production import bootstrap, validate
    state = tmp_path / "state"
    meta = bootstrap(str(state), tenant_name="T", project_name="P", admin_subject="admin@example.invalid",
                     url="http://127.0.0.1:19799", secrets_dir=str(tmp_path / "secrets"))
    env = {line.split("=", 1)[0]: json.loads(line.split("=", 1)[1])
           for line in Path(meta["environment_file"]).read_text().splitlines()}
    config = tmp_path / "config"
    shutil.copytree(ROOT / "config", config)
    cfg = yaml.safe_load((config / "servers.yaml").read_text())
    for row in cfg["servers"]:
        row["enabled"] = row["server"] in CONNECTED_SERVERS
    (config / "servers.yaml").write_text(yaml.safe_dump(cfg))
    args = Namespace(db=str(state / "harness.db"), blob_dir=str(state / "blobs"), config=str(config), transport="http",
                     eval_fixtures=False, clock_file=None)
    env |= {"AMBER_LLM_PROVIDERS": "claude_code", "AMBER_LLM_REPLAY_DIR": str(tmp_path / "replay")}
    for extra in ({}, {"AMBER_ADAPTIVE_PLANNER": "0"}, {"AMBER_ADAPTIVE_PLANNER": "1"}):
        profile = validate(args, env | extra)
        assert profile.enabled and profile.required_servers == frozenset(CONNECTED_SERVERS)
