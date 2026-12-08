"""Automatic model price synchronization from the LiteLLM model price list.

Fetches the LiteLLM ``model_prices_and_context_window.json`` catalog (with fallback to the
GitHub contents API), validates and caches it to disk, refreshes at most once per day, and
falls back to the cached copy on failure rather than failing.

Converts per-token USD prices to Amber's USD-per-1M-tokens format and merges sources with
strict precedence:

    owner overrides  >  config/pricing.yaml (file)  >  automatic (LiteLLM)

Missing prices are never coerced to 0: models without valid input and output prices remain
unpriced.
"""
from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from amber_harness.clock import Clock, SystemClock, iso, parse_iso
from amber_harness.telemetry import Pricing

PRIMARY_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
FALLBACK_URL = (
    "https://api.github.com/repos/BerriAI/litellm/contents/model_prices_and_context_window.json?ref=main"
)
FALLBACK_HEADERS: dict[str, str] = {"Accept": "application/vnd.github.raw+json"}
USER_AGENT = "amber-price-sync"

AUTO_PRICES_ENV = "AMBER_AUTO_PRICES"
_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
_PROVIDER_PREFIX_ALIASES: dict[str, str] = {
    "claude_code": "anthropic",
    "codex_cli": "openai",
}

DEFAULT_REFRESH_INTERVAL = timedelta(days=1)
DEFAULT_TIMEOUT_SECONDS = 20.0
CACHE_SCHEMA_VERSION = 1
TOKENS_PER_MILLION = Decimal("1000000")

DEFAULT_PROVIDER_PREFIXES: tuple[str, ...] = (
    "openai",
    "anthropic",
    "groq",
    "google",
    "gemini",
)

# Models tracked alongside config/pricing.yaml (matches docs/production/USAGE_SOURCES.md).
KNOWN_MODELS: tuple[str, ...] = (
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6.2-astra",
    "gpt-6-astra",
    "gpt-6-luna",
    "gpt-5.4-mini",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
)


def default_cache_path() -> Path:
    """Default on-disk cache path for the LiteLLM price catalog."""
    override = os.environ.get("AMBER_PRICE_CACHE_PATH")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "amber" / "litellm_model_prices.json"


def auto_prices_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether automatic cached LiteLLM price lookup is enabled (disable with ``AMBER_AUTO_PRICES=0``)."""
    env = os.environ if environ is None else environ
    raw = env.get(AUTO_PRICES_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def normalize_provider_hint(provider: str | None) -> str | None:
    """Map subscription CLI provider names onto their LiteLLM vendor prefix."""
    if not provider:
        return None
    norm = provider.strip().lower().replace("-", "_")
    return _PROVIDER_PREFIX_ALIASES.get(norm, norm) or None


class AutoPriceCatalog:
    """Offline-safe, non-blocking holder for the cached LiteLLM price catalog.

    Loads from disk at startup (or skips cleanly when absent/disabled) and reloads at most
    once per ``refresh_interval`` (default 1 day). Never blocks on the network.
    """

    def __init__(
        self,
        *,
        cache_path: str | Path | None = None,
        enabled: bool | None = None,
        refresh_interval: timedelta = DEFAULT_REFRESH_INTERVAL,
        clock: Clock | None = None,
    ) -> None:
        self.enabled = auto_prices_enabled() if enabled is None else bool(enabled)
        self.cache_path = Path(cache_path) if cache_path is not None else default_cache_path()
        self.refresh_interval = refresh_interval
        self.clock = clock or SystemClock()
        self._catalog: dict[str, dict[str, Any]] = {}
        self._fetched_at: str | None = None
        self._last_checked: datetime | None = None
        self.load()

    def load(self) -> SyncResult | None:
        """Synchronously load the cached catalog from disk without touching the network."""
        self._last_checked = self.clock.now()
        if not self.enabled:
            self._catalog = {}
            self._fetched_at = None
            return None
        res = load_cached_catalog(self.cache_path)
        if res is not None and res.ok:
            self._catalog = res.catalog
            self._fetched_at = res.fetched_at
            return res
        self._catalog = {}
        self._fetched_at = None
        return None

    def maybe_reload(self) -> bool:
        """Reload from disk if at least ``refresh_interval`` has passed since the last check."""
        if not self.enabled:
            return False
        now = self.clock.now()
        if self._last_checked is not None and (now - self._last_checked) < self.refresh_interval:
            return False
        self.load()
        return True

    @property
    def catalog(self) -> dict[str, dict[str, Any]]:
        self.maybe_reload()
        return self._catalog

    @property
    def fetched_at(self) -> str | None:
        self.maybe_reload()
        return self._fetched_at

    @property
    def fetched_date(self) -> str | None:
        return _date_part(self.fetched_at)

    def lookup(self, model_id: str, *, provider: str | None = None) -> ModelPrice | None:
        self.maybe_reload()
        if not self._catalog:
            return None
        return lookup_model_price(
            self._catalog,
            model_id,
            provider=normalize_provider_hint(provider),
            fetched_at=self._fetched_at,
        )


def _date_part(ts: str | None) -> str | None:
    if not ts:
        return None
    return ts[:10] if len(ts) >= 10 else ts


def _parse_non_negative_decimal(value: Any) -> Decimal | None:
    """Parse a finite, non-negative numeric value as Decimal, or return None if absent/invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            return None
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            return None
        return d if d >= 0 else None
    if isinstance(value, Decimal):
        return value if value.is_finite() and value >= 0 else None
    return None


