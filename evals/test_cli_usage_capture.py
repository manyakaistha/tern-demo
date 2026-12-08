"""Token and cost capture from the subscription CLIs: the parsers pinned on trimmed REAL CLI output.

``fixtures_cli_usage/`` holds stdout saved from real calls (session/thread ids and everything but the fields read here
removed). No CLI is spawned and no network or login is touched: ``run_cli`` returns the saved stdout.
Cases marked SYNTHETIC have no real recording.
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest
from amber_specialist_common import cli_providers as cp
from amber_specialist_common.llm import LlmRateLimited, LlmUsage, ReplayCache

FIXTURES = Path(__file__).resolve().parent / "fixtures_cli_usage"
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer"],
          "properties": {"answer": {"type": "string"}}}
MSGS = [{"role": "user", "content": "a small sum"}]
SYSTEM = "Answer."


@pytest.fixture
def anyio_backend():
    return "asyncio"


def replay_stdout(monkeypatch, name: str, rc: int = 0) -> None:
    out = (FIXTURES / name).read_text()

    async def fake_run(argv, **kw):
        return rc, out, ""

    monkeypatch.setattr(cp, "run_cli", fake_run)
    monkeypatch.setattr(cp, "resolve_binary", lambda binary: binary)


def llm(provider: str, tmp_path: Path, **kw):
    if provider == "codex_cli":
        kw.setdefault("codex_home", str(tmp_path / "never-read"))
    return cp.cli_llm(provider, cache=ReplayCache(tmp_path / "replay"), record=True, **kw)


async def run(provider_llm):
    return await provider_llm.complete(system=SYSTEM, messages=MSGS, schema=SCHEMA)


# ----------------------------------------------------------------------------- claude_code
@pytest.mark.anyio
async def test_claude_real_result_tokens_cost_models_then_replay(monkeypatch, tmp_path):
    replay_stdout(monkeypatch, "claude_code_haiku_result.json")
    claude = llm("claude_code", tmp_path, model="claude-haiku-5-5")
    live = await run(claude)
    assert live.usage == LlmUsage(
        calls=1, input_tokens=2, output_tokens=133, cache_read_tokens=0, cache_write_tokens=1172, cache_write_1h_tokens=1172, reasoning_tokens=80,
        models=["claude-haiku-5-5"], subscription=True, provider="claude_code",
        reported_cost_usd=pytest.approx(0.0003011))

    entry = json.loads(next((tmp_path / "replay").glob("*.json")).read_text())
    assert entry["usage"] == asdict(live.usage)  # the recorded usage stays in the cache entry

    async def never(*a, **kw):
        raise AssertionError("a replay hit must not spawn the CLI")

    monkeypatch.setattr(cp, "run_cli", never)
    hit = await run(claude)
    assert hit.data == live.data
    # zero live calls, tokens and cost; the original recording is kept only in recorded_* and never priced
    assert hit.usage == LlmUsage(replay=True, provider="replay", models=["claude-haiku-5-5"], recorded_input_tokens=2,
                                 recorded_output_tokens=133, recorded_cache_write_tokens=1172, recorded_cache_write_1h_tokens=1172,
                                 recorded_reasoning_tokens=80)


def test_claude_extra_internal_models_are_all_recorded_and_counted():
    """SYNTHETIC second model: the real Haiku recording used one."""
    result = json.loads((FIXTURES / "claude_code_haiku_result.json").read_text())
    result["modelUsage"]["claude-extra-model"] = {
        "inputTokens": 10, "outputTokens": 20, "cacheReadInputTokens": 30, "cacheCreationInputTokens": 40,
        "thinkingTokens": 5, "costUSD": 0.001}
    result["total_cost_usd"] += 0.001
    u = cp.claude_usage(result, "claude-haiku-5-5")
    assert u.models == ["claude-haiku-5-5", "claude-extra-model"]
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens, u.reasoning_tokens) == (
        12, 153, 30, 1212, 85)
    assert u.cache_write_1h_tokens == 1172
    assert u.reported_cost_usd == pytest.approx(0.0013011)
    # The requested model stays first even if the CLI lists it last; pricing uses the breakdown.
    result["modelUsage"] = dict(reversed(result["modelUsage"].items()))
    assert cp.claude_usage(result, "claude-haiku-5-5").models[0] == "claude-haiku-5-5"


def test_claude_without_cost_or_model_usage_reports_none_not_zero():
    u = cp.claude_usage({"usage": {"input_tokens": 7, "output_tokens": 3}}, "claude-haiku-5-5")
    assert u.reported_cost_usd is None and u.models == ["claude-haiku-5-5"] and u.reasoning_tokens == 0


# ----------------------------------------------------------------------------- codex_cli
@pytest.mark.anyio
async def test_codex_real_usage_limit_is_rate_limited_with_reset_time(monkeypatch, tmp_path):
    replay_stdout(monkeypatch, "codex_cli_usage_limit.jsonl", rc=1)
    with pytest.raises(LlmRateLimited) as ei:
        await run(llm("codex_cli", tmp_path, model="gpt-6.1-terra"))
    reset = ei.value.reset_at  # "try again at 4:17 PM": a local clock time, today or tomorrow
    assert reset is not None and reset.tzinfo is not None and (reset.hour, reset.minute) == (16, 17)
    assert not list((tmp_path / "replay").glob("*.json"))


@pytest.mark.anyio
async def test_codex_real_turn_tokens_and_reasoning_then_replay(monkeypatch, tmp_path):
    replay_stdout(monkeypatch, "codex_cli_terra_low.jsonl")
    codex = llm("codex_cli", tmp_path, model="gpt-6.1-terra", effort="low")
    live = await run(codex)
    assert live.data == {"answer": "363"}
    # the 14 reasoning tokens are read as a share of the 31 output tokens (see codex_usage); codex reports no cost
    assert live.usage == LlmUsage(calls=1, input_tokens=26137, output_tokens=31, reasoning_tokens=14,
                                  models=["gpt-6.1-terra"], subscription=True, provider="codex_cli")
    assert (await run(codex)).usage == LlmUsage(replay=True, provider="replay", models=["gpt-6.1-terra"],
                                                recorded_input_tokens=26137, recorded_output_tokens=31,
                                                recorded_reasoning_tokens=14)


def test_codex_cached_and_cache_write_are_split_out_of_input():
    """SYNTHETIC counts (the real recording had 0 of both). Cached-inside-input is codex's own accounting;
    cache-write-inside-input is inferred from codex's test data."""
    u = cp.codex_usage({"input_tokens": 100, "cached_input_tokens": 40, "cache_write_input_tokens": 25,
                        "output_tokens": 10, "reasoning_output_tokens": 5}, "gpt-6.1-terra")
    assert (u.input_tokens, u.cache_read_tokens, u.cache_write_tokens, u.output_tokens, u.reasoning_tokens) == (
        35, 40, 25, 10, 5)


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
@pytest.mark.parametrize("model", ["gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-sol"])
def test_codex_models_and_efforts_pass_through_unchanged(model, effort, monkeypatch):
    monkeypatch.setenv("AMBER_CODEX_MODEL", model)
    monkeypatch.setenv("AMBER_CODEX_EFFORT", effort)
    argv = cp.CodexCliStructuredLLM().build_argv("codex", schema_path="s.json")
    assert argv[argv.index("-m") + 1] == model
    assert f"model_reasoning_effort={effort}" in argv


