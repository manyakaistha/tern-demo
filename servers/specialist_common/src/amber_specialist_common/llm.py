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
    def __init__(self, message: str, retryable: bool = False):
        super().__init__("UPSTREAM_ERROR", message, retryable)


class LlmRateLimited(LlmUnavailable):
    """A subscription usage limit was hit (``claude_code`` / ``codex_cli``). Distinct and always retryable: the
    engine must park the node until ``reset_at`` (or open a ticket), never mark it FAILED. ``reset_at`` is a
    timezone-aware datetime, or None when the CLI gave no parseable time. It travels over MCP inside the envelope
    error message as ``reset_at=<ISO-8601>`` (see ``parse_reset_at_from_message``)."""

    def __init__(self, message: str, reset_at: datetime | None = None):
        suffix = f" reset_at={reset_at.isoformat()}" if reset_at else ""
        super().__init__(f"LLM_RATE_LIMITED: {message}{suffix}", retryable=True)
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


@dataclass
class LlmUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    models: list[str] = field(default_factory=list)
    subscription: bool = False  # tokens measured on a logged-in CLI subscription; cost is imputed at list API price

    def add(self, other: LlmUsage) -> None:
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.subscription = self.subscription or other.subscription
        for m in other.models:
            if m not in self.models:
                self.models.append(m)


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
        return all(m in self.models for m in u.models)

    def cost_usd(self, u: LlmUsage) -> float | None:
        """List-price cost, or None (``cost_unavailable``) when any model is missing from pricing.yaml (R-57):
        an unpriced model must never raise and must never silently cost 0."""
        if not u.models:
            return 0.0
        if not self.priced(u):
            return None
        # usage is accumulated across models; the live client records one model per call, so price by the first.
        p = self.models[u.models[0]]
        total = u.input_tokens * p["input"] / 1e6
        total += u.output_tokens * p["output"] / 1e6
        total += u.cache_read_tokens * p["cache_read"] / 1e6
        total += u.cache_write_tokens * p["input"] * self.write_mult / 1e6
        return round(total, 6)

    def telemetry(self, u: LlmUsage) -> dict[str, Any]:
        t: dict[str, Any] = {"llm_calls": u.calls, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens}
        cost = self.cost_usd(u)
        if cost is None:
            t["cost_unavailable"] = True
        else:
            t["cost_usd"] = cost
        t["pricing_version"] = self.version
        if u.subscription:
            t["cost_basis"] = SUBSCRIPTION_COST_LABEL
        if u.models:
            t["models"] = list(u.models)
        return t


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
            return LlmResult(hit["response"], LlmUsage())  # a replay makes no API call: zero calls, zero cost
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
        if resp.stop_reason == "refusal":
            raise LlmUnavailable(f"model refused the request: {getattr(resp, 'stop_details', None)}")
        if resp.stop_reason == "max_tokens":
            raise LlmUnavailable("model output truncated at max_tokens; structured output is incomplete")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError as e:
            raise LlmUnavailable(f"model returned non-JSON structured output: {e}") from e
        u = resp.usage
        usage = LlmUsage(calls=1, input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                         cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                         cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0, models=[self.model])
        if self.record:
            self.cache.put(key, {"key": key, "model": self.model, "response": data, "usage": usage.__dict__})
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

        def validate(data: dict[str, Any]) -> None:
            if not Draft202012Validator(schema).is_valid(data):
                raise LlmUnavailable("structured output did not match its schema")

        key = request_key(f"{self.provider}:{self.base_url}:{self.model}", system, messages, schema)
        hit = self.cache.get(key)
        if hit is not None:
            validate(hit["response"])
            return LlmResult(hit["response"], LlmUsage())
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
        try:
            payload = response.json()
            choice = payload["choices"][0]
            if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
                raise LlmUnavailable(f"{self.provider} did not complete the structured response")
            data = json.loads(choice["message"]["content"])
            counters = payload["usage"]
            cached = (counters.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
            usage = LlmUsage(calls=1, input_tokens=counters["prompt_tokens"] - cached,
                             output_tokens=counters["completion_tokens"], cache_read_tokens=cached,
                             models=[self.model])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LlmUnavailable(f"{self.provider} returned malformed structured output") from exc
        validate(data)
        if self.record:
            self.cache.put(key, {"key": key, "provider": self.provider, "model": self.model,
                                 "response": data, "usage": usage.__dict__})
        return LlmResult(data, usage)
