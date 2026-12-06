#!/usr/bin/env python
"""T-17 economics + latency reporter (blueprint section 10; GitHub issue #13).

    uv run --all-packages python evals/report_economics.py --runs 10 --live            # production provider
    uv run --all-packages python evals/report_economics.py --runs 10 --live --provider groq   # NON-production test provider
    uv run --all-packages python evals/report_economics.py --runs 3                    # replay/offline (no LLM, no keys)

Every run executes the REAL flagship Alpha flow: ``evals/test_wave2_procurement_e2e.py::
test_alpha_award_flips_on_rendered_rev_b`` in a pytest subprocess (amberd + seven real MCP server
subprocesses, rendered fixtures, Rev B award flip). The test's ``--basetemp`` is kept, and this script
then reads ``telemetry_spans`` / ``v_job_economics`` from the harness SQLite DB it left behind. No LLM is
involved in any number computed here (statistics are plain Python).

Method (also written into the report):
* latency per node type: NODE spans (``telemetry_spans.name`` = node type; checked against
  ``dag_nodes.node_type``), attempts whose outcome is SUCCEEDED, pooled over all runs. Percentiles use linear
  interpolation between closest ranks (numpy's default "linear" method): h = (n-1)*p/100.
  Attempts that only parked (outcome WAITING) are counted but not timed as work.
* cost per run = amberd LLM spans (priced by config/pricing.yaml) + specialist LLM usage that the harness copies
  from each specialist envelope's ``LLM_USAGE`` warning into ``MCP_CALL`` span attrs (``specialist_usage``).
* ``--provider claude_code|codex_cli`` (subscription CLIs, local testing only): the cost verdict is
  TOKENS_MEASURED_COST_IMPUTED, never MEASURED: tokens are measured, cost is imputed at pricing.yaml list price and
  is not a billed amount. Same preconditions as MEASURED otherwise.
* verdict MEASURED only if: ``--live``, a production provider, zero errored runs, the specialist-usage channel
  was present on every specialist call, and at least one LLM call was observed. Otherwise INCONCLUSIVE.

Secrets: API keys are read from the environment, passed only to the child processes' environment, scrubbed from
the saved logs, and never written to the report (only variable NAMES appear).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEST_FILE = "evals/test_wave2_procurement_e2e.py"
TEST_ID = f"{TEST_FILE}::test_alpha_award_flips_on_rendered_rev_b"
SECRET_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY")
STATE_TIMEOUT_S = 180  # the e2e test's until_state deadline is 40 s; the V-C OCR scan alone takes ~22 s, so a loaded machine flaked
SPECIALIST_LLM_SERVERS = ("mcp-bid-leveler", "mcp-spec-compliance")
PERCENTILE_METHOD = "linear interpolation between closest ranks (numpy 'linear'): h=(n-1)*p/100"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_DEFAULT_MODEL = "openai/gpt-oss-120b"
REPLAY_COST = "INCONCLUSIVE (not a live run)"
SUBSCRIPTION_PROVIDERS = ("claude_code", "codex_cli")  # logged-in CLIs: tokens measured, cost imputed at list price
SUBSCRIPTION_VERDICT = "TOKENS_MEASURED_COST_IMPUTED"
SUBSCRIPTION_COST_BASIS = "SUBSCRIPTION (imputed at list API price)"


# ----------------------------------------------------------------------------- statistics
def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    h = (len(s) - 1) * p / 100
    lo, hi = math.floor(h), math.ceil(h)
    return s[lo] + (s[hi] - s[lo]) * (h - lo)


def summarize(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "min": None, "max": None, "mean": None}
    return {"n": len(values), "p50": round(percentile(values, 50), 3), "p95": round(percentile(values, 95), 3),
            "min": min(values), "max": max(values), "mean": round(sum(values) / len(values), 3)}


# ----------------------------------------------------------------------------- fixtures / provenance
def fixture_manifest() -> tuple[str, list[dict[str, str]]]:
    """sha256 over lines ``<repo-relative path>\\0<file sha256>\\n`` for fixtures/scenario_alpha.json plus every
    fixtures/rendered/ file the Alpha test names, sorted by path."""
    used = sorted(set(re.findall(r'"([\w.\-]+\.(?:pdf|xlsx|eml))"', (ROOT / TEST_FILE).read_text())))
    paths = ["fixtures/scenario_alpha.json"] + [f"fixtures/rendered/{n}" for n in used]
    missing = [p for p in paths if not (ROOT / p).is_file()]
    if missing:
        raise SystemExit(f"fixture files named by {TEST_FILE} do not exist: {missing}")
    files = [{"path": p, "sha256": hashlib.sha256((ROOT / p).read_bytes()).hexdigest()} for p in sorted(paths)]
    top = hashlib.sha256("".join(f"{f['path']}\0{f['sha256']}\n" for f in files).encode()).hexdigest()
    return top, files


def sha_file(rel: str) -> str:
    return hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else "unknown"


# ----------------------------------------------------------------------------- provider configuration
def configure(live: bool, provider: str | None, model: str | None) -> dict[str, Any]:
    """-> {env_set, env_unset, label, production, models_configured, error?}. Never returns key values for display."""
    pricing = yaml.safe_load((ROOT / "config/pricing.yaml").read_text())
    if not live:
        return {"label": "replay", "provider": None, "production": None, "models_configured": [], "env_set": {
            "AMBER_QUOTE_EXTRACTOR": "table", "AMBER_SPEC_EXTRACTOR": "clause", "AMBER_PARAM_MAPPER": "regex"},
            "env_unset": [*SECRET_VARS, "AMBER_LLM_PROVIDERS", "AMBER_LLM_RECORD", "AMBER_LLM_REPLAY_DIR", "AMBER_LLM_MODEL"],
            "pricing_version": pricing["pricing_version"]}
    if provider is None:
        provider = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai" if os.environ.get("OPENAI_API_KEY") else None
        if provider is None:
            raise SystemExit("--live needs a production provider key: set ANTHROPIC_API_KEY or OPENAI_API_KEY "
                             "(or pass --provider groq with GROQ_API_KEY for a NON-production test run)")
    if provider in SUBSCRIPTION_PROVIDERS:
        return configure_subscription(provider, model, pricing)
    key_var = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "groq": "GROQ_API_KEY"}[provider]
    if not os.environ.get(key_var):
        raise SystemExit(f"--provider {provider} needs {key_var} in the environment")
    extractor = {"anthropic": "claude", "openai": "openai", "groq": "groq"}[provider]
    env: dict[str, str] = {"AMBER_QUOTE_EXTRACTOR": extractor, "AMBER_SPEC_EXTRACTOR": extractor,
                           "AMBER_PARAM_MAPPER": extractor, "AMBER_CONFIG_DIR": str(ROOT / "config")}
    if provider == "anthropic":
        from amber_specialist_common.llm import MODEL
        used = MODEL
        env["AMBER_LLM_PROVIDERS"] = "anthropic"
        env["AMBER_ANTHROPIC_MODEL"] = MODEL
    else:
        used = model or os.environ.get("AMBER_LLM_MODEL") or (GROQ_DEFAULT_MODEL if provider == "groq" else None)
        if not used:
            raise SystemExit("--provider openai needs --model (or AMBER_LLM_MODEL); it must have a price in config/pricing.yaml")
        env.update(AMBER_LLM_MODEL=used, AMBER_LLM_PROVIDERS="openai", AMBER_OPENAI_MODEL=used)
        if provider == "groq":
            env["AMBER_OPENAI_BASE_URL"] = GROQ_BASE_URL  # the amberd planner speaks openai-compatible; the key is copied below
    if used not in pricing["models"]:
        raise SystemExit(f"model {used!r} has no price in config/pricing.yaml; its usage would fail pricing and every run would error")
    other = [v for v in SECRET_VARS if v != key_var and not (provider == "groq" and v == "OPENAI_API_KEY")]
    return {"label": "live", "provider": provider, "production": provider != "groq", "models_configured": [used],
            "env_set": env, "env_unset": [*other, "AMBER_LLM_RECORD", "AMBER_LLM_REPLAY_DIR"],
            "copy_key": {"OPENAI_API_KEY": "GROQ_API_KEY"} if provider == "groq" else {},
            "pricing_version": pricing["pricing_version"],
            "pricing_note": "price for this model is an unverified ASSUMPTION in config/pricing.yaml" if provider == "groq" else None}


def configure_subscription(provider: str, model: str | None, pricing: dict[str, Any]) -> dict[str, Any]:
    """claude_code / codex_cli: no API key (the CLI's own login is used); API keys are REMOVED from the children."""
    from amber_specialist_common.cli_providers import CLAUDE_DEFAULT_MODEL, CODEX_DEFAULT_MODEL
    if provider == "codex_cli" and not os.environ.get("AMBER_CODEX_HOME"):
        raise SystemExit("--provider codex_cli needs AMBER_CODEX_HOME (an isolated, logged-in CODEX_HOME with no MCP servers or proxies)")
    if provider == "claude_code":
        used, model_var = model or os.environ.get("AMBER_CLAUDE_MODEL") or CLAUDE_DEFAULT_MODEL, "AMBER_CLAUDE_MODEL"
    else:
        used, model_var = model or os.environ.get("AMBER_CODEX_MODEL") or CODEX_DEFAULT_MODEL, "AMBER_CODEX_MODEL"
    env = {"AMBER_QUOTE_EXTRACTOR": provider, "AMBER_SPEC_EXTRACTOR": provider, "AMBER_PARAM_MAPPER": provider,
           "AMBER_LLM_PROVIDERS": provider, model_var: used, "AMBER_CONFIG_DIR": str(ROOT / "config")}
    if used not in pricing["models"]:
        raise SystemExit(f"model {used!r} has no price in config/pricing.yaml; its imputed cost would be unavailable")
    return {"label": "live", "provider": provider, "production": False, "subscription": True, "models_configured": [used],
            "env_set": env, "env_unset": [*SECRET_VARS, "AMBER_LLM_RECORD", "AMBER_LLM_REPLAY_DIR"], "copy_key": {},
            "pricing_version": pricing["pricing_version"],
            "pricing_note": "subscription run: tokens measured, cost IMPUTED at list API price (not billed); local testing only"}


def child_env(cfg: dict[str, Any], run_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for k in cfg["env_unset"]:
        env.pop(k, None)
    env.update(cfg["env_set"])
    env["AMBER_E2E_STATE_TIMEOUT_S"] = str(STATE_TIMEOUT_S)
    for dst, src in cfg.get("copy_key", {}).items():
        env[dst] = os.environ[src]
    if cfg["label"] == "live":
        # Always a fresh, empty replay cache and no recording: a cache hit would be a $0 "free" call.
        env["AMBER_LLM_REPLAY_DIR"] = str(run_dir / "llm_cache_empty")
        env["AMBER_E2E_LIVE"] = "1"  # the hermetic specialist launcher passes extractor selection only on this opt-in
    return env


def scrub(text: str) -> str:
    for v in SECRET_VARS:
        s = os.environ.get(v)
        if s and len(s) >= 8:
            text = text.replace(s, "[REDACTED]")
    return text


# ----------------------------------------------------------------------------- one run
def execute_run(i: int, cfg: dict[str, Any], out: Path, timeout_s: int) -> dict[str, Any]:
    run_dir = out / f"run-{i}"
    log = out / f"run-{i}.pytest.log"
    cmd = [sys.executable, "-m", "pytest", TEST_ID, "-q", "-p", "no:cacheprovider", f"--basetemp={run_dir}"]
    t0, started = time.perf_counter(), datetime.now(UTC).isoformat()
    rec: dict[str, Any] = {"run": i, "started_at": started, "pytest_command": shlex.join(cmd), "basetemp": str(run_dir)}
    try:
        r = subprocess.run(cmd, cwd=ROOT, env=child_env(cfg, run_dir), capture_output=True, text=True, timeout=timeout_s)
        rec["exit_code"], output = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        rec["exit_code"] = None
        output = scrub(str(e.stdout or "")) + f"\nTIMEOUT after {timeout_s}s"
        rec["error"] = f"timeout after {timeout_s}s"
    rec["wall_clock_s"] = round(time.perf_counter() - t0, 3)
    out.mkdir(parents=True, exist_ok=True)
    log.write_text(scrub(output))
    rec["pytest_log"] = str(log)
    rec["pytest_summary"] = next((ln for ln in reversed(scrub(output).splitlines()) if re.search(r"\b(passed|failed|error)", ln)), "")
    rec["errored"] = rec["exit_code"] != 0
    if rec["errored"]:
        rec.setdefault("error", f"pytest exit code {rec['exit_code']}: {rec['pytest_summary']}")
    return rec


def read_run(run_dir: Path) -> dict[str, Any]:
    """Pull spans out of the harness DB left under the run's basetemp."""
    dbs = [p for p in run_dir.glob("*/harness.db") if not p.parent.is_symlink()]
    if len(dbs) != 1:
        return {"error": f"expected exactly one harness.db under {run_dir}, found {len(dbs)}"}
    c = sqlite3.connect(f"file:{dbs[0]}?mode=ro", uri=True)
    try:
        types = {(j, n): t for j, n, t in c.execute("SELECT job_id,node_id,node_type FROM dag_nodes")}
        nodes, llm, mcp = [], [], []
        for (trace, node_id, kind, name, model, i_tok, cw, cr, o_tok, cost, dur, status, attrs) in c.execute(
                "SELECT trace_id,node_id,span_kind,name,model,input_tokens,cache_write_tokens,cache_read_tokens,"
                "output_tokens,cost_usd,duration_ms,status,attrs FROM telemetry_spans"):
            a = json.loads(attrs or "{}")
            if kind == "NODE":
                nodes.append({"job": trace, "node_id": node_id, "type": types.get((trace, node_id), name), "type_from_name": name,
                              "ms": dur, "outcome": a.get("outcome", status), "status": status})
            elif kind == "LLM":
                llm.append({"name": name, "model": model, "input": i_tok, "cache_write": cw, "cache_read": cr,
                            "output": o_tok, "cost": cost, "ms": dur, "status": status,
                            "cost_unavailable": bool(a.get("cost_unavailable"))})
            elif kind == "MCP_CALL":
                mcp.append({"name": name, "ms": dur, "status": status, "usage": a.get("specialist_usage")})
        econ = [dict(zip(("job_id", "llm_calls", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
                          "cost_usd", "node_busy_ms"), row, strict=True)) for row in c.execute("SELECT * FROM v_job_economics")]
        jobs = [dict(zip(("job_id", "status"), row, strict=True)) for row in c.execute("SELECT job_id,status FROM jobs")]
    finally:
        c.close()
    return {"nodes": nodes, "llm": llm, "mcp": mcp, "v_job_economics": econ, "jobs": jobs, "harness_db": str(dbs[0])}


def run_economics(spans: dict[str, Any]) -> dict[str, Any]:
    llm_cost = sum(s["cost"] for s in spans["llm"])
    spec = [m["usage"] for m in spans["mcp"] if m["usage"] and m["usage"].get("llm_calls")]
    spec_cost = sum(u.get("cost_usd", 0.0) for u in spec)
    spec_uncosted = sum("cost_usd" not in u for u in spec)
    llm_uncosted = sum(bool(s.get("cost_unavailable")) for s in spans["llm"])
    tok = defaultdict(int)
    by_model: dict[str, dict[str, Any]] = defaultdict(lambda: {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                                                "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0})
    for s in spans["llm"]:
        m = by_model[s["model"] or "unknown"]
        m["calls"] += 1
        m["input_tokens"] += s["input"]
        m["output_tokens"] += s["output"]
        m["cache_read_tokens"] += s["cache_read"]
        m["cache_write_tokens"] += s["cache_write"]
        m["cost_usd"] += s["cost"]
    for u in spec:
        for model in u.get("models") or ["unknown"]:
            m = by_model[model]
            m["calls"] += u["llm_calls"]
            m["input_tokens"] += u.get("input_tokens", 0)
            m["output_tokens"] += u.get("output_tokens", 0)
            m["cost_usd"] += u.get("cost_usd", 0.0)
    for m in by_model.values():
        m["cost_usd"] = round(m["cost_usd"], 8)
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "calls"):
        tok[key] = sum(m[key] for m in by_model.values())
    return {"llm_spans_cost_unavailable": llm_uncosted, "specialist_usage_without_cost": spec_uncosted,
            "amberd_llm_calls": len(spans["llm"]), "amberd_llm_cost_usd": round(llm_cost, 8),
            "specialist_llm_calls": sum(u["llm_calls"] for u in spec), "specialist_llm_cost_usd": round(spec_cost, 8),
            "total_cost_usd": round(llm_cost + spec_cost, 8), "tokens": dict(tok), "by_model": dict(by_model),
            "v_job_economics_cost_usd": round(sum(e["cost_usd"] or 0.0 for e in spans["v_job_economics"]), 8),
            "node_busy_ms": sum(e["node_busy_ms"] or 0 for e in spans["v_job_economics"])}


def specialist_channel_present(spans: dict[str, Any]) -> tuple[int, int]:
    """(specialist MCP_CALL spans, how many carry the specialist_usage attr)."""
    # An INTERRUPTED call (R-35) never returned an envelope, so it has no usage to carry and is not a paid call.
    calls = [m for m in spans["mcp"] if m["name"].split("/")[0] in SPECIALIST_LLM_SERVERS and m["status"] != "INTERRUPTED"]
    return len(calls), sum(1 for m in calls if m["usage"] is not None)


# ----------------------------------------------------------------------------- report
def family(node_id: str | None) -> str:
    return (node_id or "?").split(":")[0]


def build_report(args: argparse.Namespace, cfg: dict[str, Any], runs: list[dict[str, Any]], started: str) -> dict[str, Any]:
    fixture_sha, fixture_files = fixture_manifest()
    by_type: dict[str, list[float]] = defaultdict(list)
    by_family: dict[str, list[float]] = defaultdict(list)
    outcomes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_tool: dict[str, list[float]] = defaultdict(list)
    mcp_total: dict[str, float] = defaultdict(float)
    node_mismatch = 0
    per_run_cost, per_run_wall, per_run_busy = [], [], []
    spec_calls = spec_with_channel = 0
    llm_uncosted = spec_uncosted = 0
    models_observed: set[str] = set()
    llm_calls_total = 0
    tokens_total: dict[str, int] = defaultdict(int)
    by_model_total: dict[str, dict[str, Any]] = {}
    for r in runs:
        sp = r.pop("_spans", None)
        if sp is None or "error" in sp:
            r["errored"] = True
            r.setdefault("error", (sp or {}).get("error", "no spans"))
            continue
        for n in sp["nodes"]:
            outcomes[n["type"]][n["outcome"]] += 1
            node_mismatch += n["type"] != n["type_from_name"]
            if n["outcome"] == "SUCCEEDED" and n["ms"] is not None:
                by_type[n["type"]].append(n["ms"])
                by_family[family(n["node_id"])].append(n["ms"])
        for m in sp["mcp"]:
            if m["ms"] is not None:
                by_tool[m["name"]].append(m["ms"])
                mcp_total[m["name"].split("/")[0]] += m["ms"]
        e = run_economics(sp)
        calls, with_channel = specialist_channel_present(sp)
        spec_calls += calls
        spec_with_channel += with_channel
        llm_uncosted += e["llm_spans_cost_unavailable"]
        spec_uncosted += e["specialist_usage_without_cost"]
        r["economics"] = e
        r["jobs"] = sp["jobs"]
        r["harness_db"] = sp["harness_db"]
        llm_calls_total += e["amberd_llm_calls"] + e["specialist_llm_calls"]
        models_observed.update(e["by_model"])
        for k, v in e["tokens"].items():
            tokens_total[k] += v
        for model, m in e["by_model"].items():
            t = by_model_total.setdefault(model, {k: 0 for k in m})
            for k, v in m.items():
                t[k] += v
        per_run_cost.append(e["total_cost_usd"])
        per_run_busy.append(e["node_busy_ms"])
        if not r["errored"]:
            per_run_wall.append(r["wall_clock_s"])
    errored = [r["run"] for r in runs if r["errored"]]
    channel_ok = spec_calls > 0 and spec_with_channel == spec_calls

    reasons: list[str] = []
    cost_reasons: list[str] = []
    if cfg["label"] == "replay":
        cost_reasons.append("not a live run (replay/offline: no LLM called)")
    elif cfg["production"] is False and not cfg.get("subscription"):
        cost_reasons.append(f"provider {cfg['provider']!r} is a NON-production test provider; its price in config/pricing.yaml is an unverified assumption")
    if errored:
        reasons.append(f"{len(errored)} of {len(runs)} runs errored (runs {errored})")
    if not channel_ok:
        cost_reasons.append(f"specialist LLM usage not captured: {spec_with_channel}/{spec_calls} specialist calls carried specialist_usage")
    if llm_uncosted:
        cost_reasons.append(f"{llm_uncosted} amberd LLM span(s) had no price (cost_unavailable: model missing from pricing.yaml); their cost is not in the total")
    if spec_uncosted:
        cost_reasons.append(f"{spec_uncosted} specialist LLM usage record(s) with llm_calls > 0 lack a complete cost_usd (message truncated or malformed); their cost is not in the total")
    if cfg["label"] == "live" and llm_calls_total == 0:
        cost_reasons.append("live run observed 0 LLM calls (extractors did not call a model)")
    ok_verdict = SUBSCRIPTION_VERDICT if cfg.get("subscription") else "MEASURED"
    cost_verdict = "INCONCLUSIVE" if (reasons or cost_reasons) else ok_verdict
    latency_verdict = "INCONCLUSIVE" if errored else "MEASURED"

    cost_block: dict[str, Any] = {"verdict": cost_verdict, "reasons": reasons + cost_reasons}
    if cfg.get("subscription"):
        cost_block["basis"] = SUBSCRIPTION_COST_BASIS
    if cost_verdict == ok_verdict:
        cost_block["usd_per_run"] = {"mean": round(sum(per_run_cost) / len(per_run_cost), 6), "min": min(per_run_cost),
                                     "max": max(per_run_cost), "per_run": per_run_cost}
    else:
        cost_block["usd_per_run"] = REPLAY_COST if cfg["label"] == "replay" else "INCONCLUSIVE"
    cost_block["observed_unverified_usd_per_run"] = per_run_cost if cfg["label"] == "live" else None

    pricing_note = cfg.get("pricing_note")
    mcp_sum = sum(mcp_total.values()) or 1.0
    top_server = max(mcp_total.items(), key=lambda kv: kv[1])[0] if mcp_total else None
    busy = sum(per_run_busy)
    wall = sum(r["wall_clock_s"] for r in runs if "economics" in r and not r["errored"])
    return {
        "report": "T-17 economics and latency",
        "mode": cfg["label"],
        "provider": cfg["provider"],
        "production_provider": cfg["production"],
        "non_production_warning": (f"SUBSCRIPTION provider ({cfg['provider']}): tokens measured, cost imputed at list API price, "
                                   "not billed; local testing only, never T-17 evidence")
                                  if cfg.get("subscription") else
                                  "NON-PRODUCTION test provider (groq): numbers are plumbing checks, never T-17 evidence"
                                  if cfg["production"] is False else None,
        "cost_basis": SUBSCRIPTION_COST_BASIS if cfg.get("subscription") else None,
        "verdict": "INCONCLUSIVE" if (reasons or cost_reasons) else ok_verdict,
        "verdict_reasons": reasons + cost_reasons,
        "command": "python " + shlex.join(sys.argv),
        "python": sys.executable,
        "cwd": str(Path.cwd()),
        "git_head": git("rev-parse", "HEAD"),
        "git_dirty": bool(git("status", "--porcelain")),
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "flow": {"test": TEST_ID, "state_wait_deadline_s": STATE_TIMEOUT_S, "harness_test_sha256": sha_file(TEST_FILE),
                 "description": "amberd + 7 real MCP server subprocesses; rendered Alpha fixtures; Rev B award flip (2 jobs: Alpha + unknown-vendor negative case)"},
        "fixture_sha256": fixture_sha,
        "fixture_sha_method": "sha256 over sorted lines '<path>\\0<file sha256>\\n' for fixtures/scenario_alpha.json + the fixtures/rendered/ files named in the Alpha test",
        "fixture_files": fixture_files,
        "ground_truth_sha256": sha_file("fixtures/ground_truth.json"),
        "runs_requested": args.runs,
        "runs_attempted": len(runs),
        "runs_errored": len(errored),
        "errored_runs": errored,
        "models": {"configured": cfg["models_configured"], "observed_in_spans": sorted(models_observed),
                   "pricing_version": cfg["pricing_version"], "pricing_note": pricing_note},
        "env_vars_set_for_children": sorted(cfg["env_set"]) + sorted(cfg.get("copy_key", {})),
        "limiting_resource": {
            "summary": (f"cumulative MCP call time is led by {top_server} ({round(100 * mcp_total[top_server] / mcp_sum, 1)}% of it); "
                        f"node busy time is {round(100 * busy / 1000 / wall, 1) if wall else 'n/a'}% of pytest wall clock, the rest being process spawn, "
                        "pytest start-up and the test's 0.1 s state polling"
                        + ("; no LLM time in replay" if cfg["label"] == "replay" else
                           "; provider API latency/rate limits are not separated from specialist compute")) if mcp_total else "no MCP spans",
            "mcp_call_ms_by_server": {k: round(v) for k, v in sorted(mcp_total.items())},
            "node_busy_ms_total": busy, "pytest_wall_clock_s_total": round(wall, 3)},
        "cost": cost_block,
        "tokens_all_runs": dict(tokens_total),
        "tokens_by_model_all_runs": by_model_total,
        "specialist_usage_captured": channel_ok,
        "specialist_usage_capture": {
            "mechanism": "harness copies each specialist envelope's LLM_USAGE warning into the MCP_CALL span attrs.specialist_usage "
                         "(amber_harness.outbound._call); the envelope 'telemetry' field is frozen at zero by the schema",
            "specialist_calls_seen": spec_calls, "with_usage_attr": spec_with_channel,
            "limits": ["specialist cache_read/cache_write token counts are not in the LLM_USAGE warning (cost_usd inside it does include them)",
                       "specialist cost is not added to jobs.spent_usd / v_job_economics / the max_usd budget guard",
                       "the warning message is truncated at 900 characters by the specialists"]},
        "latency": {
            "verdict": latency_verdict,
            "method": PERCENTILE_METHOD,
            "unit": "ms",
            "scope": "NODE spans with outcome SUCCEEDED pooled over all runs and both jobs; parked (WAITING) attempts counted, not timed",
            "node_type_source": "dag_nodes.node_type joined on (job, node_id); mismatches vs span name: " + str(node_mismatch),
            "by_node_type": {k: {**summarize(v), "attempt_outcomes": dict(outcomes[k])} for k, v in sorted(by_type.items())},
            "node_types_only_parked_or_failed": sorted(set(outcomes) - set(by_type)),
            "by_node_family": {k: summarize(v) for k, v in sorted(by_family.items())},
            "by_mcp_tool": {k: summarize(v) for k, v in sorted(by_tool.items())},
            "run_wall_clock_s": summarize(per_run_wall),
            "run_node_busy_ms": summarize(per_run_busy),
        },
        "runs": runs,
    }


def fmt(v: Any, nd: int = 0) -> str:
    return "-" if v is None else f"{v:,.{nd}f}"


def markdown(rep: dict[str, Any]) -> str:
    L = rep["latency"]
    out = [f"# T-17 economics and latency: {rep['verdict']} (mode: {rep['mode']})", ""]
    if rep["non_production_warning"]:
        out += [f"> **{rep['non_production_warning']}**", ""]
    out += [f"- command: `{rep['command']}`",
            f"- git HEAD: `{rep['git_head']}`{' (dirty tree)' if rep['git_dirty'] else ''}; started {rep['started_at']}, finished {rep['finished_at']}",
            f"- fixture SHA-256: `{rep['fixture_sha256']}` ({len(rep['fixture_files'])} files; method in JSON)",
            f"- flow: `{rep['flow']['test']}`",
            f"- runs: attempted {rep['runs_attempted']}, errored {rep['runs_errored']}",
            f"- models: configured {rep['models']['configured'] or 'none (deterministic extractors)'}, observed {rep['models']['observed_in_spans'] or 'none'}; pricing `{rep['models']['pricing_version']}`",
            f"- limiting resource: {rep['limiting_resource']['summary']}",
            f"- specialist LLM usage captured: **{rep['specialist_usage_captured']}** ({rep['specialist_usage_capture']['with_usage_attr']}/{rep['specialist_usage_capture']['specialist_calls_seen']} specialist calls carry it)"]
    if rep["verdict_reasons"]:
        out += ["- INCONCLUSIVE because: " + "; ".join(rep["verdict_reasons"])]
    c = rep["cost"]
    out += ["", "## Cost per run (USD)", ""]
    if isinstance(c["usd_per_run"], dict):
        u = c["usd_per_run"]
        out += ["| mean | min | max | runs |", "|---|---|---|---|", f"| {u['mean']:.4f} | {u['min']:.4f} | {u['max']:.4f} | {len(u['per_run'])} |"]
    else:
        out += [f"**{c['usd_per_run']}**"]
    t = rep["tokens_all_runs"]
    out += ["", f"Tokens over all runs: input {t.get('input_tokens', 0):,}, output {t.get('output_tokens', 0):,}, "
                f"cache read {t.get('cache_read_tokens', 0):,}, cache write {t.get('cache_write_tokens', 0):,}, LLM calls {t.get('calls', 0)}.", "",
            f"## Latency by node type (ms; {L['method']})", "",
            "| node type | n | p50 | p95 | min | max | other attempt outcomes |", "|---|---|---|---|---|---|---|"]
    for k, v in L["by_node_type"].items():
        other = ", ".join(f"{o}={n}" for o, n in sorted(v["attempt_outcomes"].items()) if o != "SUCCEEDED") or "-"
        out.append(f"| {k} | {v['n']} | {fmt(v['p50'], 1)} | {fmt(v['p95'], 1)} | {fmt(v['min'])} | {fmt(v['max'])} | {other} |")
    w, b = L["run_wall_clock_s"], L["run_node_busy_ms"]
    out += ["", "## Per-run end to end", "", "| metric | n | p50 | p95 | min | max |", "|---|---|---|---|---|---|",
            f"| pytest wall clock (s) | {w['n']} | {fmt(w['p50'], 2)} | {fmt(w['p95'], 2)} | {fmt(w['min'], 2)} | {fmt(w['max'], 2)} |",
            f"| node busy time (ms, v_job_economics) | {b['n']} | {fmt(b['p50'])} | {fmt(b['p95'])} | {fmt(b['min'])} | {fmt(b['max'])} |",
            "", "| run | exit | wall s | errored | LLM calls | $ (observed) |", "|---|---|---|---|---|---|"]
    for r in rep["runs"]:
        e = r.get("economics", {})
        calls = e.get("amberd_llm_calls", 0) + e.get("specialist_llm_calls", 0) if e else "-"
        usd = fmt(e.get("total_cost_usd"), 4) if e and rep["mode"] == "live" else "-"
        out.append(f"| {r['run']} | {r.get('exit_code')} | {r['wall_clock_s']} | {r['errored']} | {calls} | {usd} |")
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=10, help="Alpha flow executions (default 10, as in T-17)")
    ap.add_argument("--live", action="store_true", help="real LLM extractors; needs a provider key in the environment")
    ap.add_argument("--provider", choices=["anthropic", "openai", "groq", *SUBSCRIPTION_PROVIDERS],
                    help="with --live; default: anthropic if ANTHROPIC_API_KEY else openai. groq is a NON-production test provider; "
                         "claude_code / codex_cli drive the logged-in CLIs (verdict TOKENS_MEASURED_COST_IMPUTED, local testing only)")
    ap.add_argument("--model", help="model id for --provider openai / claude_code / codex_cli (must be priced in config/pricing.yaml)")
    ap.add_argument("--out", default="var/economics", help="output directory (default var/economics/)")
    ap.add_argument("--timeout-s", type=int, default=900, help="per-run timeout")
    ap.add_argument("--prune-runs", action="store_true", help="delete each run's basetemp (DBs, blobs, logs) after reading it")
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be >= 1")
    if args.provider and not args.live:
        ap.error("--provider only applies with --live")
    try:
        cfg = configure(args.live, args.provider, args.model)
    except SystemExit as e:  # configuration problem: nothing was run
        print(e.code, file=sys.stderr)
        return 2
    started = datetime.now(UTC)
    out = (Path(args.out) if Path(args.out).is_absolute() else ROOT / args.out) / started.strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    runs = []
    for i in range(1, args.runs + 1):
        rec = execute_run(i, cfg, out, args.timeout_s)
        rec["_spans"] = read_run(out / f"run-{i}") if (out / f"run-{i}").is_dir() else {"error": f"no basetemp for run {i}"}
        print(f"run {i}/{args.runs}: exit={rec['exit_code']} wall={rec['wall_clock_s']}s", file=sys.stderr)
        runs.append(rec)
        if args.prune_runs:
            import shutil
            shutil.rmtree(out / f"run-{i}", ignore_errors=True)
    rep = build_report(args, cfg, runs, started.isoformat())
    (out / "report.json").write_text(json.dumps(rep, indent=2, sort_keys=False) + "\n")
    (out / "report.md").write_text(markdown(rep))
    print(f"T-17 {rep['mode']} verdict={rep['verdict']} runs={rep['runs_attempted']} errored={rep['runs_errored']} report={out / 'report.md'} json={out / 'report.json'}",
          file=sys.stderr)
    return 1 if rep["runs_errored"] else 0


if __name__ == "__main__":
    sys.exit(main())
