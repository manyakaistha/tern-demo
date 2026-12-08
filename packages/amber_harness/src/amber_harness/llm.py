"""Structured planner providers with deterministic replay and ordered fallback."""
from __future__ import annotations

import json
import os
from typing import Any

from amber_specialist_common.llm import (
    MODEL, AnthropicStructuredLLM, LlmRateLimited, LlmResult, LlmUnavailable, LlmUsage,
    ReplayCache, ReplayCacheMiss, StructuredLLM, model_tokens, replay_usage, request_key,
)


class OpenAICompatibleStructuredLLM:
    """Structured chat completions using an explicitly configured OpenAI-compatible endpoint."""

    def __init__(self, *, model: str, base_url: str, api_key: str | None = None,
                 cache: ReplayCache | None = None, record: bool | None = None) -> None:
        self.model, self.base_url, self.api_key = model, base_url.rstrip("/"), api_key
        self.cache = cache or ReplayCache()
        self.record = os.environ.get("AMBER_LLM_RECORD") == "1" if record is None else record

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        import asyncio
        import urllib.error
        import urllib.request

        # Include the endpoint in the key: identical model names can refer to different deployments.
        key = request_key(f"{self.base_url}:{self.model}", system, messages, schema)
        hit = self.cache.get(key)
        if hit is not None:
            return LlmResult(hit["response"], replay_usage(hit, model=self.model))
        if not self.api_key:
            raise ReplayCacheMiss(f"no recorded response for request {key[:12]} and OPENAI_API_KEY is not set")
        payload = {"model": self.model, "messages": [{"role": "system", "content": system}, *messages],
                   "response_format": {"type": "json_schema", "json_schema": {
                       "name": "amber_response", "strict": True, "schema": schema}}}
        request = urllib.request.Request(
            self.base_url + "/chat/completions", data=json.dumps(payload).encode(),
            # Explicit User-Agent: some OpenAI-compatible hosts (Groq behind Cloudflare) answer 403 to "Python-urllib/x".
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                     "User-Agent": "amber-computer/1.0"})

        def call() -> dict[str, Any]:
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                raise LlmUnavailable(f"OpenAI-compatible API HTTP {e.code}", retryable=e.code == 429 or e.code >= 500) from e
            except (urllib.error.URLError, TimeoutError) as e:
                raise LlmUnavailable(f"OpenAI-compatible connection error: {e}", retryable=True) from e

        response = await asyncio.to_thread(call)
        usage: LlmUsage | None = None
        try:
            u = response.get("usage") or {}
            cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            reasoning = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            usage = LlmUsage(calls=1, input_tokens=max(0, int(u.get("prompt_tokens", 0)) - cached),
                             output_tokens=int(u.get("completion_tokens", 0)), cache_read_tokens=cached,
                             reasoning_tokens=reasoning, provider="openai", models=[self.model])
            choice = response["choices"][0]
            if choice.get("finish_reason") != "stop" or choice["message"].get("refusal"):
                raise LlmUnavailable("model refused or returned incomplete structured output", usage=usage)
            data = json.loads(choice["message"]["content"])
            from jsonschema import validate
            from jsonschema.exceptions import ValidationError
            try:
                validate(data, schema)
            except ValidationError as e:
                raise LlmUnavailable(f"model output failed schema validation: {e.message}", usage=usage) from e
        except LlmUnavailable:
            raise
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise LlmUnavailable(f"invalid OpenAI-compatible response: {e}", usage=usage) from e
        if self.record:
            self.cache.put(key, {"key": key, "provider": "openai", "model": self.model,
                                 "response": data, "usage": usage.__dict__})
        return LlmResult(data, usage)


class RoutedStructuredLLM:
    """Try providers in configured order; never fabricate a response on failure."""

    def __init__(self, providers: list[StructuredLLM]) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self.providers = providers

    def models(self) -> list[str]:
        """Model ids the configured providers will call (those that declare one): the budget guard prices these BEFORE a call."""
        return sorted({m for p in self.providers if isinstance(m := getattr(p, "model", None), str)})

    def with_budget(self, budget: Any) -> Any:
        """This router behind the #54 budget guard (``budget_guard.CallBudget``): every ``complete`` is checked first."""
        from amber_harness.budget_guard import GuardedLLM
        return GuardedLLM(self, budget)

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        errors = []
        limited: LlmRateLimited | None = None
        for provider in self.providers:
            try:
                return await provider.complete(system=system, messages=messages, schema=schema)
            except LlmRateLimited as e:  # keep the distinct type (and reset_at) if every provider fails
                limited = limited or e
                errors.append(str(e))
            except LlmUnavailable as e:
                errors.append(str(e))
        if limited is not None:
            raise LlmRateLimited("all LLM providers failed: " + "; ".join(errors), limited.reset_at)
        raise LlmUnavailable("all LLM providers failed: " + "; ".join(errors))


def structured_llm_from_env() -> RoutedStructuredLLM:
    """AMBER_LLM_PROVIDERS is a comma-separated list of anthropic, openai, claude_code and/or codex_cli."""
    providers: list[StructuredLLM] = []
    for name in os.environ.get("AMBER_LLM_PROVIDERS", "anthropic").split(","):
        name = name.strip().lower()
        if name == "anthropic":
            providers.append(AnthropicStructuredLLM(model=os.environ.get("AMBER_ANTHROPIC_MODEL", MODEL)))
        elif name == "openai":
            providers.append(OpenAICompatibleStructuredLLM(
                model=os.environ.get("AMBER_OPENAI_MODEL", "gpt-5.4-mini"),
                base_url=os.environ.get("AMBER_OPENAI_BASE_URL", "https://api.openai.com/v1"),
                api_key=os.environ.get("OPENAI_API_KEY")))
        elif name in {"claude_code", "codex_cli"}:  # subscription CLIs: opt-in, local testing only
            from amber_specialist_common.cli_providers import cli_llm
            providers.append(cli_llm(name))
        else:
            raise ValueError(f"unknown LLM provider {name!r}")
    return RoutedStructuredLLM(providers)