def per_token_to_per_million(value: Any) -> float | None:
    """Convert a USD-per-token value to USD-per-1M-tokens without binary float noise.

    Returns ``None`` if ``value`` is missing, ``None``, non-numeric, non-finite, or negative.
    Never converts a missing price to 0.
    """
    d = _parse_non_negative_decimal(value)
    if d is None:
        return None
    scaled = d * TOKENS_PER_MILLION
    return float(scaled)


def _parse_per_million(value: Any, *, field_name: str, strict: bool) -> float | None:
    """Parse an already per-1M USD price value."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        if strict:
            raise ValueError(f"invalid numeric price for {field_name}: {value!r}")
        return None
    f = float(value)
    if not math.isfinite(f):
        if strict:
            raise ValueError(f"non-finite price for {field_name}: {value!r}")
        return None
    if f < 0:
        if strict:
            raise ValueError(f"negative price for {field_name}: {value!r}")
        return None
    return f


@dataclass(frozen=True)
class SyncResult:
    """Outcome of synchronizing the LiteLLM price catalog."""

    status: str  # "fetched" | "cached" | "failed"
    catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    fetched_at: str | None = None
    source_url: str | None = None
    stale: bool = False
    error: str | None = None
    cache_path: Path | None = None

    @property
    def fetched_date(self) -> str | None:
        return _date_part(self.fetched_at)

    @property
    def ok(self) -> bool:
        return self.status in ("fetched", "cached") and bool(self.catalog)


@dataclass(frozen=True)
class ModelPrice:
    """Per-1M-token USD prices for a single model plus provenance metadata."""

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None
    cache_write_1h: float | None = None
    source: str = "automatic"  # "override" | "file" | "automatic"
    fetched_at: str | None = None
    fetched_date: str | None = None
    matched_key: str | None = None
    source_note: str | None = None

    def __post_init__(self) -> None:
        if self.fetched_date is None and self.fetched_at is not None:
            object.__setattr__(self, "fetched_date", _date_part(self.fetched_at))

    def to_pricing_dict(self) -> dict[str, float]:
        """Return a dict compatible with ``amber_harness.telemetry.Pricing.models``.

        ``Pricing.cost`` indexes ``cache_read`` directly. When a model has no published
        cache-read discount, cached input is priced at the uncached ``input`` rate (zero
        cache savings) rather than 0.
        """
        out: dict[str, float] = {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read if self.cache_read is not None else self.input,
        }
        if self.cache_write is not None:
            out["cache_write"] = self.cache_write
        if self.cache_write_1h is not None:
            out["cache_write_1h"] = self.cache_write_1h
        return out

    def to_api_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict aligned with ``GET /v1/usage/prices``."""
        out: dict[str, Any] = {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "source": self.source,
        }
        if self.cache_write_1h is not None:
            out["cache_write_1h"] = self.cache_write_1h
        if self.fetched_at is not None:
            out["fetched_at"] = self.fetched_at
        if self.fetched_date is not None:
            out["fetched_date"] = self.fetched_date
        if self.matched_key is not None:
            out["matched_key"] = self.matched_key
        if self.source_note is not None:
            out["source_note"] = self.source_note
        return out


