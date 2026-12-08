"""LLM access for the specialists: pricing, usage accounting, replay cache and the live Claude client.

* ``StructuredLLM`` is the only thing extractors depend on, so tests inject a fake and nothing is ever mocked
  at the SDK level.
* The replay cache is keyed by ``sha256(model, system, messages, schema)``. A miss with no API key raises the
  typed ``ReplayCacheMiss`` (envelope code ``UPSTREAM_ERROR``): the code NEVER fabricates a response. Responses
  are written to the cache only by a live run with ``AMBER_LLM_RECORD=1``.
* Live model: Claude Sonnet 5.5 (``claude-sonnet-5-5``), JSON-schema structured output
  (``output_config.format``). No forced ``tool_choice`` (400 on this model) and no Citations API (cannot be
  combined with structured output): citations are block ids the model returns and Python re-verifies.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import yaml
from amber_connectors_sdk.tools import ToolFailure

MODEL = "claude-sonnet-5-5"
SUBSCRIPTION_COST_LABEL = "SUBSCRIPTION (imputed at list API price)"


class LlmUnavailable(ToolFailure):
    def __init__(self, message: str, retryable: bool = False, *, usage: LlmUsage | None = None):
        super().__init__("UPSTREAM_ERROR", message, retryable)
        self.usage = usage


class LlmRateLimited(LlmUnavailable):
    """A subscription usage limit was hit (``claude_code`` / ``codex_cli``). Distinct and always retryable: the
    engine must park the node until ``reset_at`` (or open a ticket), never mark it FAILED. ``reset_at`` is a
    timezone-aware datetime, or None when the CLI gave no parseable time. It travels over MCP inside the envelope
    error message as ``reset_at=<ISO-8601>`` (see ``parse_reset_at_from_message``)."""

    def __init__(self, message: str, reset_at: datetime | None = None, *, usage: LlmUsage | None = None):
        suffix = f" reset_at={reset_at.isoformat()}" if reset_at else ""
        super().__init__(f"LLM_RATE_LIMITED: {message}{suffix}", retryable=True, usage=usage)
        self.reset_at = reset_at


_RESET_AT = re.compile(r"reset_at=(\S+)")


def parse_reset_at_from_message(message: str) -> datetime | None:
    """Inverse of ``LlmRateLimited``'s message suffix, for the harness side of the envelope boundary."""
    m = _RESET_AT.search(message or "")
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1))
    except ValueError:
        return None


class ReplayCacheMiss(LlmUnavailable):
    """No recorded response for this request and no ANTHROPIC_API_KEY to make a live call."""


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "cache_write_1h_tokens", "reasoning_tokens")


def model_tokens(usage: Any, *, recorded: bool = False) -> dict[str, dict[str, int]]:
    """Per-model counters, with legacy single-model totals attributed to the first model."""
    prefix = "recorded_" if recorded else ""
    if not recorded and getattr(usage, "replay", False):
        return {}
    breakdown = getattr(usage, f"{prefix}by_model", None)
    if breakdown:
        return {model: {key: int(tokens.get(key) or 0) for key in TOKEN_FIELDS}
                for model, tokens in breakdown.items()}
    tokens = {key: int(getattr(usage, f"{prefix}{key}", 0) or 0) for key in TOKEN_FIELDS}
    models = getattr(usage, "models", [])
    if recorded and not any(tokens.values()):
        return {}
    return {(models[0] if models else "unknown"): tokens} if models or any(tokens.values()) else {}


