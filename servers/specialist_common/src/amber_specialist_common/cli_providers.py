"""Subscription-backed ``StructuredLLM`` providers that drive the official, logged-in CLIs (issue #29).

* ``claude_code``: ``claude -p`` (one-shot, ``--output-format json``, ``--json-schema``).
* ``codex_cli``: ``codex exec --json`` (JSONL events, ``--output-schema``).

Both authenticate with the CLI's OWN login. This module never reads ``auth.json``, keychains or OAuth tokens, and
it strips API-key variables from the child environment so a stray ``ANTHROPIC_API_KEY`` cannot silently turn a
subscription run into a metered API run. NEVER pass ``--bare`` to ``claude``: it disables OAuth.

Opt-in, local testing only (not for judges). Tokens are measured; cost is IMPUTED at list API price
(``SUBSCRIPTION (imputed at list API price)``), never a billed amount.

Usage is taken from what each CLI reports about itself (``claude_usage`` / ``codex_usage``). ``LlmUsage.input_tokens``
is always the UNCACHED input; cache reads and writes are separate fields.

Every call: the prompt on stdin (then closed, EOF), an empty temp cwd, a wall-clock timeout (process tree killed), a process-wide concurrency
cap (``AMBER_CLI_LLM_CONCURRENCY``, default 2), an explicit model id, and the replay cache keyed by provider+model.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from amber_specialist_common.llm import (
    MODEL, LlmRateLimited, LlmResult, LlmUnavailable, LlmUsage, ReplayCache, replay_usage, request_key,
)

CLAUDE_DEFAULT_MODEL = MODEL
CODEX_DEFAULT_MODEL = "gpt-5.4-mini"
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_CONCURRENCY = 2
# Child environment: never let API keys redirect a subscription run onto a metered API.
# CLAUDECODE / CLAUDE_CODE_ENTRYPOINT: when set (we may be launched from inside Claude Code) `claude` can bill the API
# instead of the subscription login. OPENAI_API_KEY: codex must use the ChatGPT login in AMBER_CODEX_HOME.
_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                 "OPENAI_API_KEY", "CODEX_API_KEY", "GROQ_API_KEY")
# Live-run measurement (scripts/live_model_runs.py). All three are OFF unless set; none changes a call's request or answer.
#   AMBER_CLI_USAGE_LOG           append one JSON line per call (replay hit, live call, error) with numbers, ids and the cwd
#                                 only: never prompt, response, schema or credentials. Lets a run assert zero replay hits,
#                                 keep the CLI-reported $ and match each call to its CLI transcript.
#   AMBER_CLI_KEEP_TRANSCRIPTS=1  drop --no-session-persistence / --ephemeral so the CLI writes its own transcript, the
#                                 independent second count of the same tokens (usage_transcripts.py).
#   AMBER_CLI_CWD_ROOT            parent directory for each call's empty temp cwd (a short known prefix for the slug).
USAGE_LOG_ENV, KEEP_TRANSCRIPTS_ENV, CWD_ROOT_ENV = "AMBER_CLI_USAGE_LOG", "AMBER_CLI_KEEP_TRANSCRIPTS", "AMBER_CLI_CWD_ROOT"


def keep_transcripts() -> bool:
    return os.environ.get(KEEP_TRANSCRIPTS_ENV) == "1"


def log_usage(event: str, **fields: Any) -> None:
    """Append one usage line to ``AMBER_CLI_USAGE_LOG`` (no-op when unset). One ``write`` on an O_APPEND file, so lines
    from concurrent specialist processes do not interleave. Callers pass numbers, ids and paths only."""
    path = os.environ.get(USAGE_LOG_ENV)
    if not path:
        return
    line = json.dumps({"event": event, "ts": time.time(), "pid": os.getpid(), **fields}, sort_keys=True, default=str) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def _numbers(d: Any) -> dict[str, Any]:
    """Only the numeric (and nested numeric) fields of a usage object."""
    if not isinstance(d, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, dict) and (sub := _numbers(v)):
            out[k] = sub
    return out


# cmd.exe would interpret these inside a Windows .cmd/.bat shim: refuse rather than risk argument injection.
_CMD_META = re.compile(r'[&|<>^%]')  # newlines are flattened to spaces instead (lossy but safe)


# ----------------------------------------------------------------------------- concurrency cap
_SEMAPHORES: dict[int, tuple[int, asyncio.Semaphore]] = {}


def concurrency_cap() -> int:
    try:
        return max(1, int(os.environ.get("AMBER_CLI_LLM_CONCURRENCY", DEFAULT_CONCURRENCY)))
    except ValueError:
        return DEFAULT_CONCURRENCY


def _semaphore() -> asyncio.Semaphore:
    """One semaphore per running event loop, shared by BOTH providers (the cap is on subscription CLI calls)."""
    loop_id, cap = id(asyncio.get_running_loop()), concurrency_cap()
    held = _SEMAPHORES.get(loop_id)
    if held is None or held[0] != cap:
        held = _SEMAPHORES[loop_id] = (cap, asyncio.Semaphore(cap))
    return held[1]


# ----------------------------------------------------------------------------- usage-limit parsing
_LIMIT = re.compile(r"usage limit|hit your (?:[\w-]+ )*?limit|limit reached|rate.?limit|too many requests|quota", re.I)
_EPOCH = re.compile(r"\|\s*(\d{9,13})\b")
_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)")
_DATE_TIME = re.compile(r"\b([A-Z][a-z]{2,8})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(?:(\d{4}),?\s*)?(?:at\s+)?"
                        r"(\d{1,2}):(\d{2})\s*([AaPp][Mm])")
_TIME_ONLY = re.compile(r"(?:try again at|resets?(?: at)?|available (?:again )?at)\s+(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])", re.I)
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _hour24(h: int, ampm: str) -> int:
    return h % 12 + (12 if ampm.lower() == "pm" else 0)


def is_usage_limit(text: str) -> bool:
    return bool(_LIMIT.search(text or ""))


def parse_reset_at(text: str, now: datetime | None = None) -> datetime | None:
    """Best-effort reset time from a CLI usage-limit message; None when none is present. Naive times are local."""
    now = (now or datetime.now(UTC)).astimezone()
    if m := _EPOCH.search(text):
        n = int(m.group(1))
        return datetime.fromtimestamp(n / 1000 if n > 10**11 else n, UTC)
    if m := _ISO.search(text):
        try:
            d = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            return d if d.tzinfo else d.astimezone()
        except ValueError:
            pass
    if m := _DATE_TIME.search(text):
        mon = _MONTHS.get(m.group(1)[:3].lower())
        if mon:
            year = int(m.group(3)) if m.group(3) else now.year
            try:
                d = now.replace(year=year, month=mon, day=int(m.group(2)), hour=_hour24(int(m.group(4)), m.group(6)),
                                minute=int(m.group(5)), second=0, microsecond=0)
            except ValueError:
                return None
            if not m.group(3) and d < now:
                d = d.replace(year=year + 1)
            return d
    if m := _TIME_ONLY.search(text):
        d = now.replace(hour=_hour24(int(m.group(1)), m.group(3)), minute=int(m.group(2) or 0), second=0, microsecond=0)
        return d + timedelta(days=1) if d <= now else d
    return None


# ----------------------------------------------------------------------------- subprocess runner
def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
    env.update(extra or {})
    return env


def resolve_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise LlmUnavailable(f"{name!r} CLI not found on PATH; install it and log in (subscription providers are local-only)")
    return path


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def run_cli(argv: list[str], *, cwd: str, env: dict[str, str], timeout_s: float,
                  stdin_text: str = "") -> tuple[int, str, str]:
    """Run one CLI call under the concurrency cap. The prompt goes in on stdin, which is then closed (EOF) so the CLI
    never waits for more input; given cwd; killed on timeout."""
    exe = argv[0]
    if sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat")):
        if any(_CMD_META.search(a) for a in argv[1:]):
            raise LlmUnavailable("refusing to pass cmd.exe metacharacters (& | < > ^ %) through a .cmd CLI shim; "
                                 "install the native CLI binary instead")
        argv = [exe, *(re.sub(r"\s*[\r\n]+\s*", " ", a) for a in argv[1:])]
    async with _semaphore():
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=cwd, env=env, start_new_session=sys.platform != "win32")
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin_text.encode("utf-8")), timeout=timeout_s)
        except TimeoutError as e:
            _kill_tree(proc)
            await proc.wait()
            raise LlmUnavailable(f"{Path(exe).stem} timed out after {timeout_s:g}s (process killed)", retryable=True) from e
        except BaseException:
            _kill_tree(proc)
            raise
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def flatten_messages(messages: list[dict[str, Any]], label_roles: bool = False) -> str:
    parts: list[str] = []
    for m in messages:
        c = m.get("content", "")
        text = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c if isinstance(b, dict))
        parts.append(text if len(messages) == 1 and not label_roles else f"[{m.get('role', 'user')}]\n{text}")
    return "\n\n".join(parts)


class _CliStructuredLLM:
    provider = ""

    def __init__(self, *, model: str, cache: ReplayCache | None = None, record: bool | None = None,
                 timeout_s: float | None = None) -> None:
        self.model = model
        self.cache = cache or ReplayCache()
        self.record = os.environ.get("AMBER_LLM_RECORD") == "1" if record is None else record
        self.timeout_s = timeout_s if timeout_s is not None else float(os.environ.get("AMBER_CLI_LLM_TIMEOUT_S", DEFAULT_TIMEOUT_S))

    def cache_key(self, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> str:
        # provider+model in the key: a subscription recording can never stand in for an API one (or the reverse).
        return request_key(f"{self.provider}:{self.model}", system, messages, schema)

    async def complete(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> LlmResult:
        key = self.cache_key(system, messages, schema)
        hit = self.cache.get(key)
        if hit is not None:
            log_usage("replay_hit", provider=self.provider, model=self.model, key=key[:16])
            return LlmResult(hit["response"], replay_usage(hit, model=self.model))
        root = os.environ.get(CWD_ROOT_ENV) or None
        with tempfile.TemporaryDirectory(prefix=f"amber-{self.provider}-", dir=root) as cwd:  # empty cwd: no project files leak in
            try:
                data, usage = await self._call(system=system, messages=messages, schema=schema, cwd=cwd)
            except BaseException as e:
                log_usage("call_failed", provider=self.provider, model=self.model, key=key[:16],
                          cwd=os.path.realpath(cwd), error=type(e).__name__)
                raise
        from jsonschema import Draft202012Validator
        errs = sorted(Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path))
        if errs:
            log_usage("schema_invalid", provider=self.provider, model=self.model, key=key[:16])
            raise LlmUnavailable(f"{self.provider} output failed schema validation: {errs[0].message[:200]}", usage=usage)
        if self.record:
            self.cache.put(key, {"key": key, "provider": self.provider, "model": self.model, "response": data,
                                 "usage": usage.__dict__})
        return LlmResult(data, usage)

    async def _call(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any],
                    cwd: str) -> tuple[dict[str, Any], LlmUsage]:
        raise NotImplementedError


# ----------------------------------------------------------------------------- claude_code
def claude_usage(result: dict[str, Any], model: str) -> LlmUsage:
    """Usage of one ``claude -p --output-format json`` result object.

    Tokens come from ``modelUsage`` (keyed by model, summed) whenever it is present: the top-level ``usage`` block
    covers only the LAST turn of the call, while ``modelUsage`` covers every turn the CLI made and prices exactly to
    ``total_cost_usd`` (seen live on 2026-12-08: top-level input 2 vs modelUsage input 4,218 on one call). The
    top-level block is the fallback for results without ``modelUsage``. The breakdown preserves each model's own tokens.
    ``thinking_tokens`` is part of ``output_tokens``. ``total_cost_usd`` is kept as ``reported_cost_usd``."""
    per_model = result.get("modelUsage") or {}
    by_model: dict[str, dict[str, int]] = {}
    if per_model:
        for key, m in per_model.items():
            target = by_model.setdefault(m.get("canonicalModel") or key, {})
            for name, source in (
                ("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                ("cache_read_tokens", "cacheReadInputTokens"), ("cache_write_tokens", "cacheCreationInputTokens"),
                ("cache_write_1h_tokens", "cacheCreationEphemeral1hInputTokens"), ("reasoning_tokens", "thinkingTokens")):
                target[name] = target.get(name, 0) + int(m.get(source) or 0)
        tokens = {name: sum(m[name] for m in by_model.values()) for name in next(iter(by_model.values()))}
    else:
        u = result.get("usage") or {}
        tokens = {"input_tokens": int(u.get("input_tokens") or 0), "output_tokens": int(u.get("output_tokens") or 0),
                  "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0),
                  "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0),
                  "cache_write_1h_tokens": int((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0),
                  "reasoning_tokens": int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0)}
    names = [m.get("canonicalModel") or key for key, m in per_model.items()]
    cost = result.get("total_cost_usd")
    return LlmUsage(calls=1, **tokens, by_model=by_model if set(by_model) != {model} else {},
                    models=list(dict.fromkeys([model, *names])), subscription=True,
                    provider="claude_code", reported_cost_usd=None if cost is None else float(cost))


class ClaudeCodeStructuredLLM(_CliStructuredLLM):
    provider = "claude_code"

    def __init__(self, *, model: str | None = None, **kw: Any) -> None:
        super().__init__(model=model or os.environ.get("AMBER_CLAUDE_MODEL") or CLAUDE_DEFAULT_MODEL, **kw)

    def build_argv(self, exe: str, *, system: str, schema: dict[str, Any]) -> list[str]:
        # The isolation flags are mandatory: without them the user's CLAUDE.md, skills, MCP tools and plugins load
        # (~182k tokens vs 1.6k measured). NEVER add --bare (it disables OAuth and needs ANTHROPIC_API_KEY).
        # No prompt argument: `claude -p` reads the prompt from stdin (kept out of argv: size, process listings).
        persist = [] if keep_transcripts() else ["--no-session-persistence"]
        return [exe, "-p", "--model", self.model, "--output-format", "json",
                "--json-schema", json.dumps(schema, separators=(",", ":")),
                "--tools", "", *persist, "--system-prompt", system,
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
                "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"]

    async def _call(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any],
                    cwd: str) -> tuple[dict[str, Any], LlmUsage]:
        argv = self.build_argv(resolve_binary("claude"), system=system, schema=schema)
        rc, out, err = await run_cli(argv, cwd=cwd, env=_child_env(), timeout_s=self.timeout_s,
                                     stdin_text=flatten_messages(messages))
        try:
            obj = json.loads(out)
        except ValueError:
            obj = None
        if isinstance(obj, list):  # tolerate an event-array form: the last result object wins
            obj = next((o for o in reversed(obj) if isinstance(o, dict) and o.get("type") == "result"), None)
        if not isinstance(obj, dict):
            self._raise_for_text(err or out, f"claude exited {rc} without a JSON result: {(err or out)[:300]!r}")
        log_usage("call", provider=self.provider, model=self.model, cwd=os.path.realpath(cwd),
                  session_id=obj.get("session_id"), is_error=bool(obj.get("is_error")),
                  usage=_numbers(obj.get("usage")), total_cost_usd=obj.get("total_cost_usd"),
                  model_usage={str(k): {**_numbers(v), **({"canonicalModel": v["canonicalModel"]}
                               if isinstance(v.get("canonicalModel"), str) else {})}
                               for k, v in (obj.get("modelUsage") or {}).items()})
        usage = claude_usage(obj, self.model)
        has_tokens = any((usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_write_tokens))
        err_usage = usage if (has_tokens or usage.reported_cost_usd is not None) else None
        if obj.get("is_error") or (obj.get("subtype") or "success") != "success":
            msg = str(obj.get("result") or obj.get("error") or err or "")
            self._raise_for_text(msg, f"claude error subtype={obj.get('subtype')}: {msg[:300]}", usage=err_usage)
        data = obj.get("structured_output")
        if not isinstance(data, dict):
            raise LlmUnavailable("claude returned no structured_output (schema not honoured)", usage=err_usage)
        return data, usage

    @staticmethod
    def _raise_for_text(text: str, fallback: str, *, usage: LlmUsage | None = None) -> None:
        if is_usage_limit(text):
            raise LlmRateLimited(text.strip()[:300], parse_reset_at(text), usage=usage)
        raise LlmUnavailable(fallback, usage=usage)


# ----------------------------------------------------------------------------- codex_cli
CODEX_EFFORTS = ("low", "medium", "high", "xhigh")


def codex_usage(usage: dict[str, Any], model: str) -> LlmUsage:
    """Usage of one ``codex exec --json`` ``turn.completed`` event.

    ``input_tokens`` INCLUDES ``cached_input_tokens``, so that part is split out. ``cache_write_input_tokens`` is split
    out too: that it sits inside ``input_tokens`` is INFERRED from codex's own test data (no real non-zero value seen).
    ``reasoning_output_tokens`` is part of ``output_tokens``: codex maps it from the API's ``output_tokens_details``
    breakdown (codex-api/src/sse/responses.rs). A real turn (31 output, 14 reasoning) is consistent with that but does
    not prove it by itself. It is kept alongside, never added. codex reports no cost."""
    cached = int(usage.get("cached_input_tokens") or 0)
    written = int(usage.get("cache_write_input_tokens") or 0)
    return LlmUsage(calls=1, input_tokens=max(0, int(usage.get("input_tokens") or 0) - cached - written),
                    output_tokens=int(usage.get("output_tokens") or 0), cache_read_tokens=cached, cache_write_tokens=written,
                    reasoning_tokens=int(usage.get("reasoning_output_tokens") or 0),
                    models=[model], subscription=True, provider="codex_cli")


class CodexCliStructuredLLM(_CliStructuredLLM):
    provider = "codex_cli"

    def __init__(self, *, model: str | None = None, effort: str | None = None, codex_home: str | None = None,
                 **kw: Any) -> None:
        super().__init__(model=model or os.environ.get("AMBER_CODEX_MODEL") or CODEX_DEFAULT_MODEL, **kw)
        self.effort = effort or os.environ.get("AMBER_CODEX_EFFORT") or "low"
        if self.effort not in CODEX_EFFORTS:
            raise ValueError(f"AMBER_CODEX_EFFORT must be one of {', '.join(CODEX_EFFORTS)}")
        self.codex_home = codex_home or os.environ.get("AMBER_CODEX_HOME")

    def build_argv(self, exe: str, *, schema_path: str) -> list[str]:
        persist = [] if keep_transcripts() else ["--ephemeral"]
        return [exe, "exec", "--json", *persist, "--skip-git-repo-check", "-s", "read-only",
                "-c", "model_provider=openai", "-c", "mcp_servers={}", "-c", f"model_reasoning_effort={self.effort}",
                "-m", self.model, "--output-schema", schema_path, "-"]  # "-": read the prompt from stdin

    async def _call(self, *, system: str, messages: list[dict[str, Any]], schema: dict[str, Any],
                    cwd: str) -> tuple[dict[str, Any], LlmUsage]:
        if not self.codex_home:
            raise LlmUnavailable("AMBER_CODEX_HOME is not set: codex_cli needs an isolated, logged-in CODEX_HOME "
                                 "(no MCP servers or proxies); run `CODEX_HOME=<dir> codex login` once")
        schema_path = Path(cwd) / "schema.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        # codex has no --system-prompt: serialize system + conversation explicitly into the stdin prompt.
        full = f"# System instructions\n{system}\n\n# Conversation\n{flatten_messages(messages, label_roles=True)}"
        argv = self.build_argv(resolve_binary("codex"), schema_path=str(schema_path))
        rc, out, err = await run_cli(argv, cwd=cwd, env=_child_env({"CODEX_HOME": self.codex_home}), timeout_s=self.timeout_s,
                                     stdin_text=full)
        final: str | None = None
        usage_raw: dict[str, Any] | None = None
        failure: str | None = None
        thread_id: str | None = None
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            if kind == "thread.started":
                thread_id = ev.get("thread_id")
            elif kind == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
                final = (ev["item"].get("text") or "")
            elif kind == "turn.completed":
                usage_raw = ev.get("usage") or {}
            elif kind == "turn.failed":
                failure = str((ev.get("error") or {}).get("message") or ev.get("message") or "turn failed")
            elif kind == "error" and failure is None:
                failure = str(ev.get("message") or "error")
        log_usage("call", provider=self.provider, model=self.model, effort=self.effort, cwd=os.path.realpath(cwd),
                  thread_id=thread_id, is_error=failure is not None, usage=_numbers(usage_raw),
                  codex_home=self.codex_home)
        if failure is not None:
            if is_usage_limit(failure):
                raise LlmRateLimited(failure.strip()[:300], parse_reset_at(failure))
            raise LlmUnavailable(f"codex turn failed: {failure[:300]}")
        if final is None or usage_raw is None:
            tail = (err or out)[-300:]
            if is_usage_limit(tail):
                raise LlmRateLimited(tail.strip(), parse_reset_at(tail))
            raise LlmUnavailable(f"codex exited {rc} without a completed turn: {tail!r}")
        usage = codex_usage(usage_raw, self.model)
        try:
            data = json.loads(final)
        except ValueError as e:
            raise LlmUnavailable(f"codex final message is not JSON: {e}", usage=usage) from e
        if not isinstance(data, dict):
            raise LlmUnavailable("codex final message is not a JSON object", usage=usage)
        return data, usage


def cli_llm(name: str, **kw: Any) -> ClaudeCodeStructuredLLM | CodexCliStructuredLLM:
    if name == "claude_code":
        return ClaudeCodeStructuredLLM(**kw)
    if name == "codex_cli":
        return CodexCliStructuredLLM(**kw)
    raise ValueError(f"unknown CLI provider {name!r}")