def test_codex_unknown_effort_is_refused(monkeypatch):
    monkeypatch.setenv("AMBER_CODEX_EFFORT", "maximum")
    with pytest.raises(ValueError, match="AMBER_CODEX_EFFORT"):
        cp.CodexCliStructuredLLM()


# ----------------------------------------------------------------------------- LlmUsage.add
def total(*parts: LlmUsage) -> LlmUsage:
    acc = LlmUsage()
    for p in parts:
        acc.add(p)
    return acc


CLAUDE = LlmUsage(calls=1, input_tokens=2, output_tokens=133, cache_write_tokens=1172, cache_write_1h_tokens=1172, reasoning_tokens=80,
                  models=["claude-haiku-5-5"], subscription=True, provider="claude_code", reported_cost_usd=0.0003)
CODEX = LlmUsage(calls=1, input_tokens=600, output_tokens=30, cache_read_tokens=400, reasoning_tokens=5,
                 models=["gpt-6.1-terra"], subscription=True, provider="codex_cli")
HIT = LlmUsage(replay=True, provider="claude_code")


def test_add_sums_every_field():
    assert total(CLAUDE) == CLAUDE  # an untouched accumulator is neutral
    two = total(CLAUDE, CLAUDE)
    assert (two.calls, two.input_tokens, two.output_tokens, two.cache_write_tokens, two.reasoning_tokens) == (
        2, 4, 266, 2344, 160)
    assert two.cache_write_1h_tokens == 2344
    assert two.provider == "claude_code" and two.reported_cost_usd == pytest.approx(0.0006)
    assert two.models == ["claude-haiku-5-5"] and two.subscription and not two.replay