def merge_model_tokens(*parts: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for part in parts:
        for model, tokens in part.items():
            target = out.setdefault(model, dict.fromkeys(TOKEN_FIELDS, 0))
            for key in TOKEN_FIELDS:
                target[key] += tokens.get(key, 0)
    return out


@dataclass
class LlmUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0  # subset of cache_write_tokens
    reasoning_tokens: int = 0  # the reasoning SHARE of output_tokens, as reported: never add or price it on top
    models: list[str] = field(default_factory=list)
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    provider: str | None = None  # who reported the counts; "mixed" once parts from different providers are summed
    subscription: bool = False  # tokens measured on a logged-in CLI subscription; cost is imputed at list API price
    reported_cost_usd: float | None = None  # the CLI's own cost figure (not a billed amount on a subscription)
    replay: bool = False  # served from the replay cache: no model call, zero live tokens
    recorded_input_tokens: int = 0  # replay only: tokens of the original recording, never priced
    recorded_output_tokens: int = 0
    recorded_cache_read_tokens: int = 0
    recorded_cache_write_tokens: int = 0
    recorded_cache_write_1h_tokens: int = 0  # subset of recorded_cache_write_tokens
    recorded_reasoning_tokens: int = 0
    recorded_by_model: dict[str, dict[str, int]] = field(default_factory=dict)

    def add(self, other: LlmUsage) -> None:
        """Sum ``other`` into this one. An untouched ``LlmUsage()`` is neutral on either side. ``replay`` stays true
        only while no live call is in the sum. ``reported_cost_usd`` is None only if every part is None, so after
        summing with parts that report no cost it covers the reporting parts alone (a lower bound)."""
        for recorded in (False, True):
            attr = "recorded_by_model" if recorded else "by_model"
            if (getattr(self, attr) or getattr(other, attr)
                    or (self.models and other.models and self.models != other.models)):
                setattr(self, attr, merge_model_tokens(model_tokens(self, recorded=recorded),
                                                      model_tokens(other, recorded=recorded)))
        if other.calls or other.replay or other.provider:
            if not (self.calls or self.replay or self.provider):
                self.provider = other.provider
            elif self.provider != other.provider:
                self.provider = "mixed"
        self.calls += other.calls
        self.replay = (self.replay or other.replay) and not self.calls
        self.reasoning_tokens += other.reasoning_tokens
        if other.reported_cost_usd is not None:
            self.reported_cost_usd = round((self.reported_cost_usd or 0.0) + other.reported_cost_usd, 8)
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cache_write_1h_tokens += other.cache_write_1h_tokens
        self.recorded_input_tokens += other.recorded_input_tokens
        self.recorded_output_tokens += other.recorded_output_tokens
        self.recorded_cache_read_tokens += other.recorded_cache_read_tokens
        self.recorded_cache_write_tokens += other.recorded_cache_write_tokens
        self.recorded_cache_write_1h_tokens += other.recorded_cache_write_1h_tokens
        self.recorded_reasoning_tokens += other.recorded_reasoning_tokens
        self.subscription = self.subscription or other.subscription
        for m in other.models:
            if m not in self.models:
                self.models.append(m)


def replay_usage(hit: dict[str, Any], *, model: str) -> LlmUsage:
    """Build replay usage from a cached response: zero live calls/cost, recorded tokens kept separately."""
    rec = hit.get("usage") if isinstance(hit.get("usage"), dict) else {}
    rec_model = hit.get("model") or (rec.get("models")[0] if isinstance(rec.get("models"), list) and rec.get("models") else None) or model
    return LlmUsage(
        calls=0,
        models=[rec_model] if rec_model else [],
        provider="replay",
        replay=True,
        recorded_input_tokens=int(rec.get("recorded_input_tokens") or rec.get("input_tokens") or 0),
        recorded_output_tokens=int(rec.get("recorded_output_tokens") or rec.get("output_tokens") or 0),
        recorded_cache_read_tokens=int(rec.get("recorded_cache_read_tokens") or rec.get("cache_read_tokens") or 0),
        recorded_cache_write_tokens=int(rec.get("recorded_cache_write_tokens") or rec.get("cache_write_tokens") or 0),
        recorded_cache_write_1h_tokens=int(rec.get("recorded_cache_write_1h_tokens") or rec.get("cache_write_1h_tokens") or 0),
        recorded_reasoning_tokens=int(rec.get("recorded_reasoning_tokens") or rec.get("reasoning_tokens") or 0),
        recorded_by_model=rec.get("recorded_by_model") or rec.get("by_model") or {},
    )


class Pricing:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.version: str = cfg["pricing_version"]
        self.write_mult: float = float(cfg["cache_write_multiplier"])
        self.models: dict[str, dict[str, float]] = cfg["models"]

    @classmethod
    def load(cls, path: str | Path) -> Pricing:
        return cls(yaml.safe_load(Path(path).read_text()))

    @classmethod
    def default(cls) -> Pricing:
        env = os.environ.get("AMBER_CONFIG_DIR")
        cands = [Path(env) / "pricing.yaml"] if env else []
        for base in [Path.cwd(), *Path(__file__).resolve().parents]:
            cands.append(base / "config" / "pricing.yaml")
        for c in cands:
            if c.is_file():
                return cls.load(c)
        raise FileNotFoundError("config/pricing.yaml not found (set AMBER_CONFIG_DIR)")

    def priced(self, u: LlmUsage) -> bool:
        return all(m in self.models for m in model_tokens(u))

    def rates(self, model: str) -> dict[str, float] | None:
        if model not in self.models:
            return None
        p = self.models[model]
        cw = p.get("cache_write")
        cw = p["input"] * self.write_mult if cw is None else cw
        return {**p, "cache_write": cw, "cache_write_1h": cw if p.get("cache_write_1h") is None else p["cache_write_1h"]}

    def cost_usd(self, u: LlmUsage) -> float | None:
        """List-price cost, or None (``cost_unavailable``) when any model is missing from pricing.yaml (R-57):
        an unpriced model must never raise and must never silently cost 0."""
        if u.replay:
            return 0.0
        if not model_tokens(u):
            return 0.0
        if not self.priced(u):
            return None
        total = 0.0
        for model, tokens in model_tokens(u).items():
            p = self.models[model]
            cw_rate = p.get("cache_write")
            cw = float(cw_rate) if cw_rate is not None else p["input"] * self.write_mult
            total += (tokens["input_tokens"] * p["input"] + tokens["output_tokens"] * p["output"]
                      + tokens["cache_read_tokens"] * p["cache_read"]) / 1e6
            one_hour = min(tokens["cache_write_tokens"], max(0, tokens["cache_write_1h_tokens"]))
            cw1h = p.get("cache_write_1h")
            total += ((tokens["cache_write_tokens"] - one_hour) * cw + one_hour * (cw if cw1h is None else cw1h)) / 1e6
        return round(total, 8)

    def telemetry(self, u: LlmUsage) -> dict[str, Any]:
        if u.replay and not u.calls:
            t: dict[str, Any] = {
                "llm_calls": 1,
                "replay": True,
                "basis": "replay",
                "provider": "replay",
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cache_write_1h_tokens": 0,
                "reasoning_tokens": 0,
                "recorded_input_tokens": u.recorded_input_tokens or u.input_tokens,
                "recorded_output_tokens": u.recorded_output_tokens or u.output_tokens,
                "recorded_cache_read_tokens": u.recorded_cache_read_tokens or u.cache_read_tokens,
                "recorded_cache_write_tokens": u.recorded_cache_write_tokens or u.cache_write_tokens,
                "recorded_cache_write_1h_tokens": u.recorded_cache_write_1h_tokens or u.cache_write_1h_tokens,
                "recorded_reasoning_tokens": u.recorded_reasoning_tokens or u.reasoning_tokens,
                "cost_usd": 0.0,
                "pricing_version": self.version,
            }
            if u.models:
                t["models"] = list(u.models)
            if u.recorded_by_model or u.by_model:
                t["recorded_by_model"] = u.recorded_by_model or u.by_model
            return t
        t = {
            "llm_calls": u.calls,
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_tokens": u.cache_read_tokens,
            "cache_write_tokens": u.cache_write_tokens,
            "cache_write_1h_tokens": u.cache_write_1h_tokens,
            "reasoning_tokens": u.reasoning_tokens,
        }
        if u.provider:
            t["provider"] = u.provider
        if u.by_model:
            t["by_model"] = u.by_model
            t["price_rates_by_model"] = {m: rates for m in u.by_model if (rates := self.rates(m)) is not None}
        cost = self.cost_usd(u)
        if cost is None:
            t["cost_unavailable"] = True
        else:
            t["cost_usd"] = cost
        if u.reported_cost_usd is not None:
            t["reported_cost_usd"] = u.reported_cost_usd
        t["pricing_version"] = self.version
        if u.subscription:
            t["cost_basis"] = SUBSCRIPTION_COST_LABEL
        if cost is None and u.by_model:
            t["basis"] = "unpriced"
        elif u.reported_cost_usd is not None and (not u.subscription or cost is None):
            t["basis"] = "reported"
        elif cost is None:
            t["basis"] = "unpriced"
        else:
            t["basis"] = "imputed" if u.subscription else "billed"
        # Keep models last so 900-char warning truncation can only clip an oversize models list.
        if u.models:
            t["models"] = list(u.models)
        return t


def usage_warning(usage: LlmUsage | None, pricing: Pricing | None = None) -> list[dict[str, str]]:
    """Serialize specialist LLM usage as an ``LLM_USAGE`` envelope warning (survives both OK and ERROR envelopes)."""
    if usage is None or (not usage.calls and not usage.replay):
        return []
    t = (pricing or Pricing.default()).telemetry(usage)
    if usage.by_model or usage.recorded_by_model:
        # Nested model counters must survive the envelope intact; the legacy prose format truncates at 900 chars.
        return [{"code": "LLM_USAGE", "message": json.dumps(t, separators=(",", ":"))}]
    return [{"code": "LLM_USAGE", "message": ", ".join(f"{k}={v}" for k, v in t.items())[:900]}]


def attach_usage_warning(exc: BaseException, usage: LlmUsage | None = None, pricing: Pricing | None = None) -> None:
    """Attach an ``LLM_USAGE`` warning to a ``ToolFailure`` when a model call ran before the failure."""
    if not isinstance(exc, ToolFailure):
        return
    u = usage if (usage is not None and (usage.calls or usage.replay)) else getattr(exc, "usage", None)
    if not isinstance(u, LlmUsage) or (not u.calls and not u.replay):
        return
    existing = list(exc.warnings or [])
    if any(w.get("code") == "LLM_USAGE" for w in existing):
        return
    exc.warnings = existing + usage_warning(u, pricing)


def request_key(model: str, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> str:
    body = json.dumps({"model": model, "system": system, "messages": messages, "schema": schema},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


class ReplayCache:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or os.environ.get("AMBER_LLM_REPLAY_DIR", "var/llm_replay"))

    def path(self, key: str) -> Path:
        return self.root / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        p = self.path(key)
        return json.loads(p.read_text()) if p.is_file() else None

    def put(self, key: str, record: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path(key).with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(record, sort_keys=True, indent=1))
        os.replace(tmp, self.path(key))


@dataclass
class LlmResult:
    data: dict[str, Any]
    usage: LlmUsage


class StructuredLLM(Protocol):
    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult: ...


class AnthropicStructuredLLM:
    """Live Claude Sonnet 5.5 behind the replay cache. Credentials are explicit: ``ANTHROPIC_API_KEY`` only (a local
    ``ant`` profile is deliberately NOT used, so 'no key' tests can never make a real call)."""

    def __init__(self, *, cache: ReplayCache | None = None, model: str = MODEL, api_key: str | None = None,
                 record: bool | None = None, effort: str = "medium", max_tokens: int = 16000) -> None:
        self.cache = cache or ReplayCache()
        self.model, self.effort, self.max_tokens = model, effort, max_tokens
        self._api_key = api_key
        self.record = os.environ.get("AMBER_LLM_RECORD") == "1" if record is None else record

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        key = request_key(self.model, system, messages, schema)
        hit = self.cache.get(key)
        if hit is not None:
            return LlmResult(hit["response"], replay_usage(hit, model=self.model))
        api_key = self._api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ReplayCacheMiss(f"no recorded response for request {key[:12]} and ANTHROPIC_API_KEY is not set")
        import anthropic  # local import: servers start (and deterministic paths run) without touching the SDK

        client = anthropic.AsyncAnthropic(api_key=api_key)
        try:
            resp = await client.messages.create(
                model=self.model, max_tokens=self.max_tokens, system=system, messages=messages,
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}})
        except anthropic.RateLimitError as e:
            raise LlmUnavailable(f"rate limited: {e}", retryable=True) from e
        except anthropic.APIConnectionError as e:
            raise LlmUnavailable(f"connection error: {e}", retryable=True) from e
        except anthropic.APIStatusError as e:
            raise LlmUnavailable(f"Anthropic API {e.status_code}: {e.message}", retryable=e.status_code >= 500) from e
        u = resp.usage
        details = getattr(u, "output_tokens_details", None)
        reasoning = (getattr(details, "thinking_tokens", 0) or getattr(details, "reasoning_tokens", 0) or 0) if details else 0
        usage = LlmUsage(calls=1, input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                         cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                         cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
                         cache_write_1h_tokens=getattr(getattr(u, "cache_creation", None), "ephemeral_1h_input_tokens", 0) or 0,
                         reasoning_tokens=int(reasoning), provider="anthropic", models=[self.model])
        if resp.stop_reason == "refusal":
            raise LlmUnavailable(f"model refused the request: {getattr(resp, 'stop_details', None)}", usage=usage)
        if resp.stop_reason == "max_tokens":
            raise LlmUnavailable("model output truncated at max_tokens; structured output is incomplete", usage=usage)
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError as e:
            raise LlmUnavailable(f"model returned non-JSON structured output: {e}", usage=usage) from e
        if self.record:
            self.cache.put(key, {"key": key, "provider": "anthropic", "model": self.model,
                                 "response": data, "usage": usage.__dict__})
        return LlmResult(data, usage)


