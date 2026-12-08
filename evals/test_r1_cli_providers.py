"""#29 R1-M5: subscription CLI providers. Offline labelling tests (no CLI, no network) + owner-run live tests.

Live tests (``-m live``) make ONE real quote extraction per provider through the logged-in CLI. They are skipped
when the binary (or, for codex, AMBER_CODEX_HOME) is absent and are never run in CI.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_economics as rep  # noqa: E402
from test_report_economics import _build, _span_run  # noqa: E402

SCRIPT = ["uv", "run", "--all-packages", "python", "evals/report_economics.py"]


def _sub_cfg(provider: str, monkeypatch) -> dict:
    monkeypatch.setenv("AMBER_CODEX_HOME", "/not/read/by/this/test")
    return rep.configure(True, provider, None)


@pytest.mark.parametrize("provider,model_var", [("claude_code", "AMBER_CLAUDE_MODEL"), ("codex_cli", "AMBER_CODEX_MODEL")])
def test_configure_subscription_provider(provider, model_var, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(k, raising=False)  # no API key is needed or wanted
    cfg = _sub_cfg(provider, monkeypatch)
    assert cfg["subscription"] is True and cfg["provider"] == provider and cfg["label"] == "live"
    assert cfg["env_set"]["AMBER_QUOTE_EXTRACTOR"] == cfg["env_set"]["AMBER_SPEC_EXTRACTOR"] == provider
    assert cfg["env_set"]["AMBER_LLM_PROVIDERS"] == provider and cfg["env_set"][model_var] == cfg["models_configured"][0]
    assert {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"} <= set(cfg["env_unset"])  # keys removed from the children
    assert not (set(cfg["env_set"]) & {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})


def test_codex_needs_an_isolated_home(monkeypatch):
    monkeypatch.delenv("AMBER_CODEX_HOME", raising=False)
    with pytest.raises(SystemExit, match="AMBER_CODEX_HOME"):
        rep.configure(True, "codex_cli", None)


def test_unpriced_subscription_model_is_refused_up_front(monkeypatch):
    monkeypatch.setenv("AMBER_CODEX_HOME", "x")
    with pytest.raises(SystemExit, match="no price"):
        rep.configure(True, "codex_cli", "some-unpriced-model")


@pytest.mark.parametrize("provider", ["claude_code", "codex_cli"])
def test_subscription_run_is_labelled_tokens_measured_cost_imputed_never_measured(provider, monkeypatch):
    cfg = _sub_cfg(provider, monkeypatch)
    runs = [_span_run(1, 1000, 10.0), _span_run(2, 3000, 12.0)]
    data = _build(cfg, runs)
    assert data["verdict"] == data["cost"]["verdict"] == "TOKENS_MEASURED_COST_IMPUTED"
    assert data["cost"]["basis"] == data["cost_basis"] == "SUBSCRIPTION (imputed at list API price)"
    assert data["latency"]["verdict"] == "MEASURED"  # wall clock really was measured
    assert data["cost"]["usd_per_run"]["per_run"] == [0.003, 0.005]
    assert data["tokens_all_runs"]["input_tokens"] > 0 and "SUBSCRIPTION" in data["non_production_warning"]
    md = rep.markdown(data)
    assert "TOKENS_MEASURED_COST_IMPUTED" in md and "(mode: live)" in md
    assert "MEASURED (mode" not in md.replace("TOKENS_MEASURED_COST_IMPUTED", "")

    # the same preconditions as MEASURED still apply: an errored run or a missing usage channel is INCONCLUSIVE
    bad = _span_run(2, 1000, 10.0)
    bad.update(exit_code=1, errored=True)
    assert _build(cfg, [_span_run(1, 1000, 10.0), bad])["verdict"] == "INCONCLUSIVE"
    no_channel = _span_run(1, 1000, 10.0)
    no_channel["_spans"]["mcp"][0]["usage"] = None
    assert _build(cfg, [no_channel])["cost"]["verdict"] == "INCONCLUSIVE"


def test_api_providers_still_say_measured():
    cfg = {"label": "live", "provider": "anthropic", "production": True, "models_configured": ["claude-sonnet-5-5"],
           "env_set": {}, "pricing_version": "p", "pricing_note": None}
    data = _build(cfg, [_span_run(1, 1000, 10.0)])
    assert data["verdict"] == "MEASURED" and data["cost_basis"] is None


def test_cli_accepts_provider_and_requires_live():
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY")}
    r = subprocess.run(SCRIPT + ["--runs", "1", "--provider", "claude_code", "--out", "var/economics-test-unused"],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 2 and "--provider only applies with --live" in r.stderr  # parsed (valid choice), nothing ran
    r = subprocess.run(SCRIPT + ["--runs", "1", "--provider", "nope"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 2 and "claude_code" in r.stderr and "codex_cli" in r.stderr
    assert not (ROOT / "var/economics-test-unused").exists()


# ----------------------------------------------------------------------------- live (owner-run only)
@pytest.mark.live
@pytest.mark.anyio
@pytest.mark.parametrize("provider,binary", [("claude_code", "claude"), ("codex_cli", "codex")])
async def test_live_one_real_quote_extraction(provider, binary, tmp_path, monkeypatch):
    from amber_connectors_sdk.blobs import BlobStore
    from amber_schemas.testing import unexpected_nulls
    from amber_schemas.validate import validate_boundary
    from amber_specialist_common.blobio import put_json
    from mcp import Client
    from mcp_bid_leveler.server import build_server as bid_server
    from mcp_doc_parser.server import build_server as doc_server

    if not shutil.which(binary):
        pytest.skip(f"`{binary}` CLI is not installed / not on PATH")
    if provider == "codex_cli" and not os.environ.get("AMBER_CODEX_HOME"):
        pytest.skip("AMBER_CODEX_HOME (isolated, logged-in CODEX_HOME) is not set")
    scenario = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
    store = BlobStore(tmp_path / "blobs")
    source, _ = store.put_bytes((ROOT / "fixtures/rendered/VB_pricing.xlsx").read_bytes())
    monkeypatch.setenv("AMBER_QUOTE_EXTRACTOR", provider)
    monkeypatch.setenv("AMBER_LLM_RECORD", "1")
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path / "replay"))
    async with Client(doc_server(str(store.root))) as parser:
        parsed = (await parser.call_tool("parse_xlsx", {"artifact_id": source})).structured_content
    args = {"parsed_doc_refs": [put_json(store, parsed["result"])], "vendor_id": "V-B",
            "package_id": scenario["project"]["package_id"], "scope_items": scenario["scope_items"]}
    async with Client(bid_server(store=store)) as bid:
        live = (await bid.call_tool("extract_quote", args)).structured_content
        validate_boundary("mcp-bid-leveler", "extract_quote", live)
        assert live["status"] != "ERROR", live.get("error")
        assert unexpected_nulls(live) == []
        usage = [w for w in live.get("warnings", []) if w["code"] == "LLM_USAGE"]
        assert usage and "SUBSCRIPTION (imputed at list API price)" in usage[0]["message"]
        recs = [json.loads(p.read_text()) for p in (tmp_path / "replay").glob("*.json")]
        assert recs and all(r["provider"] == provider for r in recs)
        replay = (await bid.call_tool("extract_quote", args)).structured_content
        replay_usage = [w for w in replay.get("warnings", []) if w["code"] == "LLM_USAGE"]
        assert replay["result"] == live["result"]
        assert replay_usage and "replay=True" in replay_usage[0]["message"] and "cost_usd=0.0" in replay_usage[0]["message"]
