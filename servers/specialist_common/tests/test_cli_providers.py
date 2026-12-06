"""Subscription CLI providers (issue #29) against a FAKE `claude` / `codex` placed first on PATH.

The real binaries are never invoked and nothing here touches a login, auth.json or the network.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from amber_specialist_common import cli_providers as cp
from amber_specialist_common.cli_providers import ClaudeCodeStructuredLLM, CodexCliStructuredLLM
from amber_specialist_common.llm import (
    SUBSCRIPTION_COST_LABEL, LlmRateLimited, LlmUnavailable, LlmUsage, Pricing, ReplayCache, parse_reset_at_from_message,
)

FAKE = Path(__file__).with_name("fake_cli.py")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["vendor", "total_usd"],
          "properties": {"vendor": {"type": "string"}, "total_usd": {"type": "integer"}}}
MSGS = [{"role": "user", "content": "Extract the quote from block b1"}]
SYSTEM = "You are the Amber quote extractor."
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Put fake `claude` and `codex` first on PATH; return the dir where the fake records its calls."""
    bindir, rec = tmp_path / "bin", tmp_path / "rec"
    bindir.mkdir()
    rec.mkdir()
    for name in ("claude", "codex"):
        if sys.platform == "win32":
            (bindir / f"{name}.cmd").write_text(f'@"{sys.executable}" "{FAKE}" {name} %*\r\n')
        else:
            f = bindir / name
            f.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" {name} "$@"\n')
            f.chmod(f.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLI_DIR", str(rec))
    monkeypatch.setenv("AMBER_CODEX_HOME", str(tmp_path / "codex_home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-must-not-reach-child")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-must-not-reach-child")
    for k in ("ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(k, "must-not-reach-child")
    for k in ("AMBER_LLM_RECORD", "AMBER_CLI_LLM_CONCURRENCY", "AMBER_CLI_LLM_TIMEOUT_S", "FAKE_CLI_MODE", "FAKE_CLI_SLEEP"):
        monkeypatch.delenv(k, raising=False)
    return rec


def calls(rec: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(rec.glob("call-*.json"))]


def make(provider: str, tmp_path: Path, **kw):
    cls = {"claude_code": ClaudeCodeStructuredLLM, "codex_cli": CodexCliStructuredLLM}[provider]
    return cls(cache=ReplayCache(tmp_path / "replay"), record=kw.pop("record", False), **kw)


async def run(llm):
    return await llm.complete(system=SYSTEM, messages=MSGS, schema=SCHEMA)


# ----------------------------------------------------------------------------- claude_code
async def test_claude_arguments_isolation_and_no_bare(fake, tmp_path):
    res = await run(make("claude_code", tmp_path, model="claude-haiku-5-5"))
    (call,) = calls(fake)
    a = call["args"]
    assert a[0] == "-p" and a[1] == "--model"  # no prompt argument: claude -p reads the prompt from stdin
    assert "Extract the quote from block b1" not in " ".join(a) and call["stdin"] == "Extract the quote from block b1"
    for flag, value in [("--model", "claude-haiku-5-5"), ("--output-format", "json"), ("--tools", ""),
                        ("--system-prompt", SYSTEM), ("--mcp-config", '{"mcpServers":{}}'), ("--setting-sources", ""),
                        ("--json-schema", json.dumps(SCHEMA, separators=(",", ":")))]:
        assert a[a.index(flag) + 1] == value, flag
    for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
                 "--exclude-dynamic-system-prompt-sections"):
        assert flag in a
    assert "--bare" not in a
    # schema output parsing (structured_output) and usage capture (input, cache_creation, cache_read, output)
    assert res.data == {"vendor": "ACME", "total_usd": 1234}
    u = res.usage
    assert (u.calls, u.input_tokens, u.cache_write_tokens, u.cache_read_tokens, u.output_tokens) == (1, 1500, 100, 50, 40)
    assert u.models == ["claude-haiku-5-5"] and u.subscription is True


async def test_stdin_closed_cwd_empty_temp_and_api_keys_stripped(fake, tmp_path):
    for provider in ("claude_code", "codex_cli"):
        await run(make(provider, tmp_path))
    for call in calls(fake):
        assert "Extract the quote from block b1" in call["stdin"]  # prompt delivered on stdin, then EOF (read() returned)
        cwd = Path(call["cwd"])
        assert not cwd.exists()  # the temp dir is removed afterwards ...
        assert tmp_path not in cwd.parents and Path.cwd() != cwd and "amber-" in cwd.name  # ... and was not the project dir
        assert call["cwd_listing"] in ([], ["schema.json"])  # empty (codex gets only its schema file)
        # a stray API key / Claude Code marker must not turn a subscription run into a metered API run
        assert call["scrubbed_vars_present"] == [] and call["path_kept"]


async def test_claude_usage_limit_maps_to_rate_limited_with_reset_at(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_MODE", "limit")
    monkeypatch.setenv("FAKE_CLI_LIMIT_MSG", "Claude AI usage limit reached|1796000000")
    with pytest.raises(LlmRateLimited) as ei:
        await run(make("claude_code", tmp_path))
    assert ei.value.retryable is True and ei.value.code == "UPSTREAM_ERROR"
    assert ei.value.reset_at == datetime.fromtimestamp(1796000000, UTC)
    assert parse_reset_at_from_message(ei.value.message) == ei.value.reset_at  # survives the MCP envelope


async def test_claude_non_json_is_a_plain_unavailable_not_rate_limited(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_MODE", "badjson")
    with pytest.raises(LlmUnavailable) as ei:
        await run(make("claude_code", tmp_path))
    assert not isinstance(ei.value, LlmRateLimited)


# ----------------------------------------------------------------------------- codex_cli
async def test_codex_arguments_isolation_parse_and_usage(fake, tmp_path):
    res = await run(make("codex_cli", tmp_path, model="gpt-5.4-mini", effort="medium"))
    (call,) = calls(fake)
    a = call["args"]
    assert a[:3] == ["exec", "--json", "--ephemeral"] and "--skip-git-repo-check" in a
    assert a[a.index("-s") + 1] == "read-only"
    cfgs = [a[i + 1] for i, x in enumerate(a) if x == "-c"]
    assert cfgs == ["model_provider=openai", "mcp_servers={}", "model_reasoning_effort=medium"]
    assert a[a.index("-m") + 1] == "gpt-5.4-mini" and "--bare" not in a
    assert json.loads(call["schema_file"]) == SCHEMA and a[-1] == "-"  # "-" = read the prompt from stdin
    assert "Extract the quote from block b1" not in " ".join(a)
    assert call["stdin"].startswith("# System instructions\n" + SYSTEM) and "# Conversation\n[user]\nExtract the quote" in call["stdin"]
    assert call["codex_home"] == os.environ["AMBER_CODEX_HOME"]  # the isolated home, set explicitly
    # final message from item.completed (the agent_message, not the reasoning item); usage from turn.completed
    assert res.data == {"vendor": "ACME", "total_usd": 1234}
    u = res.usage
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens, u.calls) == (600, 400, 30, 1)  # cached split out of input
    assert u.models == ["gpt-5.4-mini"] and u.subscription is True


async def test_codex_requires_isolated_home(fake, tmp_path, monkeypatch):
    monkeypatch.delenv("AMBER_CODEX_HOME")
    with pytest.raises(LlmUnavailable, match="AMBER_CODEX_HOME"):
        await run(make("codex_cli", tmp_path))
    assert calls(fake) == []  # refused before spawning anything


async def test_codex_usage_limit_event_maps_to_rate_limited(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_MODE", "limit")
    with pytest.raises(LlmRateLimited) as ei:
        await run(make("codex_cli", tmp_path))
    r = ei.value.reset_at
    assert r is not None and r.tzinfo is not None and (r.hour, r.minute) == (15, 24)  # "try again at 3:24 PM" (local)
    assert r > datetime.now(UTC)  # always in the future: a time already passed today means tomorrow
    assert ei.value.retryable is True


async def test_codex_other_failure_is_not_rate_limited(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_MODE", "error")
    with pytest.raises(LlmUnavailable, match="model exploded") as ei:
        await run(make("codex_cli", tmp_path))
    assert not isinstance(ei.value, LlmRateLimited)


def test_parse_reset_at_forms():
    now = datetime(2026, 12, 2, 10, 0).astimezone()
    d = cp.parse_reset_at("try again at Dec 3rd, 2026 3:24 PM", now)
    assert (d.year, d.month, d.day, d.hour, d.minute) == (2026, 12, 3, 15, 24)
    assert cp.parse_reset_at("limit reached|1796000000", now) == datetime.fromtimestamp(1796000000, UTC)
    assert cp.parse_reset_at("resets at 2026-12-03T08:00:00Z", now) == datetime(2026, 12, 3, 8, tzinfo=UTC)
    assert cp.parse_reset_at("Your limit resets 9am", now).hour == 9
    assert cp.parse_reset_at("no time here", now) is None
    assert cp.is_usage_limit("You've hit your usage limit") and not cp.is_usage_limit("model exploded")


# ----------------------------------------------------------------------------- timeout, concurrency, replay
@pytest.mark.parametrize("provider", ["claude_code", "codex_cli"])
async def test_timeout_raises_and_kills_the_process(fake, tmp_path, monkeypatch, provider):
    monkeypatch.setenv("FAKE_CLI_MODE", "sleep")
    started = time.monotonic()
    with pytest.raises(LlmUnavailable, match="timed out") as ei:
        await run(make(provider, tmp_path, timeout_s=1.5))
    assert ei.value.retryable is True and not isinstance(ei.value, LlmRateLimited)
    assert time.monotonic() - started < 15
    beat = fake / "heartbeat"
    assert beat.exists(), "fake CLI never started"
    await asyncio.sleep(0.5)
    last = beat.read_text()
    await asyncio.sleep(0.8)
    assert beat.read_text() == last, "fake CLI process kept running after the timeout"


@pytest.mark.parametrize("cap", [1, 2])
async def test_concurrency_cap_is_never_exceeded(fake, tmp_path, monkeypatch, cap):
    monkeypatch.setenv("AMBER_CLI_LLM_CONCURRENCY", str(cap))
    monkeypatch.setenv("FAKE_CLI_SLEEP", "1.5")
    n = 5
    llms = [make("claude_code" if i % 2 else "codex_cli", tmp_path) for i in range(n)]  # the cap is shared by both providers
    results = await asyncio.gather(*(llm.complete(system=SYSTEM, messages=[{"role": "user", "content": f"q{i}"}], schema=SCHEMA)
                                     for i, llm in enumerate(llms)))
    assert len(results) == n
    events = sorted((float(line.split()[2]), line[0]) for line in (fake / "events.log").read_text().splitlines())
    live = peak = 0
    for _, kind in events:
        live += 1 if kind == "S" else -1
        peak = max(peak, live)
    assert peak == cap, f"peak concurrency {peak} != cap {cap}"
    assert cp.concurrency_cap() == cap


def test_concurrency_default_is_two(monkeypatch):
    monkeypatch.delenv("AMBER_CLI_LLM_CONCURRENCY", raising=False)
    assert cp.concurrency_cap() == 2


async def test_replay_cache_is_keyed_by_provider_and_model_and_hits_skip_the_cli(fake, tmp_path):
    claude_h = make("claude_code", tmp_path, model="claude-haiku-5-5", record=True)
    claude_s = make("claude_code", tmp_path, model="claude-sonnet-5-5", record=True)
    codex = make("codex_cli", tmp_path, record=True)
    keys = {x.cache_key(SYSTEM, MSGS, SCHEMA) for x in (claude_h, claude_s, codex)}
    assert len(keys) == 3  # provider+model are part of the key
    from amber_specialist_common.llm import AnthropicStructuredLLM, request_key
    assert request_key("claude-haiku-5-5", SYSTEM, MSGS, SCHEMA) not in keys  # never collides with an API recording
    assert AnthropicStructuredLLM(model="claude-haiku-5-5").model == "claude-haiku-5-5"

    first = await run(claude_h)
    assert first.usage.calls == 1 and len(calls(fake)) == 1
    again = await run(claude_h)  # replayed: no CLI spawn, zero usage
    assert again.data == first.data and again.usage.calls == 0 and len(calls(fake)) == 1
    other = await run(claude_s)  # same prompt, other model: a miss, so the CLI runs
    assert other.usage.calls == 1 and len(calls(fake)) == 2
    rec = json.loads(next(iter((tmp_path / "replay").glob(f"{claude_h.cache_key(SYSTEM, MSGS, SCHEMA)}.json"))).read_text())
    assert rec["provider"] == "claude_code" and rec["model"] == "claude-haiku-5-5"


async def test_missing_binary_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(LlmUnavailable, match="not found on PATH"):
        await run(make("claude_code", tmp_path))


# ----------------------------------------------------------------------------- pricing / R-57
def test_defaults_are_priced_and_unpriced_is_cost_unavailable_not_keyerror():
    p = Pricing.default()
    for model in (cp.CLAUDE_DEFAULT_MODEL, cp.CODEX_DEFAULT_MODEL, "claude-haiku-5-5"):
        assert model in p.models, model
    u = LlmUsage(calls=1, input_tokens=1000, output_tokens=100, models=[cp.CODEX_DEFAULT_MODEL], subscription=True)
    t = p.telemetry(u)
    assert t["cost_usd"] > 0 and t["cost_basis"] == SUBSCRIPTION_COST_LABEL == "SUBSCRIPTION (imputed at list API price)"
    bad = p.telemetry(LlmUsage(calls=1, input_tokens=5, models=["some-unpriced-model"], subscription=True))
    assert bad["cost_unavailable"] is True and "cost_usd" not in bad and bad["cost_basis"] == SUBSCRIPTION_COST_LABEL


def test_rate_limited_is_retryable_unavailable_with_reset_in_message():
    e = LlmRateLimited("slow down", datetime(2026, 12, 3, 8, tzinfo=UTC))
    assert isinstance(e, LlmUnavailable) and e.retryable and "reset_at=2026-12-03T08:00:00+00:00" in e.message
    assert parse_reset_at_from_message(e.message) == datetime(2026, 12, 3, 8, tzinfo=UTC)
    assert LlmRateLimited("x").reset_at is None and parse_reset_at_from_message("plain") is None


def test_selection_wires_the_providers(monkeypatch):
    from mcp_bid_leveler.server import select_extractor
    from mcp_spec_compliance.server import select_requirements_extractor
    for name, cls in (("claude_code", ClaudeCodeStructuredLLM), ("codex_cli", CodexCliStructuredLLM)):
        assert isinstance(select_extractor(name).llm, cls)
        ex = select_requirements_extractor(name)
        assert isinstance(ex.llm, cls) and ex.cache_id.startswith(f"{name}:")


def test_rate_limit_reaches_the_envelope_as_a_retryable_upstream_error_carrying_reset_at():
    from amber_connectors_sdk.tools import _error_code
    reset = datetime(2026, 12, 3, 8, tzinfo=UTC)
    code, msg, retryable = _error_code(LlmRateLimited("hit your usage limit", reset))
    assert (code, retryable) == ("UPSTREAM_ERROR", True)  # harness: error.retryable -> ConnectorUnavailable + breaker failure
    assert parse_reset_at_from_message(msg) == reset  # harness can park the node until this instant


async def test_large_prompt_goes_over_stdin_not_argv(fake, tmp_path):
    big = "BODY-" + "x" * 300_000
    for provider in ("claude_code", "codex_cli"):
        await make(provider, tmp_path).complete(system=SYSTEM, messages=[{"role": "user", "content": big}], schema=SCHEMA)
    for call in calls(fake):
        assert big not in " ".join(call["args"]) and big in call["stdin"]


async def test_claude_five_hour_limit_with_time_maps_to_rate_limited(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_MODE", "limit")
    monkeypatch.setenv("FAKE_CLI_LIMIT_MSG", "You've hit your 5-hour limit \u00b7 resets 3pm (America/New_York)")
    with pytest.raises(LlmRateLimited) as ei:
        await run(make("claude_code", tmp_path))
    r = ei.value.reset_at
    assert r is not None and r.hour == 15 and r > datetime.now(UTC) and ei.value.retryable


async def test_claude_limit_without_a_time_has_reset_at_none(fake, tmp_path, monkeypatch):
    # documented fallback: no parseable time -> reset_at None; the harness then uses its own default backoff
    monkeypatch.setenv("FAKE_CLI_MODE", "limit")
    monkeypatch.setenv("FAKE_CLI_LIMIT_MSG", "You've hit your weekly limit")
    with pytest.raises(LlmRateLimited) as ei:
        await run(make("claude_code", tmp_path))
    assert ei.value.reset_at is None and ei.value.retryable


@pytest.mark.parametrize("provider", ["claude_code", "codex_cli"])
async def test_output_is_revalidated_against_the_schema(fake, tmp_path, monkeypatch, provider):
    if provider == "claude_code":
        monkeypatch.setenv("FAKE_CLI_MODE", "badschema")
        with pytest.raises(LlmUnavailable, match="failed schema validation"):
            await run(make(provider, tmp_path))
    else:  # the fake codex payload is valid for SCHEMA but not for this stricter one
        strict = {**SCHEMA, "properties": {**SCHEMA["properties"], "total_usd": {"type": "string"}}}
        with pytest.raises(LlmUnavailable, match="failed schema validation"):
            await make(provider, tmp_path).complete(system=SYSTEM, messages=MSGS, schema=strict)
    assert not list((tmp_path / "replay").glob("*.json"))  # an invalid output is never recorded