@dataclass
class ResolvedPrices:
    """Merged model prices across override, file, and automatic layers."""

    models: dict[str, dict[str, float]]
    sources: dict[str, ModelPrice]
    unpriced: list[str]
    fetched_at: str | None = None
    pricing_version: str = "unversioned"
    cache_write_multiplier: float = 1.25

    @property
    def fetched_date(self) -> str | None:
        return _date_part(self.fetched_at)

    def to_pricing(self) -> Pricing:
        """Build an ``amber_harness.telemetry.Pricing`` instance from resolved priced models."""
        return Pricing(
            version=self.pricing_version,
            models={k: dict(v) for k, v in self.models.items()},
            cache_write_multiplier=self.cache_write_multiplier,
        )


def validate_catalog(payload: Any) -> dict[str, dict[str, Any]]:
    """Validate a decoded LiteLLM model price catalog payload.

    Accepts a JSON object mapping model keys to metadata dicts, requiring at least one entry
    with a valid numeric ``input_cost_per_token`` or ``output_cost_per_token``.
    """
    if not isinstance(payload, dict) or not payload:
        raise ValueError("price catalog payload must be a non-empty JSON object")
    cleaned: dict[str, dict[str, Any]] = {}
    priced_entries = 0
    for key, val in payload.items():
        if not isinstance(key, str) or not isinstance(val, dict):
            continue
        cleaned[key] = val
        if (
            _parse_non_negative_decimal(val.get("input_cost_per_token")) is not None
            or _parse_non_negative_decimal(val.get("output_cost_per_token")) is not None
        ):
            priced_entries += 1
    if priced_entries == 0:
        raise ValueError("price catalog contains no valid priced model entries")
    return cleaned


