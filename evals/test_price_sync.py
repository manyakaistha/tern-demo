"""Tests for automatic LiteLLM price synchronization and config/pricing.yaml sync CLI.

Uses a local HTTP server serving the trimmed real LiteLLM snapshot fetched on 2026-12-08
(``evals/fixtures/litellm_prices_2026-12-08.json``, 11 models from ``docs/production/USAGE_SOURCES.md``).
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from amber_harness.clock import SimClock
from amber_harness.price_sync import (
    KNOWN_MODELS,
    ModelPrice,
    convert_litellm_entry,
    extract_pricing_models,
    lookup_model_price,
    merge_prices,
    per_token_to_per_million,
    sync_price_catalog,
)
from amber_harness.telemetry import Pricing

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_DATE = "2026-12-08"
FIXTURE_PATH = ROOT / "evals" / "fixtures" / f"litellm_prices_{SNAPSHOT_DATE}.json"
SYNC_SCRIPT = ROOT / "scripts" / "sync_prices.py"

# Expected USD/1M token figures from docs/production/USAGE_SOURCES.md (2026-12-08 snapshot).
EXPECTED_11_MODELS: dict[str, tuple[float, float, float, float | None, float | None]] = {
    # model: (input, output, cache_read, cache_write, cache_write_1h)
    "gpt-6.2-sol": (2.00, 10.00, 0.10, 2.50, None),
    "gpt-6.1-sol": (2.00, 10.00, 0.10, 2.50, None),
    "gpt-6.1-terra": (1.00, 5.00, 0.05, 1.25, None),
    "gpt-6.2-astra": (8.00, 40.00, 0.40, 10.00, None),
    "gpt-6-astra": (10.00, 50.00, 1.00, 12.50, None),
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.125, None),
    "gpt-5.4-mini": (0.75, 4.50, 0.075, None, None),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00, 8.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50, 4.00),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125, 0.20),
    "claude-fable-5-2": (8.00, 40.00, 0.20, 10.00, 16.00),
}


@dataclass
class PriceServerState:
    payload: bytes
    primary_status: int = 200
    fallback_status: int = 200
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)


@contextmanager
def local_price_server(payload: bytes | dict[str, Any]) -> Iterator[tuple[str, str, PriceServerState]]:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    state = PriceServerState(payload=raw)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            headers = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append((self.path, headers))
            if self.path.startswith("/primary"):
                code = state.primary_status
            elif self.path.startswith("/fallback"):
                code = state.fallback_status
            else:
                code = 404
            self.send_response(code)
            if code == 200:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(state.payload)))
                self.end_headers()
                self.wfile.write(state.payload)
            else:
                body = f"error {code}".encode()
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"
    try:
        yield f"{base}/primary", f"{base}/fallback", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_fixture_contains_exact_11_models_with_recorded_date() -> None:
    assert FIXTURE_PATH.is_file(), f"missing fixture {FIXTURE_PATH}"
    assert SNAPSHOT_DATE in FIXTURE_PATH.name
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert set(data.keys()) == set(KNOWN_MODELS) == set(EXPECTED_11_MODELS.keys())
    assert len(data) == 11


def test_conversion_arithmetic_against_real_snapshot(tmp_path: Path) -> None:
    cache_path = tmp_path / "prices_cache.json"
    clock = SimClock("2026-12-08T10:00:00Z")

    with local_price_server(FIXTURE_PATH.read_bytes()) as (primary, fallback, state):
        res = sync_price_catalog(
            cache_path=cache_path,
            primary_url=primary,
            fallback_url=fallback,
            clock=clock,
        )

    assert res.status == "fetched"
    assert res.stale is False
    assert res.fetched_date == "2026-12-08"
    assert len(state.requests) == 1

    models, sources, unpriced = extract_pricing_models(
        res.catalog,
        KNOWN_MODELS,
        fetched_at=res.fetched_at,
    )
    assert unpriced == []
    assert set(models.keys()) == set(EXPECTED_11_MODELS.keys())

    for model_id, (exp_in, exp_out, exp_cr, exp_cw, exp_cw1h) in EXPECTED_11_MODELS.items():
        mp = sources[model_id]
        assert mp.source == "automatic"
        assert mp.fetched_date == "2026-12-08"
        assert mp.input == exp_in, model_id
        assert mp.output == exp_out, model_id
        assert mp.cache_read == exp_cr, model_id
        assert mp.cache_write == exp_cw, model_id
        assert mp.cache_write_1h == exp_cw1h, model_id

        p_dict = models[model_id]
        assert p_dict["input"] == exp_in
        assert p_dict["output"] == exp_out
        assert p_dict["cache_read"] == exp_cr
        if exp_cw is not None:
            assert p_dict["cache_write"] == exp_cw
        else:
            assert "cache_write" not in p_dict
        if exp_cw1h is not None:
            assert p_dict["cache_write_1h"] == exp_cw1h
        else:
            assert "cache_write_1h" not in p_dict

    # Verify exact decimal conversion without binary float noise (e.g. 3e-7 * 1e6 == 0.3).
    assert per_token_to_per_million(3e-7) == 0.3
    assert per_token_to_per_million(1.25e-7) == 0.125

    # Verify Pricing compatibility on real token counts.
    pricing = Pricing(version="litellm-2026-12-08", models=models)
    cost = pricing.cost(
        "claude-sonnet-5-5",
        input_tokens=500_000,
        output_tokens=100_000,
        cache_read_tokens=200_000,
        cache_write_tokens=100_000,
    )
    # 0.5*2 + 0.1*10 + 0.2*0.1 + 0.1*(2*1.25) = 1.0 + 1.0 + 0.02 + 0.25 = 2.27
    assert cost == 2.27
    assert pricing.cost("claude-sonnet-5-5", input_tokens=500_000, output_tokens=100_000,
                        cache_read_tokens=200_000, cache_write_tokens=100_000,
                        cache_write_1h_tokens=40_000) == 2.33
    assert pricing.catalog()["models"]["claude-sonnet-5-5"]["cache_write_1h"] == 4.0


def test_provider_prefixed_lookup_and_unpriced_never_zero() -> None:
    catalog = {
        "openai/custom-gpt": {
            "input_cost_per_token": 1.5e-6,
            "output_cost_per_token": 6.0e-6,
            "cache_read_input_token_cost": 1.5e-7,
        },
        "anthropic/claude-custom": {
            "input_cost_per_token": 3.0e-6,
            "output_cost_per_token": 15.0e-6,
        },
        "groq/openai/gpt-oss-120b": {
            "input_cost_per_token": 3.3e-7,
            "output_cost_per_token": 7.1e-7,
            "cache_read_input_token_cost": 1.65e-7,
        },
        "claude-sonnet-5-5": {
            "input_cost_per_token": 2.0e-6,
            "output_cost_per_token": 1.0e-5,
            "cache_read_input_token_cost": 1.0e-7,
        },
        "missing-output-model": {
            "input_cost_per_token": 1.0e-6,
        },
        "missing-both-model": {
            "litellm_provider": "openai",
        },
        "negative-price-model": {
            "input_cost_per_token": -1.0e-6,
            "output_cost_per_token": 1.0e-6,
        },
    }

    # Provider-prefixed lookups succeed and record matched_key.
    p_openai = lookup_model_price(catalog, "custom-gpt")
    assert p_openai is not None and p_openai.matched_key == "openai/custom-gpt"
    assert (p_openai.input, p_openai.output, p_openai.cache_read) == (1.5, 6.0, 0.15)

    p_anth = lookup_model_price(catalog, "claude-custom")
    assert p_anth is not None and p_anth.matched_key == "anthropic/claude-custom"
    assert p_anth.cache_read is None
    # Pricing dict never sets missing cache_read to 0: falls back to input rate.
    assert p_anth.to_pricing_dict()["cache_read"] == 3.0

    p_groq = lookup_model_price(catalog, "openai/gpt-oss-120b")
    assert p_groq is not None and p_groq.matched_key == "groq/openai/gpt-oss-120b"
    assert (p_groq.input, p_groq.output, p_groq.cache_read) == (0.33, 0.71, 0.165)

    # Prefix-stripped lookup works when caller passes provider/model.
    p_stripped = lookup_model_price(catalog, "anthropic/claude-sonnet-5-5")
    assert p_stripped is not None and p_stripped.matched_key == "claude-sonnet-5-5"

    # Missing or incomplete prices are NEVER treated as 0 -> unpriced.
    assert convert_litellm_entry(catalog["missing-output-model"]) is None
    assert convert_litellm_entry(catalog["missing-both-model"]) is None
    assert convert_litellm_entry(catalog["negative-price-model"]) is None

    models, sources, unpriced = extract_pricing_models(
        catalog,
        ["custom-gpt", "missing-output-model", "missing-both-model", "totally-unknown"],
    )
    assert list(models.keys()) == ["custom-gpt"]
    assert list(sources.keys()) == ["custom-gpt"]
    assert unpriced == ["missing-output-model", "missing-both-model", "totally-unknown"]

    pricing = Pricing(version="test", models=models)
    with pytest.raises(KeyError):
        pricing.cost("totally-unknown", input_tokens=100, output_tokens=50)
    with pytest.raises(KeyError):
        pricing.cost("missing-output-model", input_tokens=100, output_tokens=50)


def test_cache_freshness_no_refetch_within_a_day(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    clock = SimClock("2026-12-08T08:00:00Z")

    with local_price_server(FIXTURE_PATH.read_bytes()) as (primary, fallback, state):
        first = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert first.status == "fetched"
        assert len(state.requests) == 1
        first_ts = first.fetched_at

        # 12 hours later: still fresh, zero HTTP requests.
        clock.advance(hours=12)
        second = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert second.status == "cached"
        assert second.stale is False
        assert second.error is None
        assert second.fetched_at == first_ts
        assert len(state.requests) == 1

        # 23 hours 59 minutes total: still within 1 day, zero HTTP requests.
        clock.advance(hours=11, minutes=59)
        third = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert third.status == "cached"
        assert len(state.requests) == 1

        # Cross the 24-hour boundary: refetches once and updates fetched_at.
        clock.advance(minutes=2)
        fourth = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert fourth.status == "fetched"
        assert fourth.fetched_at != first_ts
        assert fourth.fetched_date == "2026-12-09"
        assert len(state.requests) == 2


def test_fallback_url_on_primary_500_and_cache_fallback_when_all_500(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    clock = SimClock("2026-12-08T09:00:00Z")

    with local_price_server(FIXTURE_PATH.read_bytes()) as (primary, fallback, state):
        # 1. Primary returns 500 -> falls back to GitHub contents API with raw Accept header.
        state.primary_status = 500
        state.fallback_status = 200
        res1 = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert res1.status == "fetched"
        assert res1.source_url == fallback
        assert len(state.requests) == 2
        assert state.requests[0][0] == "/primary"
        assert state.requests[1][0] == "/fallback"
        assert state.requests[1][1].get("accept") == "application/vnd.github.raw+json"
        cached_bytes_before = cache_path.read_bytes()

        # 2. Advance past 1 day and fail BOTH endpoints with HTTP 500 -> keeps cache and reports "cached".
        clock.advance(hours=25)
        state.primary_status = 500
        state.fallback_status = 500
        res2 = sync_price_catalog(cache_path=cache_path, primary_url=primary, fallback_url=fallback, clock=clock)
        assert res2.status == "cached"
        assert res2.stale is True
        assert res2.error is not None and "500" in res2.error
        assert res2.fetched_at == res1.fetched_at
        assert set(res2.catalog.keys()) == set(EXPECTED_11_MODELS.keys())
        assert cache_path.read_bytes() == cached_bytes_before

        # 3. With no prior cache and both endpoints returning HTTP 500 -> reports "failed" cleanly.
        empty_cache = tmp_path / "no_prior_cache.json"
        res3 = sync_price_catalog(cache_path=empty_cache, primary_url=primary, fallback_url=fallback, clock=clock)
        assert res3.status == "failed"
        assert res3.ok is False
        assert res3.catalog == {}
        assert res3.error is not None and "500" in res3.error


def test_override_precedence_over_file_and_automatic() -> None:
    catalog = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    file_models = {
        "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10},
        "claude-opus-5-5": {"input": 4.50, "output": 22.00, "cache_read": 0.25},  # differs from auto to prove file wins
    }
    overrides = {
        "claude-sonnet-5-5": {
            "input": 1.80,
            "output": 9.00,
            "cache_read": 0.09,
            "cache_write": 2.25,
            "source_note": "enterprise contract",
        }
    }

    resolved = merge_prices(
        model_ids=["claude-sonnet-5-5", "claude-opus-5-5", "gpt-6.2-sol", "sonnet-alias", "unpriced-model"],
        overrides=overrides,
        file_models=file_models,
        automatic_catalog=catalog,
        fetched_at="2026-12-08T10:00:00.000000Z",
        file_version="anthropic-2026-11-03",
        mappings={"sonnet-alias": "claude-sonnet-5-5"},
    )

    # Override beats file and automatic.
    assert resolved.sources["claude-sonnet-5-5"].source == "override"
    assert resolved.models["claude-sonnet-5-5"]["input"] == 1.80
    assert resolved.models["claude-sonnet-5-5"]["cache_write"] == 2.25
    assert resolved.sources["claude-sonnet-5-5"].source_note == "enterprise contract"

    # File beats automatic.
    assert resolved.sources["claude-opus-5-5"].source == "file"
    assert resolved.models["claude-opus-5-5"]["input"] == 4.50
    assert resolved.models["claude-opus-5-5"]["output"] == 22.00

    # Automatic fills models absent from overrides and file, recording fetched_at date.
    assert resolved.sources["gpt-6.2-sol"].source == "automatic"
    assert resolved.sources["gpt-6.2-sol"].fetched_date == "2026-12-08"
    assert resolved.sources["gpt-6.2-sol"].fetched_at == "2026-12-08T10:00:00.000000Z"
    assert resolved.models["gpt-6.2-sol"] == {
        "input": 2.0,
        "output": 10.0,
        "cache_read": 0.1,
        "cache_write": 2.5,
    }

    # Alias resolves through override precedence.
    assert resolved.sources["sonnet-alias"].source == "override"
    assert resolved.models["sonnet-alias"]["input"] == 1.80

    # Unpriced model is never coerced to 0.
    assert "unpriced-model" not in resolved.models
    assert resolved.unpriced == ["unpriced-model"]

    # Pricing version tracks override count.
    assert resolved.pricing_version == "anthropic-2026-11-03+overrides-2"

    # Negative overrides are rejected.
    with pytest.raises(ValueError):
        merge_prices(
            model_ids=["claude-sonnet-5-5"],
            overrides={"claude-sonnet-5-5": {"input": -1.0, "output": 10.0, "cache_read": 0.1}},
        )


def test_sync_prices_cli_table_and_write_preserves_comments_and_structure(tmp_path: Path) -> None:
    pricing_copy = tmp_path / "pricing.yaml"
    original_text = (
        "# $/MTok list prices used to compute telemetry_spans.cost_usd (versioned; recorded as pricing_version).\n"
        "# Source: blueprint section 10 / tools/estimate_cost.py (claude-api skill cache, 2026-11-03).\n"
        "pricing_version: anthropic-2026-11-03\n"
        "cache_write_multiplier: 1.25\n"
        "models:\n"
        "  claude-opus-5-5:   {input: 4.00, output: 20.00, cache_read: 0.20}\n"
        "  claude-sonnet-5-5: {input: 2.00, output: 10.00, cache_read: 0.10}\n"
        "  claude-haiku-5-5:  {input: 0.10, output: 0.50,  cache_read: 0.01}\n"
        "  # Groq test provider. ASSUMPTION: unverified list price, not used for any reported T-17 number.\n"
        "  openai/gpt-oss-120b: {input: 0.15, output: 0.60, cache_read: 0.075}\n"
        "  # Codex CLI default model (subscription provider codex_cli; cost is IMPUTED at these list prices, never billed).\n"
        "  gpt-5.4-mini: {input: 0.75, output: 4.50, cache_read: 0.075}\n"
    )
    pricing_copy.write_text(original_text, encoding="utf-8")
    cache_path = tmp_path / "cli_cache.json"

    with local_price_server(FIXTURE_PATH.read_bytes()) as (primary, fallback, _state):
        # 1. Dry-run prints comparison table and leaves file untouched.
        dry = subprocess.run(
            [
                sys.executable,
                str(SYNC_SCRIPT),
                "--pricing-file",
                str(pricing_copy),
                "--cache",
                str(cache_path),
                "--url",
                primary,
                "--fallback-url",
                fallback,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "claude-sonnet-5-5" in dry.stdout
        assert "gpt-5.4-mini" in dry.stdout
        assert "match (+cw 2.50)" in dry.stdout
        assert pricing_copy.read_text(encoding="utf-8") == original_text

        # 2. --write updates pricing.yaml while keeping comments, dated version, and selective cache_write.
        wr = subprocess.run(
            [
                sys.executable,
                str(SYNC_SCRIPT),
                "--pricing-file",
                str(pricing_copy),
                "--cache",
                str(cache_path),
                "--url",
                primary,
                "--fallback-url",
                fallback,
                "--write",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Updated" in wr.stdout

    updated_text = pricing_copy.read_text(encoding="utf-8")
    # Comments and multiplier preserved verbatim.
    assert "# $/MTok list prices used to compute telemetry_spans.cost_usd" in updated_text
    assert "# Groq test provider. ASSUMPTION:" in updated_text
    assert "# Codex CLI default model" in updated_text
    assert "cache_write_multiplier: 1.25" in updated_text

    parsed = yaml.safe_load(updated_text)
    assert parsed["pricing_version"].startswith("litellm-")
    assert len(parsed["pricing_version"]) == len("litellm-YYYY-MM-DD")

    # Claude entries get cache_write; gpt-5.4-mini does NOT (not provided in LiteLLM).
    assert parsed["models"]["claude-opus-5-5"] == {
        "input": 4.0,
        "output": 20.0,
        "cache_read": 0.2,
        "cache_write": 5.0,
    }
    assert parsed["models"]["claude-sonnet-5-5"] == {
        "input": 2.0,
        "output": 10.0,
        "cache_read": 0.1,
        "cache_write": 2.5,
    }
    assert parsed["models"]["claude-haiku-5-5"] == {
        "input": 0.1,
        "output": 0.5,
        "cache_read": 0.01,
        "cache_write": 0.125,
    }
    assert parsed["models"]["gpt-5.4-mini"] == {
        "input": 0.75,
        "output": 4.5,
        "cache_read": 0.075,
    }
    assert "cache_write" not in parsed["models"]["gpt-5.4-mini"]
    # openai/gpt-oss-120b wasn't in the 11-model fixture, so its existing line stays intact (never zeroed).
    assert parsed["models"]["openai/gpt-oss-120b"] == {
        "input": 0.15,
        "output": 0.6,
        "cache_read": 0.075,
    }

    # Resulting file loads cleanly into amber_harness.telemetry.Pricing.
    loaded = Pricing.load(pricing_copy)
    assert loaded.version == parsed["pricing_version"]
    assert loaded.cost("claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=0) == 2.0
