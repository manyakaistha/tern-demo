"""T-17 reporter: end-to-end in replay mode (real subprocess, real amberd + MCP servers), plus the live-path
accounting that cannot spend money in CI (usage parsing from the real specialist warning, MEASURED arithmetic).

``test_replay_report_end_to_end`` runs the Alpha flow twice (~40-90 s per run on a loaded laptop, ~1.5-3 min total).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from amber_harness.outbound import specialist_usage
from amber_specialist_common.llm import LlmUsage, Pricing
from mcp_bid_leveler.extract import usage_warning

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_economics as rep  # noqa: E402

KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY")
SCRIPT = ["uv", "run", "--all-packages", "python", "evals/report_economics.py"]


def _run(*args: str, strip_keys: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not (strip_keys and k in KEYS)}
    return subprocess.run(SCRIPT + list(args), cwd=ROOT, env=env, capture_output=True, text=True, timeout=1500)


@pytest.mark.e2e
def test_replay_report_end_to_end(tmp_path):
    r = _run("--runs", "2", "--out", str(tmp_path))
    assert r.returncode == 0, r.stderr[-3000:]
    summary = r.stderr.strip().splitlines()[-1]
    assert summary.startswith("T-17 replay verdict=INCONCLUSIVE runs=2 errored=0")
    (stamp,) = list(tmp_path.iterdir())
    data = json.loads((stamp / "report.json").read_text())
    md = (stamp / "report.md").read_text()

    assert data["mode"] == "replay" and data["production_provider"] is None
    assert data["verdict"] == "INCONCLUSIVE" and data["cost"]["verdict"] == "INCONCLUSIVE"
    assert data["cost"]["usd_per_run"] == "INCONCLUSIVE (not a live run)"
    assert data["latency"]["verdict"] == "MEASURED"
    assert (data["runs_attempted"], data["runs_errored"]) == (2, 0)
    assert re.fullmatch(r"[0-9a-f]{64}", data["fixture_sha256"]) and re.fullmatch(r"[0-9a-f]{40}", data["git_head"])
    assert data["command"].startswith("python ") and "--runs 2" in data["command"]
    assert data["specialist_usage_captured"] is True
    assert data["specialist_usage_capture"]["specialist_calls_seen"] > 0
    assert data["tokens_all_runs"].get("calls", 0) == 0  # replay: no LLM
    types = data["latency"]["by_node_type"]
    assert {"procurement.quote", "decide.recommend", "procurement.po_draft", "mcp.call"} <= set(types)
    for node_type, row in types.items():
        assert row["p50"] is not None and row["p95"] is not None and row["p50"] <= row["p95"] <= row["max"], node_type
    assert types["procurement.quote"]["n"] == 10  # per Alpha run: 4 vendor quotes + the Rev B re-run of V-B
    assert all(r_["exit_code"] == 0 and Path(r_["harness_db"]).is_file() for r_ in data["runs"])
    assert "INCONCLUSIVE (not a live run)" in md and "| procurement.quote |" in md
    assert not any(k in json.dumps(data) for k in ("sk-", "gsk_"))


def test_live_refuses_without_a_provider_key():
    r = _run("--runs", "1", "--live", "--out", "var/economics-test-unused")
    assert r.returncode == 2 and "ANTHROPIC_API_KEY or OPENAI_API_KEY" in r.stderr
    r = _run("--runs", "1", "--live", "--provider", "groq", "--out", "var/economics-test-unused")
    assert r.returncode == 2 and "GROQ_API_KEY" in r.stderr
    assert not (ROOT / "var/economics-test-unused").exists()  # nothing ran


def test_specialist_usage_parses_the_real_specialist_warning():
    usage = LlmUsage(calls=2, input_tokens=1200, output_tokens=345, cache_read_tokens=50, cache_write_tokens=20, cache_write_1h_tokens=10,
                     reasoning_tokens=15, provider="anthropic", models=["claude-sonnet-5-5"])
    warning = usage_warning(usage, Pricing.default())
    got = specialist_usage({"warnings": warning})
    expected = Pricing.default().cost_usd(usage)
    assert got == {"llm_calls": 2, "input_tokens": 1200, "output_tokens": 345, "cache_read_tokens": 50,
                   "cache_write_tokens": 20, "cache_write_1h_tokens": 10, "reasoning_tokens": 15, "provider": "anthropic", "basis": "billed",
                   "cost_usd": expected, "pricing_version": Pricing.default().version, "models": ["claude-sonnet-5-5"]}
    assert specialist_usage({"warnings": [{"code": "EXTRACTOR_DISAGREEMENT", "message": "x"}]}) == {"llm_calls": 0}
    assert specialist_usage({}) == {"llm_calls": 0}


def _span_run(i, cost_in, wall):
    usage = {"llm_calls": 1, "input_tokens": cost_in, "output_tokens": 100, "cost_usd": cost_in / 1e6, "models": ["claude-sonnet-5-5"]}
    return {"run": i, "exit_code": 0, "errored": False, "wall_clock_s": wall, "started_at": "t", "_spans": {
        "nodes": [{"job": "j", "node_id": f"quote:V-{n}", "type": "procurement.quote", "type_from_name": "procurement.quote",
                   "ms": ms, "outcome": "SUCCEEDED", "status": "OK"} for n, ms in zip("ABC", (100, 200, 400), strict=True)],
        "llm": [{"name": "planner", "model": "claude-sonnet-5-5", "input": 1000, "cache_write": 0, "cache_read": 0,
                 "output": 10, "cost": 0.002, "ms": 5, "status": "OK"}],
        "mcp": [{"name": "mcp-bid-leveler/extract_quote", "ms": 50, "status": "OK", "usage": usage}],
        "v_job_economics": [{"job_id": "j", "llm_calls": 1, "input_tokens": 1000, "cache_read_tokens": 0, "cache_write_tokens": 0,
                             "output_tokens": 10, "cost_usd": 0.002, "node_busy_ms": 700}],
        "jobs": [{"job_id": "j", "status": "SUCCEEDED"}], "harness_db": "x"}}


def _build(cfg, runs):
    import argparse
    return rep.build_report(argparse.Namespace(runs=len(runs)), cfg, runs, "2026-01-01T00:00:00+00:00")


def _live_cfg(provider, production):
    return {"label": "live", "provider": provider, "production": production, "models_configured": ["claude-sonnet-5-5"],
            "env_set": {}, "pricing_version": "p", "pricing_note": None}


def test_live_accounting_is_measured_only_for_clean_production_runs():
    runs = [_span_run(1, 1000, 10.0), _span_run(2, 3000, 12.0), _span_run(3, 2000, 11.0)]
    data = _build(_live_cfg("anthropic", True), runs)
    assert data["verdict"] == "MEASURED"
    # per run = planner 0.002 + specialist cost_in/1e6
    assert data["cost"]["usd_per_run"]["per_run"] == [0.003, 0.005, 0.004]
    assert (data["cost"]["usd_per_run"]["mean"], data["cost"]["usd_per_run"]["min"], data["cost"]["usd_per_run"]["max"]) == (0.004, 0.003, 0.005)
    q = data["latency"]["by_node_type"]["procurement.quote"]
    assert (q["n"], q["p50"], q["p95"]) == (9, 200, 400)  # 3 runs x (100, 200, 400): h=(9-1)*.95=7.6 -> 400
    assert data["tokens_all_runs"]["input_tokens"] == 3 * 1000 + 6000 and data["models"]["observed_in_spans"] == ["claude-sonnet-5-5"]

    assert _build(_live_cfg("groq", False), [_span_run(1, 1000, 10.0)])["cost"]["verdict"] == "INCONCLUSIVE"
    bad = _span_run(2, 1000, 10.0)
    bad.update(exit_code=1, errored=True)
    one_error = _build(_live_cfg("anthropic", True), [_span_run(1, 1000, 10.0), bad])
    assert one_error["verdict"] == "INCONCLUSIVE" and one_error["runs_errored"] == 1 and one_error["latency"]["verdict"] == "INCONCLUSIVE"
    no_channel = _span_run(1, 1000, 10.0)
    no_channel["_spans"]["mcp"][0]["usage"] = None
    missing = _build(_live_cfg("anthropic", True), [no_channel])
    assert missing["specialist_usage_captured"] is False and missing["cost"]["verdict"] == "INCONCLUSIVE"
    no_llm = _span_run(1, 1000, 10.0)
    no_llm["_spans"].update(llm=[], mcp=[{"name": "mcp-bid-leveler/extract_quote", "ms": 5, "status": "OK", "usage": {"llm_calls": 0}}])
    assert _build(_live_cfg("anthropic", True), [no_llm])["cost"]["verdict"] == "INCONCLUSIVE"


def test_percentile_method():
    assert rep.percentile([1, 2, 3, 4], 50) == 2.5 and rep.percentile([5], 95) == 5 and rep.percentile([], 50) is None
    assert rep.percentile(list(range(1, 101)), 95) == pytest.approx(95.05)