def load_cached_catalog(cache_path: str | Path) -> SyncResult | None:
    """Load and validate an existing on-disk catalog cache, or return ``None`` if absent/corrupt."""
    path = Path(cache_path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    fetched_at = raw.get("fetched_at")
    if not isinstance(fetched_at, str) or not fetched_at:
        return None
    try:
        parse_iso(fetched_at)
        catalog = validate_catalog(raw.get("catalog"))
    except ValueError:
        return None
    source_url = raw.get("source_url") if isinstance(raw.get("source_url"), str) else None
    return SyncResult(
        status="cached",
        catalog=catalog,
        fetched_at=fetched_at,
        source_url=source_url,
        stale=False,
        error=None,
        cache_path=path,
    )


def save_cached_catalog(
    cache_path: str | Path,
    catalog: Mapping[str, Mapping[str, Any]],
    *,
    fetched_at: str,
    source_url: str,
) -> Path:
    """Atomically persist the fetched catalog and metadata to disk."""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    envelope = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "fetched_at": fetched_at,
        "source_url": source_url,
        "catalog": catalog,
    }
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(envelope, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _fetch_catalog_url(url: str, *, headers: Mapping[str, str] | None, timeout: float) -> dict[str, dict[str, Any]]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", resp.headers, None)
        body = resp.read().decode("utf-8")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise ValueError(f"invalid JSON from {url}: {exc}") from exc
    return validate_catalog(payload)


def sync_price_catalog(
    *,
    cache_path: str | Path | None = None,
    primary_url: str = PRIMARY_URL,
    fallback_url: str | None = FALLBACK_URL,
    refresh_interval: timedelta = DEFAULT_REFRESH_INTERVAL,
    force: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    clock: Clock | None = None,
) -> SyncResult:
    """Fetch, validate, and cache the LiteLLM price list with daily refresh and cache fallback.

    - If a valid cached copy exists and is younger than ``refresh_interval`` (and ``force`` is
      False), returns ``status="cached"`` without performing any network request.
    - Otherwise fetches ``primary_url`` and, on failure, falls back to ``fallback_url`` with
      ``Accept: application/vnd.github.raw+json``.
    - If all network attempts fail and a cached copy exists, keeps the cached copy untouched
      and returns ``status="cached"`` with ``stale=True`` and ``error`` set.
    - If all network attempts fail and no cached copy exists, returns ``status="failed"``.
    """
    clk = clock or SystemClock()
    now = clk.now()
    path = Path(cache_path) if cache_path is not None else default_cache_path()
    cached = load_cached_catalog(path)

    if cached is not None and not force and cached.fetched_at is not None:
        age = now - parse_iso(cached.fetched_at)
        if age < refresh_interval:
            return cached

    attempts: list[tuple[str, Mapping[str, str] | None]] = [(primary_url, None)]
    if fallback_url:
        attempts.append((fallback_url, FALLBACK_HEADERS))

    errors: list[str] = []
    for url, headers in attempts:
        try:
            catalog = _fetch_catalog_url(url, headers=headers, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — network/HTTP/JSON/validation errors fall back cleanly
            errors.append(f"{url}: {type(exc).__name__}: {exc}")
            continue
        fetched_at = iso(now)
        save_cached_catalog(path, catalog, fetched_at=fetched_at, source_url=url)
        return SyncResult(
            status="fetched",
            catalog=catalog,
            fetched_at=fetched_at,
            source_url=url,
            stale=False,
            error="; ".join(errors) if errors else None,
            cache_path=path,
        )

    err_msg = "; ".join(errors) if errors else "no price catalog URLs configured"
    if cached is not None:
        return SyncResult(
            status="cached",
            catalog=cached.catalog,
            fetched_at=cached.fetched_at,
            source_url=cached.source_url,
            stale=True,
            error=err_msg,
            cache_path=path,
        )
    return SyncResult(
        status="failed",
        catalog={},
        fetched_at=None,
        source_url=None,
        stale=False,
        error=err_msg,
        cache_path=path,
    )


def convert_litellm_entry(
    entry: Mapping[str, Any],
    *,
    fetched_at: str | None = None,
    matched_key: str | None = None,
) -> ModelPrice | None:
    """Convert one LiteLLM catalog entry from USD/token to Amber's USD/1M tokens.

    Returns ``None`` (unpriced) if ``input_cost_per_token`` or ``output_cost_per_token`` is
    missing or invalid. Optional cache fields are omitted (``None``) when absent, never 0.
    """
    if not isinstance(entry, Mapping):
        return None
    input_pm = per_token_to_per_million(entry.get("input_cost_per_token"))
    output_pm = per_token_to_per_million(entry.get("output_cost_per_token"))
    if input_pm is None or output_pm is None:
        return None
    cache_read_pm = per_token_to_per_million(entry.get("cache_read_input_token_cost"))
    cache_write_pm = per_token_to_per_million(entry.get("cache_creation_input_token_cost"))
    cache_write_1h_pm = per_token_to_per_million(entry.get("cache_creation_input_token_cost_above_1hr"))
    fdate = _date_part(fetched_at)
    note_parts = ["litellm"]
    if matched_key:
        note_parts.append(matched_key)
    if fdate:
        note_parts.append(fdate)
    return ModelPrice(
        input=input_pm,
        output=output_pm,
        cache_read=cache_read_pm,
        cache_write=cache_write_pm,
        cache_write_1h=cache_write_1h_pm,
        source="automatic",
        fetched_at=fetched_at,
        fetched_date=fdate,
        matched_key=matched_key,
        source_note=", ".join(note_parts),
    )


def _ordered_prefixes(model_id: str, provider: str | None, prefixes: Sequence[str]) -> list[str]:
    ordered: list[str] = []
    if provider:
        ordered.append(provider)
    lower = model_id.lower()
    if lower.startswith("claude") and "anthropic" in prefixes:
        ordered.append("anthropic")
    elif (lower.startswith("gpt") or lower.startswith(("o1", "o3", "o4", "chatgpt"))) and "openai" in prefixes:
        ordered.append("openai")
    for p in prefixes:
        if p not in ordered:
            ordered.append(p)
    return ordered


def _candidate_keys(model_id: str, *, provider: str | None, prefixes: Sequence[str]) -> list[str]:
    candidates: list[str] = []

    def add(k: str) -> None:
        if k and k not in candidates:
            candidates.append(k)

    add(model_id)
    for prefix in _ordered_prefixes(model_id, provider, prefixes):
        if not model_id.startswith(f"{prefix}/"):
            add(f"{prefix}/{model_id}")
    if "/" in model_id:
        prefix, tail = model_id.split("/", 1)
        known = set(prefixes) | ({provider} if provider else set())
        if prefix in known:
            add(tail)
    return candidates


def lookup_model_price(
    catalog: Mapping[str, Any],
    model_id: str,
    *,
    provider: str | None = None,
    prefixes: Sequence[str] = DEFAULT_PROVIDER_PREFIXES,
    fetched_at: str | None = None,
) -> ModelPrice | None:
    """Look up a single model in a LiteLLM catalog, trying exact and provider-prefixed keys.

    Returns ``None`` if no matching key has valid input and output prices.
    """
    if not catalog or not model_id:
        return None
    for key in _candidate_keys(model_id, provider=provider, prefixes=prefixes):
        raw = catalog.get(key)
        if raw is None:
            continue
        price = convert_litellm_entry(raw, fetched_at=fetched_at, matched_key=key)
        if price is not None:
            return price
    return None


def extract_pricing_models(
    catalog: Mapping[str, Any],
    model_ids: Iterable[str],
    *,
    fetched_at: str | None = None,
    providers: Mapping[str, str] | None = None,
    prefixes: Sequence[str] = DEFAULT_PROVIDER_PREFIXES,
) -> tuple[dict[str, dict[str, float]], dict[str, ModelPrice], list[str]]:
    """Build a ``Pricing``-compatible models dict for a requested set of model IDs.

    Returns ``(models_dict, sources_dict, unpriced_ids)``. Unpriced models are omitted from
    ``models_dict`` and listed in ``unpriced_ids`` (never defaulted to 0).
    """
    models: dict[str, dict[str, float]] = {}
    sources: dict[str, ModelPrice] = {}
    unpriced: list[str] = []
    seen: set[str] = set()
    for mid in model_ids:
        if mid in seen:
            continue
        seen.add(mid)
        prov = providers.get(mid) if providers else None
        mp = lookup_model_price(catalog, mid, provider=prov, prefixes=prefixes, fetched_at=fetched_at)
        if mp is None:
            unpriced.append(mid)
        else:
            models[mid] = mp.to_pricing_dict()
            sources[mid] = mp
    return models, sources, unpriced


def load_file_pricing(path: str | Path) -> tuple[str, dict[str, dict[str, float]], float]:
    """Load ``(pricing_version, models, cache_write_multiplier)`` from a YAML pricing file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    version = str(data.get("pricing_version") or "file")
    models = data.get("models") or {}
    mult = float(data.get("cache_write_multiplier", 1.25))
    return version, models, mult


def _coerce_model_price(
    entry: Mapping[str, Any] | ModelPrice,
    *,
    source: str,
    fetched_at: str | None = None,
    source_note: str | None = None,
    strict: bool = False,
) -> ModelPrice | None:
    if isinstance(entry, ModelPrice):
        return ModelPrice(
            input=entry.input,
            output=entry.output,
            cache_read=entry.cache_read,
            cache_write=entry.cache_write,
            cache_write_1h=entry.cache_write_1h,
            source=source,
            fetched_at=entry.fetched_at if entry.fetched_at is not None else fetched_at,
            fetched_date=entry.fetched_date if entry.fetched_date is not None else _date_part(fetched_at),
            matched_key=entry.matched_key,
            source_note=entry.source_note if entry.source_note is not None else source_note,
        )
    if not isinstance(entry, Mapping):
        if strict:
            raise ValueError(f"price entry must be a mapping, got {type(entry).__name__}")
        return None
    inp = _parse_per_million(entry.get("input"), field_name="input", strict=strict)
    out = _parse_per_million(entry.get("output"), field_name="output", strict=strict)
    if inp is None or out is None:
        if strict:
            raise ValueError("price entry requires numeric 'input' and 'output' prices")
        return None
    cr = _parse_per_million(entry.get("cache_read"), field_name="cache_read", strict=strict)
    cw = _parse_per_million(entry.get("cache_write"), field_name="cache_write", strict=strict)
    cw1h = _parse_per_million(entry.get("cache_write_1h"), field_name="cache_write_1h", strict=strict)
    entry_ts = entry.get("fetched_at") or entry.get("updated_at") or fetched_at
    entry_ts_str = str(entry_ts) if isinstance(entry_ts, str) and entry_ts else None
    entry_note = entry.get("source_note")
    note = str(entry_note) if isinstance(entry_note, str) and entry_note else source_note
    return ModelPrice(
        input=inp,
        output=out,
        cache_read=cr,
        cache_write=cw,
        cache_write_1h=cw1h,
        source=source,
        fetched_at=entry_ts_str,
        fetched_date=_date_part(entry_ts_str),
        matched_key=entry.get("matched_key") if isinstance(entry.get("matched_key"), str) else None,
        source_note=note,
    )


def _resolve_alias(model_id: str, mappings: Mapping[str, str] | None) -> str:
    if not mappings:
        return model_id
    cur = model_id
    visited: set[str] = set()
    while cur in mappings and cur not in visited:
        visited.add(cur)
        cur = mappings[cur]
    return cur


def merge_prices(
    *,
    model_ids: Iterable[str] | None = None,
    overrides: Mapping[str, Mapping[str, Any] | ModelPrice] | None = None,
    file_models: Mapping[str, Mapping[str, Any] | ModelPrice] | None = None,
    automatic_catalog: Mapping[str, Any] | None = None,
    automatic_models: Mapping[str, Mapping[str, Any] | ModelPrice] | None = None,
    fetched_at: str | None = None,
    file_version: str | None = None,
    file_path: str | Path | None = None,
    cache_write_multiplier: float = 1.25,
    mappings: Mapping[str, str] | None = None,
    providers: Mapping[str, str] | None = None,
    prefixes: Sequence[str] = DEFAULT_PROVIDER_PREFIXES,
) -> ResolvedPrices:
    """Merge model prices with precedence: ``override`` > ``file`` > ``automatic``.

    - ``overrides``: store-persisted owner overrides (per ``USAGE_API.md``). Negative or
      malformed override prices raise ``ValueError``.
    - ``file_models`` / ``file_path``: prices from ``config/pricing.yaml``.
    - ``automatic_catalog`` / ``automatic_models``: LiteLLM automatic catalog (or pre-converted
      models dict) along with ``fetched_at``.
    - Models missing a valid price in every layer are omitted from ``models`` and recorded in
      ``unpriced`` (never priced at 0).
    """
    loaded_file_models: Mapping[str, Mapping[str, Any] | ModelPrice] = file_models or {}
    loaded_version = file_version
    loaded_mult = cache_write_multiplier
    if file_path is not None and file_models is None:
        loaded_version, loaded_file_models, loaded_mult = load_file_pricing(file_path)

    overrides_map = overrides or {}
    auto_models_map = automatic_models or {}
    auto_catalog = automatic_catalog or {}

    target_ids: list[str] = []
    seen: set[str] = set()
    if model_ids is not None:
        for mid in model_ids:
            if mid not in seen:
                seen.add(mid)
                target_ids.append(mid)
    else:
        for source_map in (loaded_file_models, overrides_map, auto_models_map):
            for mid in source_map:
                if mid not in seen:
                    seen.add(mid)
                    target_ids.append(mid)
        if mappings:
            for alias in mappings:
                if alias not in seen:
                    seen.add(alias)
                    target_ids.append(alias)

    models: dict[str, dict[str, float]] = {}
    sources: dict[str, ModelPrice] = {}
    unpriced: list[str] = []
    override_count = 0

    for mid in target_ids:
        resolved_id = _resolve_alias(mid, mappings)
        lookup_ids = [mid] if resolved_id == mid else [mid, resolved_id]
        chosen: ModelPrice | None = None

        # 1. Owner overrides (highest precedence).
        for lid in lookup_ids:
            if lid in overrides_map:
                chosen = _coerce_model_price(
                    overrides_map[lid],
                    source="override",
                    strict=True,
                )
                override_count += 1
                break

        # 2. Local pricing file (config/pricing.yaml).
        if chosen is None:
            for lid in lookup_ids:
                if lid in loaded_file_models:
                    chosen = _coerce_model_price(
                        loaded_file_models[lid],
                        source="file",
                        source_note=loaded_version or "config/pricing.yaml",
                        strict=False,
                    )
                    if chosen is not None:
                        break

        # 3. Automatic LiteLLM catalog (lowest precedence).
        if chosen is None:
            for lid in lookup_ids:
                if lid in auto_models_map:
                    chosen = _coerce_model_price(
                        auto_models_map[lid],
                        source="automatic",
                        fetched_at=fetched_at,
                        strict=False,
                    )
                    if chosen is not None:
                        break
                if auto_catalog:
                    prov = providers.get(lid) if providers else None
                    chosen = lookup_model_price(
                        auto_catalog,
                        lid,
                        provider=prov,
                        prefixes=prefixes,
                        fetched_at=fetched_at,
                    )
                    if chosen is not None:
                        break

        if chosen is None:
            unpriced.append(mid)
        else:
            models[mid] = chosen.to_pricing_dict()
            sources[mid] = chosen

    base_version = loaded_version
    if not base_version:
        fdate = _date_part(fetched_at)
        base_version = f"litellm-{fdate}" if fdate else "automatic"
    pricing_version = f"{base_version}+overrides-{override_count}" if override_count else base_version

    return ResolvedPrices(
        models=models,
        sources=sources,
        unpriced=unpriced,
        fetched_at=fetched_at,
        pricing_version=pricing_version,
        cache_write_multiplier=loaded_mult,
    )