def test_add_reported_cost_is_none_only_if_all_parts_are_none():
    assert total(CODEX, CODEX).reported_cost_usd is None
    assert total(CODEX, CLAUDE).reported_cost_usd == total(CLAUDE, CODEX).reported_cost_usd == pytest.approx(0.0003)
    assert total(LlmUsage(calls=1, reported_cost_usd=0.0), CODEX).reported_cost_usd == 0.0


def test_add_provider_is_mixed_once_parts_differ_and_stays_mixed():
    assert total(CLAUDE, CODEX).provider == total(CLAUDE, CODEX, CLAUDE).provider == "mixed"
    unlabelled = LlmUsage(calls=1, input_tokens=5)  # e.g. the API clients, which set no provider
    assert total(unlabelled, CLAUDE).provider == total(CLAUDE, unlabelled).provider == "mixed"
    assert total(unlabelled, unlabelled).provider is None
    assert total(CLAUDE, LlmUsage()).provider == "claude_code"


def test_add_replay_only_while_nothing_live_is_in_the_sum():
    assert total(HIT).replay and total(HIT, HIT).replay and total(HIT, LlmUsage()).replay
    assert not total(HIT, CLAUDE).replay and not total(CLAUDE, HIT).replay
    assert not total().replay


@pytest.mark.anyio
async def test_claude_real_fixture_through_telemetry_and_usage_report(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta
    from amber_harness.engine import Engine
    from amber_harness.store import HarnessStore
    from amber_harness.telemetry import Pricing
    from amber_harness.usage_report import usage_report
    from amber_specialist_common.llm import Pricing as SpecialistPricing

    replay_stdout(monkeypatch, "claude_code_haiku_result.json")
    claude = llm("claude_code", tmp_path, model="claude-haiku-5-5")
    live = await run(claude)
    pricing = Pricing.load(FIXTURES.parents[1] / "config/pricing.yaml")
    engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers={}, pricing=pricing)
    try:
        job, _ = await engine.create_job(goal_text="Fixture cache cost", client_request_id="fixture-cache",
                                         goal_spec={"job_type": "generic", "objective": "Fixture cache cost"})
        await engine.spans.observe_llm(job, "planner.goal", live.usage, 10)
        replay = await run(claude)
        await engine.spans.observe_llm(job, "planner.goal", replay.usage, 1)
        now = datetime.now(UTC)
        report = await engine.store.read(lambda c: usage_report(
            c, base=pricing, tenant_id="default", start=now - timedelta(days=1), end=now + timedelta(days=1),
            bucket="day", projects={}, project=None, default_project="default", scoped=False))
        totals = report["totals"]
        assert totals["imputed_usd"] == pytest.approx(0.0003011, abs=1e-9)
        assert totals["imputed_usd"] == pytest.approx(live.usage.reported_cost_usd, abs=1e-9)
        assert totals["reported_usd"] == pytest.approx(live.usage.reported_cost_usd, abs=1e-9)
        assert totals["cache_write_1h_tokens"] == totals["cache_write_tokens"] == 1172
        assert totals["recorded_cache_write_1h_tokens"] == totals["recorded_cache_write_tokens"] == 1172
        assert totals["total_tokens"] == totals["recorded_total_tokens"] == 1307
        assert totals["cost_by_type"]["cache_write"] == 0
        assert totals["cost_by_type"]["cache_write_1h"] == pytest.approx(0.0002344, abs=1e-9)
        specialist = SpecialistPricing.default().telemetry(live.usage)
        assert specialist["cache_write_1h_tokens"] == 1172
        assert specialist["cost_usd"] == pytest.approx(totals["imputed_usd"], abs=1e-9)
        # Repricing the subset uses the persisted attributes and preserves all token totals.
        await engine.store.tx(lambda c: pricing.update(c, "default", "test", models={"claude-haiku-5-5": {
            "input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": 0.4}},
            mappings={}, reset=[]))
        changed = await engine.store.read(lambda c: usage_report(
            c, base=pricing, tenant_id="default", start=now - timedelta(days=1), end=now + timedelta(days=1),
            bucket="day", projects={}, project=None, default_project="default", scoped=False))
        assert changed["totals"]["imputed_usd"] == pytest.approx(0.0005355, abs=1e-9)
    finally:
        await engine.close()


