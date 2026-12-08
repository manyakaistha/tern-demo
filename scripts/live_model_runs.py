#!/usr/bin/env python
"""Run Amber on real models through the logged-in subscription CLIs and report exactly what each run cost in tokens.

    uv run --all-packages python scripts/live_model_runs.py --matrix config/live_model_matrix.yaml \\
        --scenarios heldout --heldout a_unfamiliar_job_waits_and_loop --repeats 1 --out var/live_runs/<new dir> \\
        --max-usd-imputed 2.00

Every run gets a fresh, empty replay dir with ``AMBER_LLM_RECORD=1``, so every model call is a real call. The run then
counts the same tokens from three places and reports all three with their basis (docs/production/USAGE_SOURCES.md):

* spans:       Amber's ``telemetry_spans`` rows for the run (what the usage dashboard reads). LLM spans carry
                uncached input, cache read, cache write and output; specialist MCP spans carry only input and output.
* cli_stdout:  the CLI's own usage on stdout for each call, logged by the provider through ``AMBER_CLI_USAGE_LOG``
               (numbers and ids only), including Claude's ``total_cost_usd`` and the 1-hour cache-write share.
* transcript:  the CLI's transcript files for each call's own temp cwd (``amber_harness.usage_transcripts``),
               an independent second count.

Imputed $ = cli_stdout tokens priced at the LiteLLM list snapshot in USAGE_SOURCES.md (or ``--prices``). It is a list-
price figure for a subscription run, never a bill. CLI-reported $ is Claude's own ``total_cost_usd``, kept beside it.

The ONE metered run (docs/production/LIVE_RUNS.md, "The one billed run"): ``--billed-key-file PATH`` allows matrix rows
``{provider: anthropic, model: claude-sonnet-5-5}`` (Amber's metered Anthropic provider) and refuses every CLI row in the
same invocation. The key is read from the file in this process only, handed to the children of that run through their
environment, redacted from everything the runner writes, and checked for in every output file. ``--max-usd-billed``
(default 2.00) stops new runs once exceeded; ``--repeats`` > 1 is refused. The result gets a "Billed run" section:
tokens from the API ``usage`` as recorded in spans with ``basis=billed``, ``billed_usd`` at this file's price table, the
span totals and the difference.

Scenarios:
  heldout  the 8 frozen unfamiliar-goal goals of evals/test_e7_adaptive_planning.py, planned by the live model through
           the real adaptive pipeline (plan_adaptive -> create_job -> submit_plan), checked with the e7 assertions, then
           driven offline (fixture reads, sandbox mail, scripted approvals of approval tickets, simulated days).
  demo     the connected reliability demo (scripts/reliability_demo.py) with model-backed specialists: the quote
           extractor (mcp-bid-leveler, AMBER_QUOTE_EXTRACTOR), the spec requirements extractor and the parameter mapper
           (mcp-spec-compliance, AMBER_SPEC_EXTRACTOR / AMBER_PARAM_MAPPER), enabled for the specialist subprocesses by
           AMBER_E2E_LIVE=1. Its planning is NOT model-backed: the demo submits goal_overrides with job_type
           procure_package, so parse_goal skips the router and the procure_package template compiles the plan
           deterministically. AMBER_LLM_PROVIDERS is still set for amberd, so any daemon-side model call is counted.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ("claude_code", "codex_cli")
CODEX_EFFORTS = ("low", "medium")  # what CodexCliStructuredLLM accepts
API_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GROQ_API_KEY")  # metered: refuse to start
# Not a metered key of ours, but could redirect a CLI child off its subscription login (a host's session token, or
# running inside Claude Code): removed from this process so no specialist or daemon child inherits them either. The
# CLI provider strips them from every CLI call anyway (cli_providers._STRIPPED_ENV).
DROPPED_VARS = ("ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
# A billed run: the key goes only to the Anthropic API. An inherited ANTHROPIC_BASE_URL (a proxy, a pool) would receive it,
# so it is removed; the only way to set a base URL is --billed-base-url, and that must be a loopback address (the test stub).
BILLED_PROVIDER = "anthropic"
BILLED_MODEL = "claude-sonnet-5-5"
DEFAULT_MAX_USD_BILLED = 2.00
KEY_ENV = "ANTHROPIC_API_KEY"
BASE_URL_ENV = "ANTHROPIC_BASE_URL"
MIN_KEY_LEN = 8  # redaction replaces every occurrence of the key: a very short value would mangle unrelated text
REDACTED = "[REDACTED-API-KEY]"
SCENARIOS = ("demo", "heldout")
PORT_RANGE = range(20000, 20100)
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}

# USD per 1M tokens: LiteLLM model_prices_and_context_window.json snapshot fetched 2026-12-08, as tabled in
# docs/production/USAGE_SOURCES.md. cache_write = 5-minute write; cache_write_1h only where the list has one.
PRICE_SOURCE = "LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md)"
LITELLM_PRICES: dict[str, dict[str, float | None]] = {
    "gpt-6.2-sol": {"input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "cache_write_1h": None, "output": 10.00},
    "gpt-6.1-sol": {"input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "cache_write_1h": None, "output": 10.00},
    "gpt-6.1-terra": {"input": 1.00, "cache_read": 0.05, "cache_write": 1.25, "cache_write_1h": None, "output": 5.00},
    "gpt-6.2-astra": {"input": 8.00, "cache_read": 0.40, "cache_write": 10.00, "cache_write_1h": None, "output": 40.00},
    "gpt-6-astra": {"input": 10.00, "cache_read": 1.00, "cache_write": 12.50, "cache_write_1h": None, "output": 50.00},
    "gpt-6-luna": {"input": 0.10, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": None, "output": 0.50},
    "gpt-5.4-mini": {"input": 0.75, "cache_read": 0.075, "cache_write": None, "cache_write_1h": None, "output": 4.50},
    "claude-opus-5-5": {"input": 4.00, "cache_read": 0.20, "cache_write": 5.00, "cache_write_1h": 8.00, "output": 20.00},
    "claude-sonnet-5-5": {"input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "cache_write_1h": 4.00, "output": 10.00},
    "claude-haiku-5-5": {"input": 0.10, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": 0.20, "output": 0.50},
    "claude-fable-5-2": {"input": 8.00, "cache_read": 0.20, "cache_write": 10.00, "cache_write_1h": 16.00, "output": 40.00},
}
TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens",
              "reasoning_tokens", "total_tokens")


# ============================================================================================================ matrix
@dataclass(frozen=True)
class MatrixRow:
    provider: str
    model: str
    effort: str | None = None

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}" + (f"@{self.effort}" if self.effort else "")

    @property
    def billed(self) -> bool:
        return self.provider == BILLED_PROVIDER


class MatrixError(ValueError):
    pass


def parse_matrix(text: str, prices: dict[str, dict[str, float | None]], *, billed: bool = False) -> list[MatrixRow]:
    """``runs:`` (or a bare list) of {provider, model, effort?}. Refuses unknown providers, a codex row without a valid
    effort, effort on a claude row, duplicates, and any model with no price (an unpriced run would report $0).
    ``billed=True`` (``--billed-key-file``) is the metered mode: only ``{anthropic, claude-sonnet-5-5}`` rows, no CLI rows.
    Without it an ``anthropic`` row is refused (the subscription-only rule stays)."""
    data = yaml.safe_load(text)
    items = data.get("runs") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        raise MatrixError("matrix must be a non-empty list, or a mapping with a non-empty 'runs' list")
    rows: list[MatrixRow] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise MatrixError(f"row {i}: expected a mapping, got {type(it).__name__}")
        unknown = set(it) - {"provider", "model", "effort"}
        if unknown:
            raise MatrixError(f"row {i}: unknown keys {sorted(unknown)}")
        provider, model, effort = it.get("provider"), it.get("model"), it.get("effort")
        if billed:
            if provider != BILLED_PROVIDER:
                raise MatrixError(f"row {i}: with --billed-key-file only provider {BILLED_PROVIDER!r} rows run, so the paid "
                                  f"run is isolated; CLI row {provider!r} is refused (run it in a separate invocation)")
            if model != BILLED_MODEL:
                raise MatrixError(f"row {i}: a billed row must be model {BILLED_MODEL!r}, got {model!r}")
            if effort is not None:
                raise MatrixError(f"row {i}: effort does not apply to a billed {BILLED_PROVIDER} row")
        elif provider not in PROVIDERS:
            hint = f" ({BILLED_PROVIDER!r} rows need --billed-key-file)" if provider == BILLED_PROVIDER else ""
            raise MatrixError(f"row {i}: provider must be one of {PROVIDERS}, got {provider!r}{hint}")
        if not isinstance(model, str) or not model.strip():
            raise MatrixError(f"row {i}: model is required")
        if provider == "codex_cli":
            effort = effort or "low"
            if effort not in CODEX_EFFORTS:
                raise MatrixError(f"row {i}: codex effort must be one of {CODEX_EFFORTS} (what codex_cli accepts), got {effort!r}")
        elif effort is not None:
            raise MatrixError(f"row {i}: effort applies to codex_cli only")
        if model not in prices:
            raise MatrixError(f"row {i}: no price for model {model!r}; add it with --prices (never reported as $0)")
        row = MatrixRow(provider, model.strip(), effort)
        if row in rows:
            raise MatrixError(f"row {i}: duplicate {row.label}")
        rows.append(row)
    return rows


def load_prices(path: str | None) -> tuple[dict[str, dict[str, float | None]], str]:
    """The LiteLLM snapshot, with per-model overrides from ``--prices`` (same keys, USD per 1M tokens)."""
    prices = {k: dict(v) for k, v in LITELLM_PRICES.items()}
    if not path:
        return prices, PRICE_SOURCE
    over = yaml.safe_load(Path(path).read_text()) or {}
    for model, p in (over.get("models") or over).items():
        if any(isinstance(v, (int, float)) and v < 0 for v in p.values()):
            raise MatrixError(f"negative price for {model}")
        prices[model] = {**prices.get(model, {}), **p}
    return prices, f"{PRICE_SOURCE} + overrides from {path}"


def impute_usd(tokens: dict[str, int], price: dict[str, float | None]) -> float:
    """List-price $ for one model's tokens. The 1-hour cache-write share is priced at its own rate when the list has one;
    a cache write with no listed write price is priced at input (and that is visible from the price table)."""
    cw_1h = tokens.get("cache_write_1h_tokens", 0)
    cw_5m = tokens.get("cache_write_tokens", 0) - cw_1h
    cw_price = price.get("cache_write") if price.get("cache_write") is not None else price["input"]
    cw_1h_price = price.get("cache_write_1h") if price.get("cache_write_1h") is not None else cw_price
    usd = (tokens.get("input_tokens", 0) * price["input"] + tokens.get("cache_read_tokens", 0) * price["cache_read"]
           + cw_5m * cw_price + cw_1h * cw_1h_price + tokens.get("output_tokens", 0) * price["output"]) / 1e6
    return round(usd, 8)


# ============================================================================================ the provider's usage log
def stdout_usage(call: dict[str, Any]) -> dict[str, int]:
    """Tokens of one logged CLI call, in Amber's convention (uncached input; reasoning inside output)."""
    u = call.get("usage") or {}
    if call.get("provider") == "claude_code" and call.get("model_usage"):
        # every turn of the call (the top-level usage block is only the last turn); see cli_providers.claude_usage
        per = call["model_usage"].values()
        tot = {k: sum(int(m.get(src) or 0) for m in per) for k, src in (
            ("input_tokens", "inputTokens"), ("cache_read_tokens", "cacheReadInputTokens"),
            ("cache_write_tokens", "cacheCreationInputTokens"),
            ("cache_write_1h_tokens", "cacheCreationEphemeral1hInputTokens"), ("output_tokens", "outputTokens"),
            ("reasoning_tokens", "thinkingTokens"))}
        return tot
    if call.get("provider") == "claude_code":
        cc = u.get("cache_creation") or {}
        return {"input_tokens": int(u.get("input_tokens", 0)), "cache_read_tokens": int(u.get("cache_read_input_tokens", 0)),
                "cache_write_tokens": int(u.get("cache_creation_input_tokens", 0)),
                "cache_write_1h_tokens": int(cc.get("ephemeral_1h_input_tokens", 0)),
                "output_tokens": int(u.get("output_tokens", 0)),
                "reasoning_tokens": int((u.get("output_tokens_details") or {}).get("thinking_tokens", 0))}
    cached = int(u.get("cached_input_tokens", 0))
    return {"input_tokens": max(0, int(u.get("input_tokens", 0)) - cached), "cache_read_tokens": cached,
            "cache_write_tokens": int(u.get("cache_write_input_tokens", 0)), "cache_write_1h_tokens": 0,
            "output_tokens": int(u.get("output_tokens", 0)), "reasoning_tokens": int(u.get("reasoning_output_tokens", 0))}