class OpenAICompatibleStructuredLLM:
    """Strict structured output from an explicitly selected OpenAI-compatible provider."""

    def __init__(self, *, provider: str = "groq", cache: ReplayCache | None = None,
                 model: str | None = None, api_key: str | None = None, base_url: str | None = None,
                 record: bool | None = None) -> None:
        if provider not in {"groq", "openai"}:
            raise ValueError("provider must be groq or openai")
        self.provider = provider
        self.cache = cache or ReplayCache()
        default_model = "openai/gpt-oss-120b" if provider == "groq" else None
        default_url = "https://api.groq.com/openai/v1" if provider == "groq" else "https://api.openai.com/v1"
        self.model = model or os.environ.get("AMBER_LLM_MODEL") or default_model
        if not self.model:
            raise ValueError("AMBER_LLM_MODEL is required for the OpenAI extractor")
        self.base_url = (base_url or os.environ.get(f"AMBER_{provider.upper()}_BASE_URL", default_url)).rstrip("/")
        self.key_env = f"{provider.upper()}_API_KEY"
        self._api_key = api_key
        self.record = os.environ.get("AMBER_LLM_RECORD") == "1" if record is None else record

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        import httpx2
        from jsonschema import Draft202012Validator

        def validate(data: dict[str, Any], usage: LlmUsage | None = None) -> None:
            if not Draft202012Validator(schema).is_valid(data):
                raise LlmUnavailable("structured output did not match its schema", usage=usage)

        key = request_key(f"{self.provider}:{self.base_url}:{self.model}", system, messages, schema)
        hit = self.cache.get(key)
        if hit is not None:
            validate(hit["response"])
            return LlmResult(hit["response"], replay_usage(hit, model=self.model))
        token = self._api_key or os.environ.get(self.key_env)
        if not token:
            raise ReplayCacheMiss(f"no replay for {key[:12]} and {self.key_env} is unset")
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "amber_extraction", "strict": True, "schema": schema,
            }},
        }
        try:
            async with httpx2.AsyncClient(timeout=90.0) as client:
                response = await client.post(f"{self.base_url}/chat/completions", json=body,
                                             headers={"Authorization": f"Bearer {token}"})
        except httpx2.RequestError as exc:
            raise LlmUnavailable(f"{self.provider} connection failed", retryable=True) from exc
        if not response.is_success:
            status = response.status_code
            raise LlmUnavailable(f"{self.provider} returned HTTP {status}", retryable=status == 429 or status >= 500)
        usage: LlmUsage | None = None
        try:
            payload = response.json()
            counters = payload["usage"]
            cached = (counters.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
            reasoning = (counters.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
            usage = LlmUsage(calls=1, input_tokens=max(0, int(counters["prompt_tokens"]) - int(cached)),
                             output_tokens=int(counters["completion_tokens"]), cache_read_tokens=int(cached),
                             reasoning_tokens=int(reasoning), provider=self.provider, models=[self.model])
            choice = payload["choices"][0]
            if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
                raise LlmUnavailable(f"{self.provider} did not complete the structured response", usage=usage)
            data = json.loads(choice["message"]["content"])
        except LlmUnavailable:
            raise
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LlmUnavailable(f"{self.provider} returned malformed structured output", usage=usage) from exc
        validate(data, usage)
        if self.record:
            self.cache.put(key, {"key": key, "provider": self.provider, "model": self.model,
                                 "response": data, "usage": usage.__dict__})
        return LlmResult(data, usage)