def test_cache_write_mixed_lifetimes_and_fallback():
    from amber_harness.telemetry import Pricing
    from amber_specialist_common.llm import Pricing as SpecialistPricing

    rates = {"input": 2, "output": 10, "cache_read": 0.1, "cache_write": 2.5, "cache_write_1h": 4}
    usage = LlmUsage(models=["model"], cache_write_tokens=1000, cache_write_1h_tokens=400)
    for hour_rate in (4, None, 0):
        prices = rates | {"cache_write_1h": hour_rate}
        expected = (600 * 2.5 + 400 * (2.5 if hour_rate is None else hour_rate)) / 1e6
        assert Pricing("test", {"model": prices}).cost("model", input_tokens=0, output_tokens=0,
            cache_write_tokens=1000, cache_write_1h_tokens=400) == pytest.approx(expected)
        assert SpecialistPricing({"pricing_version": "test", "cache_write_multiplier": 1.25,
                                 "models": {"model": prices}}).cost_usd(usage) == pytest.approx(expected)


def test_claude_tokens_come_from_model_usage_which_covers_every_turn():
    """Numbers (no content) from a live `claude -p` Haiku call on 2026-12-08: the top-level usage block held only the
    last turn; modelUsage covered every turn and prices exactly to the CLI's own total_cost_usd at list price."""
    result = {"total_cost_usd": 0.00316103,
              "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3700, "cache_read_input_tokens": 0,
                        "output_tokens": 3925, "cache_creation": {"ephemeral_1h_input_tokens": 3700}},
              "modelUsage": {"claude-haiku-5-5": {
                  "inputTokens": 4218, "cacheReadInputTokens": 1973, "cacheCreationInputTokens": 3700,
                  "cacheCreationEphemeral1hInputTokens": 3700, "cacheCreationEphemeral5mInputTokens": 0,
                  "outputTokens": 3959, "thinkingTokens": 2000, "costUSD": 0.00316103}}}
    u = cp.claude_usage(result, "claude-haiku-5-5")
    assert (u.input_tokens, u.cache_read_tokens, u.cache_write_tokens, u.cache_write_1h_tokens, u.output_tokens,
            u.reasoning_tokens) == (4218, 1973, 3700, 3700, 3959, 2000)
    list_usd = (4218 * 0.10 + 1973 * 0.01 + 3700 * 0.20 + 3959 * 0.50) / 1e6  # haiku list, 1h cache write
    assert list_usd == pytest.approx(u.reported_cost_usd, abs=1e-9)