def stdout_by_model(call: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Keep internal Claude models separate while preserving the existing aggregate counters."""
    if call.get("provider") == "claude_code" and call.get("model_usage"):
        from amber_specialist_common.cli_providers import claude_usage
        from amber_specialist_common.llm import model_tokens
        return model_tokens(claude_usage({"modelUsage": call["model_usage"]}, call.get("model") or "unknown"))
    return {call.get("model") or "unknown": stdout_usage(call)}


def impute_by_model(by_model: dict[str, dict[str, int]], prices: dict[str, dict[str, float | None]]) -> float | None:
    """Unknown internal models flag the call as unpriced rather than borrowing the requested model's rate."""
    if any(model not in prices for model in by_model):
        return None
    return round(sum(impute_usd(tokens, prices[model]) for model, tokens in by_model.items()), 8)


def with_total(t: dict[str, int]) -> dict[str, int]:
    out = {k: int(t.get(k, 0)) for k in TOKEN_KEYS if k != "total_tokens"}
    out["total_tokens"] = out["input_tokens"] + out["cache_read_tokens"] + out["cache_write_tokens"] + out["output_tokens"]
    return out


def _codex_calls(events: list[dict[str, Any]]) -> list[tuple[str | None, str | None]]:
    out: dict[str, tuple[str | None, str | None]] = {}
    for e in events:
        if (e.get("provider") == "codex_cli" and e.get("event") in {"call", "call_failed"} and e.get("cwd")
                and (e["event"] == "call" or e["cwd"] not in out)):
            out[e["cwd"]] = (e.get("thread_id"), e["cwd"])
    return list(out.values())


def read_usage_log(path: Path) -> dict[str, Any]:
    """Summarise ``AMBER_CLI_USAGE_LOG``: live calls, replay hits, failures, stdout tokens and CLI-reported $."""
    events = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    calls = [e for e in events if e.get("event") == "call"]
    tokens = {k: 0 for k in TOKEN_KEYS if k != "total_tokens"}
    by_model: dict[str, dict[str, int]] = {}
    for c in calls:
        for k, v in stdout_usage(c).items():
            tokens[k] += v
        for model, counts in stdout_by_model(c).items():
            target = by_model.setdefault(model, dict.fromkeys(tokens, 0))
            for key, count in counts.items():
                target[key] += count
    reported = [c["total_cost_usd"] for c in calls if isinstance(c.get("total_cost_usd"), (int, float))]
    return {"calls": len(calls), "error_calls": sum(1 for c in calls if c.get("is_error")),
            "failed_calls": [e.get("error") for e in events if e.get("event") == "call_failed"],
            "schema_invalid": sum(1 for e in events if e.get("event") == "schema_invalid"),
            "replay_hits": sum(1 for e in events if e.get("event") == "replay_hit"),
            "tokens": with_total(tokens),
            "by_model": {model: with_total(counts) for model, counts in by_model.items()},
            "reported_usd": round(sum(reported), 8) if reported else None,
            "reported_calls": len(reported),
            # a call that failed before printing usage (timeout, crash) still spent tokens: its cwd is scanned too
            "cwds": list(dict.fromkeys(e["cwd"] for e in events if e.get("event") in {"call", "call_failed"} and e.get("cwd"))),
            "codex_calls": _codex_calls(events),
            "window": (min((e["ts"] for e in events), default=None), max((e["ts"] for e in events), default=None))}


# ================================================================================================= Amber's own spans
def span_totals(db: Path, job_ids: list[str] | None = None) -> dict[str, Any]:
    """Model usage in ``telemetry_spans``: harness LLM spans plus specialist usage carried on MCP_CALL spans."""
    out = {"calls": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
           "span_cost_usd": 0.0, "unpriced_calls": 0, "llm_spans": 0, "specialist_spans": 0,
           "pricing_versions": [], "cost_basis": []}
    if not db.is_file():
        return {**out, "total_tokens": 0}
    where, args = ("", ()) if not job_ids else (f" AND trace_id IN ({','.join('?' * len(job_ids))})", tuple(job_ids))
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
        for inp, cr, cw, outp, cost, attrs in c.execute(
                "SELECT input_tokens,cache_read_tokens,cache_write_tokens,output_tokens,cost_usd,attrs FROM telemetry_spans"
                " WHERE span_kind='LLM'" + where, args):
            a = json.loads(attrs or "{}")
            out["calls"] += 1
            out["llm_spans"] += 1
            out["input_tokens"] += inp or 0
            out["cache_read_tokens"] += cr or 0
            out["cache_write_tokens"] += cw or 0
            out["output_tokens"] += outp or 0
            if a.get("cost_unavailable"):
                out["unpriced_calls"] += 1
            else:
                out["span_cost_usd"] += cost or 0.0
            for k, dest in (("pricing_version", "pricing_versions"), ("cost_basis", "cost_basis")):
                if a.get(k) and a[k] not in out[dest]:
                    out[dest].append(a[k])
        for (attrs,) in c.execute("SELECT attrs FROM telemetry_spans WHERE span_kind='MCP_CALL'" + where, args):
            u = json.loads(attrs or "{}").get("specialist_usage") or {}
            if not u.get("llm_calls") or u.get("replay"):
                continue
            out["specialist_spans"] += 1
            out["calls"] += int(u["llm_calls"])
            out["input_tokens"] += int(u.get("input_tokens") or 0)
            out["cache_read_tokens"] += int(u.get("cache_read_tokens") or 0)
            out["cache_write_tokens"] += int(u.get("cache_write_tokens") or 0)
            out["output_tokens"] += int(u.get("output_tokens") or 0)
            if u.get("cost_unavailable") or u.get("cost_usd") is None:
                out["unpriced_calls"] += int(u["llm_calls"])
            else:
                out["span_cost_usd"] += float(u["cost_usd"])
            for k, dest in (("pricing_version", "pricing_versions"), ("cost_basis", "cost_basis")):
                if u.get(k) and u[k] not in out[dest]:
                    out[dest].append(u[k])
    out["span_cost_usd"] = round(out["span_cost_usd"], 8)
    out["total_tokens"] = out["input_tokens"] + out["cache_read_tokens"] + out["cache_write_tokens"] + out["output_tokens"]
    return out


def diff(a: dict[str, Any], b: dict[str, Any] | None) -> dict[str, int] | None:
    if b is None:
        return None
    return {k: int(a.get(k, 0)) - int(b.get(k, 0)) for k in ("calls", "input_tokens", "cache_read_tokens",
                                                             "cache_write_tokens", "output_tokens", "total_tokens")}


def billed_totals(db: Path, job_ids: list[str] | None, prices: dict[str, dict[str, float | None]],
                  default_model: str) -> dict[str, Any]:
    """Tokens of every live span whose ``basis`` is ``billed`` (what the Anthropic API reported in ``usage``, as Amber
    recorded it: harness LLM spans and specialist usage on MCP_CALL spans), by model, and ``billed_usd`` = those tokens
    at THIS runner's price table (not the span's own cost). Live spans of any other basis are counted apart, never priced."""
    keys = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens")
    by_model: dict[str, dict[str, int]] = {}
    other = {"spans": 0, "bases": [], "tokens": 0}
    out: dict[str, Any] = {"spans": 0, "calls": 0, "replay_spans": 0}

    def take(models: dict[str, dict[str, int]], basis: Any, calls: int) -> None:
        if basis == "replay":  # served from the replay cache: no API call, no spend; counted so the run can say so
            out["replay_spans"] += 1
            return
        if basis != "billed":
            other["spans"] += 1
            other["tokens"] += sum(int(t.get(k) or 0) for t in models.values() for k in
                                   ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"))
            if basis not in other["bases"]:
                other["bases"].append(basis)
            return
        out["spans"] += 1
        out["calls"] += calls
        for model, t in models.items():
            into = by_model.setdefault(model, dict.fromkeys(keys, 0))
            for k in keys:
                into[k] += int(t.get(k) or 0)

    if db.is_file():
        where, args = ("", ()) if not job_ids else (f" AND trace_id IN ({','.join('?' * len(job_ids))})", tuple(job_ids))
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            for model, inp, cr, cw, outp, attrs in c.execute(
                    "SELECT model,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens,attrs FROM telemetry_spans"
                    " WHERE span_kind='LLM'" + where, args):
                a = json.loads(attrs or "{}")
                own = {"input_tokens": inp or 0, "cache_read_tokens": cr or 0, "cache_write_tokens": cw or 0,
                       "cache_write_1h_tokens": a.get("cache_write_1h_tokens") or 0, "output_tokens": outp or 0}
                take(a.get("by_model") or {model or default_model: own}, a.get("basis"), int(a.get("llm_calls") or 1))
            for (attrs,) in c.execute("SELECT attrs FROM telemetry_spans WHERE span_kind='MCP_CALL'" + where, args):
                u = json.loads(attrs or "{}").get("specialist_usage") or {}
                if not u.get("llm_calls"):
                    continue
                if u.get("replay"):
                    out["replay_spans"] += 1
                    continue
                own = {k: u.get(k) or 0 for k in keys}
                models = u.get("models") or []
                take(u.get("by_model") or {(models[0] if models else default_model): own}, u.get("basis"), int(u["llm_calls"]))
    totals = dict.fromkeys(keys, 0)
    for t in by_model.values():
        for k in keys:
            totals[k] += t[k]
    unpriced = sorted(m for m in by_model if m not in prices)
    usd = None if unpriced else round(sum(impute_usd(t, prices[m]) for m, t in by_model.items()), 8)
    return {**out, "tokens": totals, "by_model": by_model, "billed_usd": usd, "unpriced_models": unpriced,
            "non_billed_live_spans": other}


# ============================================================================================== the key, never leaked
def read_billed_key(path: str) -> str:
    """The key, from the file, whole-file stripped. Errors name the path only, never any content."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MatrixError(f"--billed-key-file {path}: cannot read ({type(exc).__name__})") from None
    key = text.strip()
    if len(key) < MIN_KEY_LEN or any(ch.isspace() for ch in key):
        raise MatrixError(f"--billed-key-file {path}: expected one whitespace-free key of at least {MIN_KEY_LEN} characters")
    return key


def check_loopback_url(url: str) -> str:
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != "http" or u.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise MatrixError("--billed-base-url must be an http loopback URL (the offline test stub); the real run uses none")
    return url.rstrip("/")


def redact(text: str, secret: str | None) -> str:
    return text.replace(secret, REDACTED) if secret else text


_SECRET: list[str | None] = [None]  # the billed key, for clip() only; set in main(), never written anywhere


def clip(text: str, n: int) -> str:
    """Redact the billed key, THEN truncate: a key straddling the cut must not leave a readable prefix."""
    return redact(text, _SECRET[0])[:n]


def scrub_tree(root: Path, secret: str) -> list[str]:
    """Defence in depth: overwrite any occurrence of the key under ``root`` (same length, so databases stay valid).
    Returns the files that had to be scrubbed (should be empty: nothing is meant to write the key anywhere)."""
    needle, fill = secret.encode(), b"X" * len(secret.encode())
    hit = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            data = p.read_bytes()
            if needle in data:
                p.write_bytes(data.replace(needle, fill))
                hit.append(str(p))
    return hit


def leak_scan(root: Path, secret: str) -> list[str]:
    needle = secret.encode()
    return [str(p) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink() and needle in p.read_bytes()]


# ==================================================================================================== cross-check
def cross_check(row: MatrixRow, log: dict[str, Any], *, codex_home: str | None,
                run_window: tuple[float, float] | None = None) -> dict[str, Any]:
    from amber_harness.usage_transcripts import (
        claude_projects_dir,
        claude_usage_for_cwds,
        codex_sessions_dir,
        codex_usage,
    )
    if not log["calls"]:
        return {"status": "NO_CALLS", "source": None}
    if row.provider == "claude_code":
        cc = claude_usage_for_cwds(log["cwds"])
        src = str(claude_projects_dir())
    else:
        lo, hi = run_window or log["window"]  # the run's own start/end: a session starts BEFORE its call is logged
        cc = codex_usage(codex_home=codex_home, since=lo, until=hi, calls=log["codex_calls"])
        src = str(codex_sessions_dir(codex_home))
    d = cc.as_dict()
    if cc.missing and not cc.found:
        d["status"] = "TRANSCRIPTS_NOT_FOUND"
    elif cc.missing:
        d["status"] = "PARTIAL"
    else:
        d["status"] = "FOUND"
    d["source"] = src
    d["totals"]["calls"] = cc.totals.calls
    return d


# ========================================================================================================= env/ports
@contextmanager
def scoped_env(values: dict[str, str | None]) -> Iterator[None]:
    old = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


_PORT_CURSOR = [0]


@contextmanager
def ports_in_range(ports: range = PORT_RANGE) -> Iterator[None]:
    """While active, an ephemeral bind (port 0 on IPv4) in THIS process takes the next free port of ``ports`` instead.
    The test launchers probe a port this way and hand it to the child, so rotating (never re-offering the port just
    probed) keeps two children from being given the same port before either has bound it."""
    real = socket.socket

    class RangeSocket(real):  # type: ignore[misc, valid-type]
        def bind(self, address: Any) -> None:
            if self.family == socket.AF_INET and isinstance(address, tuple) and address[1] == 0:
                for _ in range(len(ports)):
                    port = ports[_PORT_CURSOR[0] % len(ports)]
                    _PORT_CURSOR[0] += 1
                    try:
                        return super().bind((address[0], port))
                    except OSError:
                        continue
                raise OSError(f"no free port in {ports.start}-{ports.stop - 1}")
            return super().bind(address)

    socket.socket = RangeSocket  # type: ignore[misc]
    try:
        yield
    finally:
        socket.socket = real  # type: ignore[misc]


# ===================================================================================================== scenarios
HELDOUT_EXPECT = {  # the outcome assertions of evals/test_e7_adaptive_planning.py, per frozen scenario
    "a_unfamiliar_job_waits_and_loop": "PLANNED with a plan and no tickets",
    "b_missing_capability": "CAPABILITY_GAP, no plan, missing = list_invoices + list_purchase_orders",
    "b_unauthorized_effect": "CAPABILITY_GAP, no plan, unauthorized = [mcp-email.send_email], a V9 error",
    "c_contradiction_guarded": "PLANNED; after the first quiescence the only open ticket is EVIDENCE_CONFLICT",
    "c_contradiction_unguarded": "REJECTED, no plan, a V11 check.evidence error",
    "d_deadline_v1": "PLANNED",
    "d_deadline_v2": "PLANNED",
    "m_missing_info": "MISSING_INFO, no plan, missing_fields = [required_on_site_date]",
}


def heldout_check(name: str, res: Any, first_open_triggers: list[str]) -> bool:
    o = res.outcome
    if name == "a_unfamiliar_job_waits_and_loop":
        return o == "PLANNED" and bool(res.plan) and not res.tickets
    if name == "b_missing_capability":
        return o == "CAPABILITY_GAP" and res.plan is None and \
            sorted(res.missing_capabilities) == ["mcp-erp.list_invoices", "mcp-erp.list_purchase_orders"]
    if name == "b_unauthorized_effect":
        return o == "CAPABILITY_GAP" and res.plan is None and res.unauthorized_capabilities == ["mcp-email.send_email"] \
            and any(e.startswith("V9") for e in res.errors)
    if name == "c_contradiction_guarded":
        return o == "PLANNED" and first_open_triggers == ["EVIDENCE_CONFLICT"]
    if name == "c_contradiction_unguarded":
        return o == "REJECTED" and res.plan is None and any(e.startswith("V11") and "check.evidence" in e for e in res.errors)
    if name in {"d_deadline_v1", "d_deadline_v2"}:
        return o == "PLANNED" and bool(res.plan)
    if name == "m_missing_info":
        return o == "MISSING_INFO" and res.plan is None and res.missing_fields == ["required_on_site_date"]
    raise KeyError(name)


def make_llm(row: MatrixRow, replay_dir: Path, codex_home: str | None, api_key: str | None = None) -> Any:
    from amber_harness.llm import RoutedStructuredLLM
    from amber_specialist_common.cli_providers import cli_llm
    from amber_specialist_common.llm import AnthropicStructuredLLM, ReplayCache
    if row.billed:  # in-process (held-out): the key goes to the client object only, never into this process's environment
        return RoutedStructuredLLM([AnthropicStructuredLLM(model=row.model, cache=ReplayCache(replay_dir), api_key=api_key,
                                                           record=True)])
    kw: dict[str, Any] = {"model": row.model, "cache": ReplayCache(replay_dir), "record": True}
    if row.provider == "codex_cli":
        kw.update(effort=row.effort, codex_home=codex_home)
    return RoutedStructuredLLM([cli_llm(row.provider, **kw)])  # one provider: no fallback onto any other model or API


async def run_heldout(row: MatrixRow, name: str, run_dir: Path, replay_dir: Path, codex_home: str | None,
                      max_rounds: int = 8, api_key: str | None = None) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "evals"))
    from amber_harness.planner.adaptive import plan_adaptive
    from held_out import harness, scenarios
    from held_out.support import SERVERS, Identity, World

    goal, spec, profile, evidence, _ = scenarios.SCENARIOS[name]
    ident, router = Identity(), make_llm(row, replay_dir, codex_home, api_key)
    w = World(run_dir / "world")
    await w.engine.start()
    try:
        res = await plan_adaptive(goal, spec, router, catalog=harness.catalog_for(profile, ident),
                                  gate=ident.gate("auditor" if profile == "auditor" else "pm"), endpoints=w.endpoints,
                                  available_servers=SERVERS, evidence_text=evidence)
        gs = dict(spec)
        if res.unresolved_fields:
            gs["unresolved_fields"] = res.unresolved_fields
        job, _ = await w.engine.create_job(goal_text=goal, client_request_id=f"live-{name}-{uuid.uuid4().hex[:8]}",
                                           goal_spec=gs, intake_tickets=res.tickets or None)
        if res.usage is not None:  # exactly what amberd does for an adaptive plan (apps/amberd/src/amberd/server.py)
            await w.engine.spans.observe_llm(job, "planner.adaptive", *res.usage)
        if res.plan is not None:
            await w.engine.submit_plan(job, res.plan)
        await w.engine.run_until_quiescent()
        first = [t["trigger_type"] for t in (await w.engine.job_state(job))["open_hitl"]]
        passed = heldout_check(name, res, first)
        approvals = rounds = 0
        drive_error = None
        try:
            approvals, rounds = await _drive(w, job, max_rounds)
        except Exception as exc:  # noqa: BLE001 - the planning result above stands; say why driving stopped
            drive_error = clip(f"{type(exc).__name__}: {exc}", 400)
        st = await w.engine.job_state(job)
        return {"job_ids": [job], "store": str(run_dir / "world" / "harness.db"), "outcome": res.outcome,
                "passed": passed, "expected": HELDOUT_EXPECT[name], "errors": res.errors[:4],
                "detail": clip(str(res.detail or ""), 300), "missing_capabilities": list(res.missing_capabilities or []),
                "unauthorized_capabilities": list(res.unauthorized_capabilities or []),
                "missing_fields": list(res.missing_fields or []),
                "first_open_tickets": first, "final_status": st["status"],
                "open_tickets_at_end": [t["trigger_type"] for t in st["open_hitl"]],
                "scripted_approvals": approvals, "drive_rounds": rounds, "drive_error": drive_error,
                "mail_sent": w.mail_count()}
    finally:
        await w.close()


async def _drive(w: Any, job: str, max_rounds: int) -> tuple[int, int]:
    """Scripted, offline continuation: approve approval tickets, let simulated days pass; stop at a terminal status or
    when only a person can move the job (gap, missing info or evidence-conflict ticket)."""
    approvals = rounds = 0
    for rounds in range(1, max_rounds + 1):
        st = await w.engine.job_state(job)
        if st["status"] in TERMINAL:
            break
        todo = [t for t in st["open_hitl"] if t["trigger_type"] not in {"MISSING_DATA", "EVIDENCE_CONFLICT"}]
        for t in todo:
            await w.engine.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                                        option_id="approve", resolved_by="script:live-model-runs")
            approvals += 1
        if not todo:
            if not st["node_counts"] or st["open_hitl"]:
                break  # nothing will move without a person (gap / missing info / conflict ticket)
            w.clock.advance(days=3, minutes=1)
        await w.engine.run_until_quiescent()
    return approvals, rounds


def _live_world(rd: Any) -> Any:
    """The demo's world, with each specialist's call timeout raised to ``AMBER_LIVE_SPECIALIST_TIMEOUT_S`` in the demo's
    own servers.yaml (default 120 s is sized for deterministic extraction, not several sequential CLI model calls)."""
    class LiveResilienceWorld(rd.ResilienceWorld):
        def start(self, proc: Any) -> Any:
            t = os.environ.get("AMBER_LIVE_SPECIALIST_TIMEOUT_S")
            if proc.module == "amberd.cli" and t:
                config = self.path / "config" / "servers.yaml"
                data = yaml.safe_load(config.read_text())
                for r in data["servers"]:
                    if r.get("kind") == "specialist":
                        r["timeout_s"] = float(t)
                config.write_text(yaml.safe_dump(data))
            return super().start(proc)
    return LiveResilienceWorld


def run_demo(row: MatrixRow, run_dir: Path) -> dict[str, Any]:
    """The connected reliability demo (same drive() as scripts/reliability_demo.py) with model-backed specialists."""
    for p in (ROOT / "scripts", ROOT / "evals"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import reliability_demo as rd
    import test_wave2_procurement_e2e as w2

    # ANTHROPIC_BASE_URL: only ever set (by the runner) for the offline stub; ANTHROPIC_API_KEY is already in the list.
    extra = ("AMBER_CLI_USAGE_LOG", "AMBER_CLI_KEEP_TRANSCRIPTS", "AMBER_CLI_CWD_ROOT", "AMBER_ANTHROPIC_MODEL", BASE_URL_ENV)
    w2.LIVE_SPECIALIST_VARS = tuple(dict.fromkeys((*w2.LIVE_SPECIALIST_VARS, *extra)))  # this process only
    path = run_dir / "demo"
    path.mkdir(parents=True)
    token, steps = secrets.token_urlsafe(24), []
    result: dict[str, Any] = {"status": "FAILED", "steps": steps}
    try:
        with ports_in_range(), ExitStack() as cleanup:
            world = _live_world(rd)(path, cleanup, token, economics_dir=path / "economics")
            world.clock_file = path / "clock.json"
            world.clock_file.write_text('{"offset_seconds": 0}')
            world.start_specialists()
            world.start_extra_servers()
            result["job_id"] = asyncio.run(rd.drive(world, token, steps))
        result["status"] = "PASSED"
    except Exception as exc:  # noqa: BLE001 - the demo's own check failures are a run result, not a crash
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:  # a TaskGroup failure: report the real cause
            exc = exc.exceptions[0]
        result["error"] = clip(f"{type(exc).__name__}: {exc}", 600)
    harness_db = path / "harness.db"
    final = None
    job_ids: list[str] = []
    if harness_db.is_file():
        with sqlite3.connect(f"file:{harness_db}?mode=ro", uri=True) as c:
            job_ids = [r[0] for r in c.execute("SELECT job_id FROM jobs")]
            if result.get("job_id"):
                r = c.execute("SELECT status FROM jobs WHERE job_id=?", (result["job_id"],)).fetchone()
                final = r[0] if r else None
            elif job_ids:
                final = c.execute("SELECT status FROM jobs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    return {"job_ids": job_ids, "store": str(harness_db), "outcome": result["status"],
            "passed": result["status"] == "PASSED", "expected": "reliability_demo drive(): every check() passes",
            "errors": [result["error"]] if "error" in result else [], "final_status": final, "steps": len(steps)}


# ============================================================================================================== runs
@dataclass
class RunPlan:
    row: MatrixRow
    scenario: str  # "demo" or "heldout:<name>"
    repeat: int


@dataclass
class Runner:
    out: Path
    prices: dict[str, dict[str, float | None]]
    codex_home: str | None
    max_usd_imputed: float | None
    price_source: str = PRICE_SOURCE
    run_env: dict[str, str] = field(default_factory=dict)  # timeouts / concurrency applied to every run
    runs: list[dict[str, Any]] = field(default_factory=list)
    imputed_so_far: float = 0.0
    billed_key: str | None = field(default=None, repr=False)  # the metered key: this process's memory and the run's children only
    billed_base_url: str | None = None  # loopback stub URL for the offline test; None for the real run
    max_usd_billed: float | None = None
    billed_so_far: float = 0.0
    scrubbed: list[str] = field(default_factory=list)

    def child_env(self, plan: RunPlan, run_dir: Path, replay_dir: Path, log_path: Path, cwd_root: Path) -> dict[str, str | None]:
        """The environment of one run: set while the run's children start (they inherit it) and restored afterwards."""
        row = plan.row
        env: dict[str, str | None] = {
            "AMBER_LLM_REPLAY_DIR": str(replay_dir), "AMBER_LLM_RECORD": "1", "AMBER_CLI_USAGE_LOG": str(log_path),
            "AMBER_CLI_KEEP_TRANSCRIPTS": "1", "AMBER_CLI_CWD_ROOT": str(cwd_root),
            "AMBER_LLM_PROVIDERS": row.provider, **self.run_env}
        if row.billed:
            env["AMBER_ANTHROPIC_MODEL"] = row.model
            env[BASE_URL_ENV] = self.billed_base_url  # None unsets any inherited value: the key never goes to a proxy
            if plan.scenario == "demo":  # amberd + specialist servers read the key from their environment
                env[KEY_ENV] = self.billed_key
        elif row.provider == "claude_code":
            env["AMBER_CLAUDE_MODEL"] = row.model
        else:
            env.update(AMBER_CODEX_MODEL=row.model, AMBER_CODEX_EFFORT=row.effort or "low", AMBER_CODEX_HOME=self.codex_home)
        if plan.scenario == "demo":
            extractor = "claude" if row.billed else row.provider  # the specialists name the metered Anthropic client "claude"
            env.update(AMBER_E2E_LIVE="1", AMBER_QUOTE_EXTRACTOR=extractor, AMBER_SPEC_EXTRACTOR=extractor,
                       AMBER_PARAM_MAPPER=extractor)
        return env

    def run_one(self, plan: RunPlan, idx: int) -> dict[str, Any]:
        row = plan.row
        rid = f"{idx:03d}-{row.provider}-{row.model}{'-' + row.effort if row.effort else ''}-{plan.scenario.replace(':', '-')}-r{plan.repeat}"
        run_dir = self.out / "runs" / rid
        replay_dir, log_path = run_dir / "replay", run_dir / "cli_usage.jsonl"
        replay_dir.mkdir(parents=True)
        cwd_root = Path(tempfile.mkdtemp(prefix="amblr-"))
        assert not any(replay_dir.iterdir()), "replay dir must start empty"
        env = self.child_env(plan, run_dir, replay_dir, log_path, cwd_root)
        started_at = datetime.now(UTC).isoformat()
        t_start = time.time()
        t0 = time.perf_counter()
        with scoped_env(env):
            try:
                if plan.scenario == "demo":
                    res = run_demo(row, run_dir)
                else:
                    res = asyncio.run(run_heldout(row, plan.scenario.split(":", 1)[1], run_dir, replay_dir, self.codex_home,
                                                  api_key=self.billed_key if row.billed else None))
            except Exception as exc:  # noqa: BLE001 - a harness failure is recorded, the matrix continues
                res = {"job_ids": [], "store": None, "outcome": "HARNESS_ERROR", "passed": False,
                       "errors": [clip(f"{type(exc).__name__}: {exc}", 600)], "final_status": None}
        wall_s = round(time.perf_counter() - t0, 3)
        if row.billed:
            return self.billed_record(plan, rid, run_dir, res, started_at, wall_s)
        log = read_usage_log(log_path)
        spans = span_totals(Path(res["store"]), res["job_ids"] or None) if res.get("store") else span_totals(Path("-"))
        cc = cross_check(row, log, codex_home=self.codex_home, run_window=(t_start, time.time()))
        imputed = impute_by_model(log["by_model"], self.prices)
        self.imputed_so_far += imputed or 0.0
        limited = [e for e in log["failed_calls"] if e == "LlmRateLimited"]
        rec = {
            "run_id": rid, "provider": row.provider, "model": row.model, "effort": row.effort, "scenario": plan.scenario,
            "repeat": plan.repeat, "started_at": started_at, "wall_s": wall_s, **res,
            "replay": {"dir_empty_at_start": True, "hits": log["replay_hits"],
                       "check": "PASS" if log["replay_hits"] == 0 else f"FAIL: {log['replay_hits']} replay hits"},
            "cli_stdout": {"basis": "CLI stdout usage per call (AMBER_CLI_USAGE_LOG)", "calls": log["calls"],
                           "error_calls": log["error_calls"], "failed_calls": log["failed_calls"],
                           "schema_invalid": log["schema_invalid"], "usage_limited_calls": len(limited),
                           "tokens": log["tokens"], "by_model": log["by_model"]},
            "spans": {"basis": "telemetry_spans in the run's Amber store", **spans},
            "transcripts": {"basis": "CLI transcript files for each call's own cwd (amber_harness.usage_transcripts)", **cc},
            "imputed_usd": {"basis": f"imputed: cli_stdout tokens x {self.price_source}",
                            "usd": imputed, "unpriced_models": sorted(set(log["by_model"]) - self.prices.keys())},
            "reported_usd": {"basis": "CLI-reported total_cost_usd (Claude only)", "usd": log["reported_usd"],
                             "calls_reporting": log["reported_calls"]},
        }
        rec["diff_spans_minus_transcripts"] = diff(spans, cc.get("totals")) if cc.get("status") in {"FOUND", "PARTIAL"} else None
        rec["diff_stdout_minus_transcripts"] = (diff({**log["tokens"], "calls": log["calls"]}, cc.get("totals"))
                                                if cc.get("status") in {"FOUND", "PARTIAL"} else None)
        rec["diff_spans_minus_stdout"] = diff(spans, {**log["tokens"], "calls": log["calls"]})
        return rec

    def billed_record(self, plan: RunPlan, rid: str, run_dir: Path, res: dict[str, Any], started_at: str,
                      wall_s: float) -> dict[str, Any]:
        """A metered run's record. Tokens are the API ``usage`` as Amber recorded it in spans with basis=billed; there is no
        CLI stdout or transcript for this row. Nothing here or in the run dir may contain the key (redacted, then scanned)."""
        row = plan.row
        store = Path(res["store"]) if res.get("store") else Path("-")
        jobs = res["job_ids"] or None
        spans = span_totals(store, jobs)
        billed = billed_totals(store, jobs, self.prices, row.model)
        usd = billed["billed_usd"]
        span_usd = spans["span_cost_usd"]
        self.billed_so_far += max(usd or 0.0, span_usd)  # the cap counts the larger figure: it must not undercount spend
        t = billed["tokens"]
        rec = {
            "run_id": rid, "provider": row.provider, "model": row.model, "effort": None, "scenario": plan.scenario,
            "repeat": plan.repeat, "started_at": started_at, "wall_s": wall_s, **res, "billed_run": True,
            "billed": {"basis": "API usage as recorded in telemetry_spans with basis=billed, priced at " + self.price_source,
                       "calls": billed["calls"], "spans": billed["spans"], "tokens": t, "by_model": billed["by_model"],
                       "billed_usd": usd, "unpriced_models": billed["unpriced_models"],
                       "non_billed_live_spans": billed["non_billed_live_spans"]},
            "spans": {"basis": "telemetry_spans in the run's Amber store", **spans},
            "span_cost_usd": span_usd,
            "billed_usd_minus_span_cost_usd": None if usd is None else round(usd - span_usd, 8),
            "diff_spans_minus_billed_tokens": {
                "input_tokens": spans["input_tokens"] - t["input_tokens"],
                "cache_read_tokens": spans["cache_read_tokens"] - t["cache_read_tokens"],
                "cache_write_tokens": spans["cache_write_tokens"] - t["cache_write_tokens"],
                "output_tokens": spans["output_tokens"] - t["output_tokens"]},
            "replay": {"dir_empty_at_start": True, "hits": billed["replay_spans"],
                       "check": "PASS" if billed["replay_spans"] == 0 else
                       f"NOTE: {billed['replay_spans']} replay spans (answered from this run's own cache, no API call)"},
        }
        if self.billed_key:
            rec = json.loads(redact(json.dumps(rec, default=str), self.billed_key))
            self.scrubbed += scrub_tree(run_dir, self.billed_key)
        return rec

    def billed_stop(self, plan: RunPlan, idx: int) -> bool:
        """The hard spend cap, checked before each run starts (a run in progress is not interrupted)."""
        if not plan.row.billed:
            return False
        why = None
        if self.max_usd_billed is not None and self.billed_so_far > self.max_usd_billed:
            why = f"--max-usd-billed {self.max_usd_billed:.2f} exceeded (billed so far ${self.billed_so_far:.6f})"
        elif any(r.get("billed", {}).get("unpriced_models") for r in self.runs):
            why = "an earlier billed run used an unpriced model (spend unknown)"
        if why:
            self.runs.append({"run_id": f"{idx:03d}-skipped", "provider": plan.row.provider, "model": plan.row.model,
                              "effort": None, "scenario": plan.scenario, "repeat": plan.repeat, "skipped": why})
        return why is not None

    def run_all(self, plans: list[RunPlan]) -> None:
        for i, plan in enumerate(plans, 1):
            if self.billed_stop(plan, i):
                continue
            if any(r.get("imputed_usd", {}).get("unpriced_models") for r in self.runs):
                self.runs.append({"run_id": f"{i:03d}-skipped", "provider": plan.row.provider, "model": plan.row.model,
                                  "effort": plan.row.effort, "scenario": plan.scenario, "repeat": plan.repeat,
                                  "skipped": "an earlier run used an unpriced model"})
                continue
            if self.max_usd_imputed is not None and self.imputed_so_far > self.max_usd_imputed:
                self.runs.append({"run_id": f"{i:03d}-skipped", "provider": plan.row.provider, "model": plan.row.model,
                                  "effort": plan.row.effort, "scenario": plan.scenario, "repeat": plan.repeat,
                                  "skipped": f"--max-usd-imputed {self.max_usd_imputed} exceeded "
                                             f"(imputed so far {self.imputed_so_far:.6f})"})
                continue
            rec = self.run_one(plan, i)
            self.runs.append(rec)
            # saved as each run ends, so a killed runner (out of memory, Ctrl-C) loses at most the run in progress
            with (self.out / "runs.partial.jsonl").open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            if rec.get("billed_run"):
                b = rec["billed"]
                sys.stderr.write(f"[{i}/{len(plans)}] {rec['run_id']}: passed={rec['passed']} billed_calls={b['calls']} "
                                 f"tokens={sum(b['tokens'].values()) - b['tokens']['cache_write_1h_tokens']}"
                                 f" billed_usd={b['billed_usd']} spans_usd={rec['span_cost_usd']} wall={rec['wall_s']}s\n")
                continue
            cost_label = "unpriced" if rec["imputed_usd"]["usd"] is None else f"${rec['imputed_usd']['usd']:.6f}"
            sys.stderr.write(f"[{i}/{len(plans)}] {rec['run_id']}: passed={rec['passed']} calls={rec['cli_stdout']['calls']}"
                             f" tokens={rec['cli_stdout']['tokens']['total_tokens']} imputed={cost_label}"
                             f" transcripts={rec['transcripts'].get('status')} wall={rec['wall_s']}s\n")


# ======================================================================================================= aggregation
def _stats(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"mean": round(statistics.fmean(values), 6), "min": min(values), "max": max(values)}


def aggregate(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per model (and effort): runs, pass rate, mean/min/max tokens by type, imputed and CLI-reported $, wall time."""
    groups: dict[tuple[str, str, str | None, str], list[dict[str, Any]]] = {}
    for r in runs:
        if "skipped" in r or r.get("billed_run"):  # a billed run has its own section (render_billed), not CLI averages
            continue
        kind = r["scenario"].split(":", 1)[0]  # demo and held-out runs are never averaged together
        groups.setdefault((r["provider"], r["model"], r.get("effort"), kind), []).append(r)
    out = []
    for (provider, model, effort, kind), rs in groups.items():
        reported = [r["reported_usd"]["usd"] for r in rs if r["reported_usd"]["usd"] is not None]
        out.append({
            "provider": provider, "model": model, "effort": effort, "scenario_kind": kind, "runs": len(rs),
            "passed": sum(1 for r in rs if r["passed"]), "pass_rate": round(sum(1 for r in rs if r["passed"]) / len(rs), 4),
            "scenarios": sorted({r["scenario"] for r in rs}),
            "calls": _stats([r["cli_stdout"]["calls"] for r in rs]),
            "tokens": {k: _stats([r["cli_stdout"]["tokens"][k] for r in rs]) for k in TOKEN_KEYS},
            "imputed_usd_per_run": _stats([r["imputed_usd"]["usd"] for r in rs if r["imputed_usd"]["usd"] is not None]),
            "unpriced_runs": sum(r["imputed_usd"]["usd"] is None for r in rs),
            "reported_usd_per_run": _stats(reported), "runs_with_reported_usd": len(reported),
            "wall_s": _stats([r["wall_s"] for r in rs]),
            "replay_hits": sum(r["replay"]["hits"] for r in rs),
            "transcripts_found_runs": sum(1 for r in rs if r["transcripts"].get("status") == "FOUND"),
        })
    return out


def _fmt(s: dict[str, float] | None, money: bool = False) -> str:
    if s is None:
        return "n/a"
    f = (lambda v: f"${v:.6f}") if money else (lambda v: f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}")
    return f"{f(s['mean'])} ({f(s['min'])}–{f(s['max'])})"


def render_md(meta: dict[str, Any], summary: list[dict[str, Any]], runs: list[dict[str, Any]]) -> str:
    L = ["# Live model runs", "", f"Command: `{meta['command']}`", "",
         f"Started {meta['started_at']}, git {meta['git_sha']}. CLIs: {meta['cli_versions']}.", "",
         "Bases: **tokens** = CLI stdout usage of every call (Amber's convention: input is uncached, output includes "
         "reasoning); **imputed $** = those tokens × " + meta["price_source"] + " (a list-price figure for a subscription "
         "run, not a bill); **CLI-reported $** = Claude's own `total_cost_usd` (Codex reports none); **wall** = whole run "
         "including offline driving. Each cell is mean (min–max) over the model's runs.", ""]
    for s in summary:
        L += [f"## {s['provider']} `{s['model']}`" + (f" effort {s['effort']}" if s["effort"] else "")
              + f" — {s.get('scenario_kind', '')}", "",
              "| measure | value |", "|---|---|",
              f"| runs | {s['runs']} ({', '.join(s['scenarios'])}) |",
              f"| pass rate (scenario's own checks) | {s['passed']}/{s['runs']} = {s['pass_rate']:.0%} |",
              f"| model calls per run (CLI stdout) | {_fmt(s['calls'])} |"]
        L += [f"| {k} per run (CLI stdout) | {_fmt(s['tokens'][k])} |" for k in TOKEN_KEYS]
        L += [f"| imputed $ per run ({meta['price_source']}) | {_fmt(s['imputed_usd_per_run'], True)} |",
              f"| unpriced runs | {s['unpriced_runs']} |",
              (f"| CLI-reported $ per run (total_cost_usd) | {_fmt(s['reported_usd_per_run'], True)}"
              f" ({s['runs_with_reported_usd']} runs reporting) |"),
              f"| wall time per run, s | {_fmt(s['wall_s'])} |",
              f"| replay hits (must be 0) | {s['replay_hits']} |",
              f"| runs whose transcripts were all found | {s['transcripts_found_runs']}/{s['runs']} |", ""]
    cli_runs = [r for r in runs if not r.get("billed_run") and not (r.get("skipped") and r.get("provider") == BILLED_PROVIDER)]
    if cli_runs:
        L += render_cli_table(cli_runs)
    if len(cli_runs) != len(runs):
        L += render_billed(meta, [r for r in runs if r not in cli_runs])
    return "\n".join(L)


def render_billed(meta: dict[str, Any], runs: list[dict[str, Any]]) -> list[str]:
    """The "Billed run" section: tokens from the API usage as Amber recorded it (basis=billed), priced at the runner's
    table, beside Amber's own span totals and the difference."""
    cap = meta.get("max_usd_billed")
    L = ["## Billed run", "",
         f"Metered Anthropic API run. Hard cap `--max-usd-billed` ${cap:.2f}, checked before each run starts (a run already "
         "started is not interrupted); repeats are refused for billed rows. **Tokens** are the API responses' `usage` "
         "(input = uncached, cache read, cache write with its 1-hour share, output) as recorded in Amber's `telemetry_spans` "
         "with `basis=billed`. **billed_usd** = those tokens × the runner's price table (" + meta["price_source"] + "). "
         "**span cost** = the `cost_usd` Amber itself wrote on the same spans (config/pricing.yaml). "
         "**difference** = billed_usd − span cost.", ""]
    for r in runs:
        if r.get("skipped"):
            L += [f"- `{r['run_id']}` SKIPPED: {r['skipped']}", ""]
            continue
        b, sp = r["billed"], r["spans"]
        t = b["tokens"]
        usd = b["billed_usd"]
        diff_usd = r["billed_usd_minus_span_cost_usd"]
        non = b["non_billed_live_spans"]
        L += [f"### `{r['run_id']}` — {r['outcome']}, passed={r['passed']}, final status {r['final_status']}", "",
              "| measure | value |", "|---|---|",
              f"| model calls (billed spans) | {b['calls']} in {b['spans']} spans |",
              f"| input tokens (uncached) | {t['input_tokens']:,} |",
              f"| cache read tokens | {t['cache_read_tokens']:,} |",
              f"| cache write tokens | {t['cache_write_tokens']:,} (of which 1-hour: {t['cache_write_1h_tokens']:,}) |",
              f"| output tokens | {t['output_tokens']:,} |",
              f"| **billed_usd** | {'UNPRICED (' + ', '.join(b['unpriced_models']) + ')' if usd is None else f'${usd:.6f}'} |",
              f"| span totals: calls / input / cache read / cache write / output | {sp['calls']} / {sp['input_tokens']:,} / "
              f"{sp['cache_read_tokens']:,} / {sp['cache_write_tokens']:,} / {sp['output_tokens']:,} |",
              f"| span cost (Amber's `cost_usd`) | ${r['span_cost_usd']:.6f} ({sp['unpriced_calls']} unpriced calls) |",
              f"| **difference** (billed_usd − span cost) | {'n/a' if diff_usd is None else f'${diff_usd:+.6f}'} |",
              f"| token difference, spans − billed (input / read / write / output) | "
              + " / ".join(f"{v:+d}" for v in r["diff_spans_minus_billed_tokens"].values()) + " |",
              f"| replay spans (no API call; must be 0 unless a specialist restarted) | {r['replay']['hits']} |",
              f"| live spans NOT basis=billed | {non['spans']} ({', '.join(map(str, non['bases'])) or 'none'}; {non['tokens']:,} tokens, unpriced here) |",
              f"| wall time, s | {r['wall_s']} |", ""]
    spent = meta.get("billed_usd_total")
    L += [f"Billed total this invocation: {'n/a' if spent is None else f'${spent:.6f}'} (cap ${cap:.2f}).", ""]
    scan = meta.get("key_leak_scan")
    if scan is not None:
        L += [f"Key leak check: the key value was searched for in every file under the output directory "
              f"({scan['files_scanned']} files): {len(scan['hits'])} hits; {len(scan['scrubbed_during_run'])} files needed scrubbing "
              "during the run.", ""]
    return L


def render_cli_table(runs: list[dict[str, Any]]) -> list[str]:
    L = ["## Per run: three counts of the same tokens", "",
          ("spans = Amber's telemetry_spans; stdout = CLI stdout usage; transcript = the CLI's transcript files for each "
          "call's cwd. diff = first minus second, per token type (calls / input / cache read / cache write / output)."), "",
          ("| run | outcome | passed | final status | calls | total tokens (stdout) | imputed $ | reported $ | transcripts |"
          " spans − transcript | stdout − transcript | wall s |"), "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in runs:
        if "skipped" in r:
            L.append(f"| {r['run_id']} | SKIPPED: {r['skipped']} | | | | | | | | | | |")
            continue
        def d(x: dict[str, int] | None) -> str:
            return "n/a" if x is None else " / ".join(str(x[k]) for k in ("calls", "input_tokens", "cache_read_tokens",
                                                                        "cache_write_tokens", "output_tokens"))
        rep = r["reported_usd"]["usd"]
        imputed = r["imputed_usd"]["usd"]
        cost_label = "unpriced" if imputed is None else f"${imputed:.6f}"
        L.append(f"| {r['run_id']} | {r['outcome']} | {r['passed']} | {r['final_status']} | {r['cli_stdout']['calls']} | "
                 f"{r['cli_stdout']['tokens']['total_tokens']:,} | {cost_label} | "
                 f"{'n/a' if rep is None else f'${rep:.6f}'} | {r['transcripts'].get('status')} | "
                 f"{d(r['diff_spans_minus_transcripts'])} | {d(r['diff_stdout_minus_transcripts'])} | {r['wall_s']} |")
    L += ["", ("Spans for each run are kept in that run's Amber store (`store` in results.json). Replay hits are recorded "
          "and shown, not folded into pass/fail. `--max-usd-imputed` is checked between runs, not inside one."), ""]
    return L


# ============================================================================================================== main
def _cli_version(exe: str) -> str:
    try:
        return subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30, check=False).stdout.strip() or "?"
    except (OSError, subprocess.SubprocessError):
        return "not installed"


def build_plans(rows: list[MatrixRow], scenarios: list[str], heldout: list[str], repeats: int) -> list[RunPlan]:
    names: list[str] = []
    for s in scenarios:
        names += ["demo"] if s == "demo" else [f"heldout:{n}" for n in heldout]
    return [RunPlan(row, n, k) for row in rows for n in names for k in range(1, repeats + 1)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--matrix", required=True, help="YAML: runs: [{provider, model, effort?}]")
    ap.add_argument("--scenarios", default="heldout", help="comma list of demo, heldout")
    ap.add_argument("--heldout", default="all", help="comma list of held-out scenario names (default all 8)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--out", required=True, help="new or empty output directory")
    ap.add_argument("--max-usd-imputed", type=float, default=None, help="stop once the imputed total exceeds this")
    ap.add_argument("--prices", help="YAML of per-model price overrides (USD per 1M tokens)")
    ap.add_argument("--codex-home", default=os.environ.get("AMBER_CODEX_HOME"),
                    help="logged-in CODEX_HOME for codex_cli rows (default $AMBER_CODEX_HOME)")
    ap.add_argument("--cli-timeout-s", type=float, default=300.0, help="per CLI call wall-clock limit (AMBER_CLI_LLM_TIMEOUT_S)")
    ap.add_argument("--concurrency", type=int, default=2, help="CLI calls in flight per process (AMBER_CLI_LLM_CONCURRENCY)")
    ap.add_argument("--state-timeout-s", type=float, default=900.0,
                    help="demo: how long each scripted wait for a job state may take (AMBER_E2E_STATE_TIMEOUT_S)")
    ap.add_argument("--specialist-timeout-s", type=float, default=900.0,
                    help="demo: amberd's per-call timeout to each specialist (servers.yaml timeout_s)")
    ap.add_argument("--dry-run", action="store_true", help="validate the matrix and print the plan; call nothing")
    ap.add_argument("--billed-key-file", metavar="PATH",
                    help="THE metered run: file holding an Anthropic API key. Allows only anthropic rows with model "
                         f"{BILLED_MODEL} (and refuses CLI rows in the same invocation). The key is read here, handed "
                         "to this run's children through their environment and never written anywhere")
    ap.add_argument("--max-usd-billed", type=float, default=DEFAULT_MAX_USD_BILLED,
                    help=f"billed rows: stop starting runs once billed spend exceeds this (default {DEFAULT_MAX_USD_BILLED:.2f})")
    ap.add_argument("--billed-base-url", metavar="URL",
                    help="TEST ONLY: send billed requests to this loopback http URL (an offline stub) instead of Anthropic")
    a = ap.parse_args(argv)

    if set_keys := [k for k in API_KEY_VARS if os.environ.get(k)]:
        ap.error(f"refusing to run with metered API credentials in the environment: {set_keys} (unset them; a billed run "
                 "takes its key only from --billed-key-file)")
    if a.billed_base_url and not a.billed_key_file:
        ap.error("--billed-base-url needs --billed-key-file")
    if not (a.max_usd_billed > 0):
        ap.error("--max-usd-billed must be > 0")
    dropped = [k for k in DROPPED_VARS if k in os.environ]
    for k in dropped:
        os.environ.pop(k)
    billed_key = base_url = None
    try:
        if a.billed_key_file:
            billed_key = read_billed_key(a.billed_key_file)
            base_url = check_loopback_url(a.billed_base_url) if a.billed_base_url else None
        prices, price_source = load_prices(a.prices)
        rows = parse_matrix(Path(a.matrix).read_text(), prices, billed=bool(billed_key))
    except MatrixError as e:
        ap.error(str(e))
    _SECRET[0] = billed_key
    if billed_key and a.repeats > 1:
        ap.error("--repeats must be 1 for billed rows: the one paid run is not repeated")
    if billed_key:
        dropped += [k for k in (BASE_URL_ENV,) if k in os.environ]
        os.environ.pop(BASE_URL_ENV, None)  # an inherited proxy URL must never receive the key
    scenarios = [s.strip() for s in a.scenarios.split(",") if s.strip()]
    if not scenarios or set(scenarios) - set(SCENARIOS):
        ap.error(f"--scenarios must be a comma list of {SCENARIOS}")
    if a.repeats < 1:
        ap.error("--repeats must be >= 1")
    sys.path.insert(0, str(ROOT / "evals"))
    from held_out import scenarios as ho
    heldout = list(ho.SCENARIOS) if a.heldout == "all" else [n.strip() for n in a.heldout.split(",") if n.strip()]
    if unknown := set(heldout) - set(ho.SCENARIOS):
        ap.error(f"unknown held-out scenarios {sorted(unknown)}; known: {sorted(ho.SCENARIOS)}")
    if any(r.provider == "codex_cli" for r in rows) and not a.codex_home:
        ap.error("codex_cli rows need a logged-in, isolated CODEX_HOME: --codex-home or AMBER_CODEX_HOME")
    plans = build_plans(rows, scenarios, heldout, a.repeats)
    if a.dry_run:
        sys.stdout.write(json.dumps([{"model": p.row.label, "scenario": p.scenario, "repeat": p.repeat} for p in plans],
                                    indent=1) + "\n")
        return 0
    out = Path(a.out).resolve()
    if out.exists() and any(out.iterdir()):
        ap.error(f"output directory is not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    for k in [k for k in os.environ if k.startswith("AMBER_")]:  # hermetic: only what each run sets is in effect
        os.environ.pop(k)

    run_env = {"AMBER_CLI_LLM_TIMEOUT_S": f"{a.cli_timeout_s:g}", "AMBER_CLI_LLM_CONCURRENCY": str(max(1, a.concurrency)),
               "AMBER_E2E_STATE_TIMEOUT_S": f"{a.state_timeout_s:g}",
               "AMBER_LIVE_SPECIALIST_TIMEOUT_S": f"{a.specialist_timeout_s:g}"}
    git = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=ROOT, check=False).stdout.strip()
    meta = {"command": " ".join(["scripts/live_model_runs.py", *(argv if argv is not None else sys.argv[1:])]),
            "started_at": datetime.now(UTC).isoformat(), "git_sha": git or "?", "price_source": price_source,
            "prices": {r.model: prices[r.model] for r in rows},
            "cli_versions": {"claude": _cli_version("claude"), "codex": _cli_version("codex")},
            "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"),
            "codex_home": a.codex_home, "run_env": run_env,
            "max_usd_imputed": a.max_usd_imputed, "env_vars_dropped": dropped}
    if billed_key:  # the key FILE path is recorded for provenance; the key itself is never an attribute of anything written
        meta.update(billed_key_file=a.billed_key_file, max_usd_billed=a.max_usd_billed, billed_base_url=base_url)
    runner = Runner(out, prices, a.codex_home, a.max_usd_imputed, price_source, run_env, billed_key=billed_key,
                    billed_base_url=base_url, max_usd_billed=a.max_usd_billed if billed_key else None)
    try:
        runner.run_all(plans)
    finally:
        summary = aggregate(runner.runs)
        meta["finished_at"] = datetime.now(UTC).isoformat()
        unpriced = any(r.get("imputed_usd", {}).get("unpriced_models") for r in runner.runs)
        meta["imputed_usd_total"] = None if unpriced else round(runner.imputed_so_far, 8)
        meta["imputed_usd_known_subtotal"] = round(runner.imputed_so_far, 8)
        if billed_key:
            meta["billed_usd_total"] = round(runner.billed_so_far, 8)
            leaked = scrub_tree(out, billed_key)  # nothing should have written the key; if anything did, overwrite it
            meta["key_leak_scan"] = {"files_scanned": sum(1 for p in out.rglob("*") if p.is_file()), "hits": [],
                                     "scrubbed_during_run": sorted({*runner.scrubbed, *leaked})}
        results = json.dumps({"meta": meta, "by_model": summary, "runs": runner.runs}, indent=1, default=str) + "\n"
        markdown = render_md(meta, summary, runner.runs)
        (out / "results.json").write_text(redact(results, billed_key))
        (out / "results.md").write_text(redact(markdown, billed_key))
        if billed_key:  # last word: the output tree, results included, must not contain the key
            if hits := leak_scan(out, billed_key):
                sys.stderr.write(f"KEY LEAK: {len(hits)} output files held the key and were overwritten: {hits}\n")
                scrub_tree(out, billed_key)
                meta["key_leak_scan"]["hits"] = hits
                (out / "results.json").write_text(redact(json.dumps({"meta": meta, "by_model": summary, "runs": runner.runs},
                                                                    indent=1, default=str) + "\n", billed_key))
    sys.stderr.write(f"wrote {out / 'results.json'} and {out / 'results.md'}\n")
    if billed_key and (meta["key_leak_scan"]["hits"] or meta["key_leak_scan"]["scrubbed_during_run"]):
        return 3  # the key reached a file; it was overwritten, but that is a defect to fix before any real run
    return 0 if runner.runs and all(r.get("passed") for r in runner.runs if "skipped" not in r) else 1


if __name__ == "__main__":
    raise SystemExit(main())