@pytest.mark.anyio
@pytest.mark.parametrize("span_kind", ["LLM", "MCP_CALL"])
@pytest.mark.parametrize("unknown_internal", [False, True])
async def test_claude_multi_model_real_numbers_through_telemetry_and_usage_report(
    monkeypatch, tmp_path, span_kind, unknown_internal,
):
    """Counters from the 2026-12-08 Sonnet call, including its internal Haiku work. No live CLI is spawned."""
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal
    from amber_harness.budget_guard import BudgetExceeded
    from amber_harness.engine import Engine
    from amber_harness.llm import RoutedStructuredLLM
    from amber_harness.outbound import specialist_usage
    from amber_harness.store import HarnessStore
    from amber_harness.telemetry import Pricing, cost_report, job_spend
    from amber_harness.usage_report import observed_usage_models, usage_report
    from amber_schemas.envelope import build_error_envelope
    from amber_specialist_common.llm import Pricing as SpecialistPricing, usage_warning

    internal = "unknown-internal" if unknown_internal else "claude-haiku-5-5"
    result = {"type": "result", "subtype": "success", "is_error": False,
              "structured_output": {"answer": "363"}, "total_cost_usd": 0.0419488,
              "modelUsage": {
                  "sonnet-alias": {"canonicalModel": "claude-sonnet-5-5", "inputTokens": 2,
                      "cacheCreationInputTokens": 3739, "cacheCreationEphemeral1hInputTokens": 3739,
                      "outputTokens": 2673, "thinkingTokens": 1006, "costUSD": 0.04169},
                  internal: {"inputTokens": 1283, "outputTokens": 261, "thinkingTokens": 239, "costUSD": 0.0002588}}}

    async def fake_run(argv, **kw):
        return 0, json.dumps(result), ""

    monkeypatch.setattr(cp, "run_cli", fake_run)
    monkeypatch.setattr(cp, "resolve_binary", lambda binary: binary)
    usage_log = tmp_path / "cli_usage.jsonl"
    monkeypatch.setenv(cp.USAGE_LOG_ENV, str(usage_log))
    claude = llm("claude_code", tmp_path, model="claude-sonnet-5-5")
    live = await run(RoutedStructuredLLM([claude]))
    assert LlmUsage(**asdict(live.usage)) == live.usage
    assert set(live.usage.by_model) == {"claude-sonnet-5-5", internal}
    assert live.usage.by_model[internal]["input_tokens"] == 1283
    from scripts.live_model_runs import stdout_by_model
    logged = next(json.loads(line) for line in usage_log.read_text().splitlines() if json.loads(line)["event"] == "call")
    assert stdout_by_model(logged) == live.usage.by_model
    replay = await run(claude)
    assert replay.usage.by_model == {} and replay.usage.recorded_by_model == live.usage.by_model
    combined = total(live.usage, live.usage)
    assert combined.by_model[internal]["input_tokens"] == 2566
    assert combined.recorded_by_model == {}

    pricing = Pricing.load(FIXTURES.parents[1] / "config/pricing.yaml")
    engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers={}, pricing=pricing)
    try:
        job, _ = await engine.create_job(goal_text="Multi-model cost", client_request_id="multi-model",
                                        goal_spec={"job_type": "generic", "objective": "Multi-model cost"})
        budget = engine.budget_guard.for_job(job)
        await budget.after(live.usage)
        if unknown_internal:
            assert budget.unpriced and budget.pending_usd == 0
            with pytest.raises(BudgetExceeded, match="PRICE_UNKNOWN"):
                await budget.before([])
        else:
            assert budget.pending_usd == Decimal("0.0419488")
        specialist = SpecialistPricing.default().telemetry(live.usage)
        assert specialist["by_model"] == live.usage.by_model
        if unknown_internal:
            assert specialist["cost_unavailable"] and specialist["basis"] == "unpriced"
            assert "cost_usd" not in specialist
        else:
            assert specialist["cost_usd"] == pytest.approx(0.0419488, abs=1e-9)

        for response in (live, replay):
            if span_kind == "LLM":
                await engine.spans.observe_llm(job, "planner.goal", response.usage, 10)
            else:
                env = build_error_envelope(server="mcp-bid-leveler", tool="diff_revisions", tool_version="test",
                    input_obj={}, code="INTERNAL", message="fixture failure after model completion", retryable=False,
                    warnings=usage_warning(response.usage))
                usage = specialist_usage(env)
                attr = "recorded_by_model" if response.usage.replay else "by_model"
                assert usage[attr] == live.usage.by_model
                async with engine.spans.span(job, "MCP_CALL", "mcp-bid-leveler.diff_revisions") as span:
                    span.attrs["specialist_usage"] = usage
            if response is live:
                costs = await engine.store.read(lambda c: cost_report(c, job))
                assert costs["total"]["runs"] == 1
                assert {m["model"] for m in costs["models"]} == {"claude-sonnet-5-5", internal}
                if unknown_internal:
                    assert costs["total"]["cost_usd"] is None and costs["total"]["status"] == "UNAVAILABLE"
                else:
                    assert costs["total"]["cost_usd"] == pytest.approx(0.0419488, abs=1e-9)
        observed = await engine.store.read(observed_usage_models)
        assert {"claude-sonnet-5-5", internal} <= observed.keys()
        spend = await engine.store.read(lambda c: job_spend(c, job))
        assert bool(spend["unpriced"]) == unknown_internal
        if not unknown_internal:
            assert spend["spent_usd"] == pytest.approx(0.0419488, abs=1e-9)
        now = datetime.now(UTC)

        async def report(model=None):
            return await engine.store.read(lambda c: usage_report(
                c, base=pricing, tenant_id="default", start=now - timedelta(days=1), end=now + timedelta(days=1),
                bucket="day", projects={}, project=None, default_project="default", scoped=False, model=model))

        usage = await report()
        totals = usage["totals"]
        assert totals["calls"] == 2 and totals["replay_calls"] == 1
        assert totals["total_tokens"] == totals["recorded_total_tokens"] == 7958
        assert totals["reported_usd"] == pytest.approx(0.0419488, abs=1e-9)
        models = {r["model"]: r for r in usage["by_model"] if r["basis"] != "replay"}
        assert set(models) == {"claude-sonnet-5-5", internal}
        assert models[internal]["input_tokens"] == 1283
        assert models[internal]["output_tokens"] == 261
        if unknown_internal:
            assert totals["unpriced_calls"] == 1 and totals["cost_usd"] is None
            assert models[internal]["cost_usd"] is None and not models[internal]["priced"]
        else:
            assert totals["imputed_usd"] == pytest.approx(0.0419488, abs=1e-9)
            assert totals["imputed_usd"] == pytest.approx(live.usage.reported_cost_usd, abs=1e-9)
            assert models[internal]["imputed_usd"] == pytest.approx(0.0002588, abs=1e-9)
            filtered = (await report(internal))["totals"]
            assert filtered["total_tokens"] == 1544 and filtered["calls"] == 2
            assert filtered["imputed_usd"] == pytest.approx(0.0002588, abs=1e-9)
            await engine.store.tx(lambda c: pricing.update(c, "default", "test", models={internal: {
                "input": 0.1, "output": 1, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": 0.2}},
                mappings={}, reset=[]))
            assert (await report())["totals"]["imputed_usd"] == pytest.approx(0.0420793, abs=1e-9)
    finally:
        await engine.close()


def test_add_attributes_legacy_totals_before_merging_breakdowns():
    legacy = LlmUsage(calls=1, models=["claude-sonnet-5-5"], input_tokens=2)
    multi = cp.claude_usage({"modelUsage": {
        "claude-sonnet-5-5": {"inputTokens": 3}, "claude-haiku-5-5": {"inputTokens": 5}}}, "claude-sonnet-5-5")
    for parts in ((legacy, multi), (multi, legacy)):
        combined = total(*parts)
        assert combined.input_tokens == 10
        assert {m: t["input_tokens"] for m, t in combined.by_model.items()} == {
            "claude-sonnet-5-5": 5, "claude-haiku-5-5": 5}
        assert combined.recorded_by_model == {}
    from amber_specialist_common.llm import replay_usage
    replay = replay_usage({"model": "unknown-replay-model", "usage": asdict(multi)}, model="fallback")
    combined = total(legacy, replay)
    assert set(combined.by_model) == {"claude-sonnet-5-5"}
    assert combined.recorded_by_model == multi.by_model
