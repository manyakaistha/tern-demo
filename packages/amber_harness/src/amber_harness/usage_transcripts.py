"""Count model tokens a second, independent way: from the subscription CLIs' own transcript files.

This is the cross-check used by ``scripts/live_model_runs.py`` (see ``docs/production/USAGE_SOURCES.md``). Amber's spans
record what the CLI printed on stdout; the CLI separately writes a transcript. Summing the transcript for the same calls
and comparing catches a provider that drops a token type or a call that never reached a span.

* Claude Code: ``<CLAUDE_CONFIG_DIR or ~/.claude>/projects/<slug of the call's cwd>/*.jsonl``. Each ``assistant`` line
  carries ``message.usage``. One API message is written as several lines (one per content block), so lines are deduped
  by (``message.id``, ``requestId``) and the LAST copy wins (its ``output_tokens`` is final). ``<synthetic>`` messages
  (local errors, no API call) are skipped.
* Codex: ``<CODEX_HOME or ~/.codex>/sessions/**/rollout-*.jsonl``. ``session_meta`` gives the session id and ``cwd``;
  each ``event_msg`` of type ``token_count`` carries ``info.last_token_usage`` (this turn) and ``info.total_token_usage``
  (cumulative). A repeated event with an unchanged cumulative total is a duplicate and is not summed again.
  ``input_tokens`` includes cached input and ``output_tokens`` includes reasoning; Amber's convention stores uncached
  input as ``input - cached`` and never adds reasoning on top of output.

Only usage fields, ids, model names, cwd and timestamps are read out of a line. Prompt text, responses, instructions and
auth are never returned, logged or copied (whole lines are JSON-decoded because the format gives no other way in).
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

TOKEN_FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens",
                "reasoning_tokens")
_SLUG = re.compile(r"[^A-Za-z0-9]")
CLAUDE_SLUG_MAX = 200  # Claude Code shortens longer project slugs (with a hash suffix); prefix matching is used then


@dataclass
class TokenTotals:
    """Token counts in Amber's convention: ``input_tokens`` is UNCACHED input, ``cache_write_tokens`` includes the 1-hour
    share (``cache_write_1h_tokens``), ``output_tokens`` includes reasoning/thinking (``reasoning_tokens`` is a subset)."""
    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    models: dict[str, int] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens + self.output_tokens

    def add(self, other: TokenTotals) -> TokenTotals:
        self.calls += other.calls
        for f in TOKEN_FIELDS:
            setattr(self, f, getattr(self, f) + getattr(other, f))
        for m, n in other.models.items():
            self.models[m] = self.models.get(m, 0) + n
        return self

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "total_tokens": self.total_tokens}


def _int(v: Any) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _json_lines(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


# ----------------------------------------------------------------------------------------------------------- Claude
def claude_projects_dir(config_dir: str | os.PathLike[str] | None = None) -> Path:
    base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    return Path(base) / "projects"


def claude_slug(cwd: str | os.PathLike[str]) -> str:
    """Project directory name Claude Code uses for a cwd: every non-alphanumeric character becomes ``-``. Pass the
    REAL path (macOS ``/tmp`` is ``/private/tmp``; the CLI records the resolved cwd)."""
    return _SLUG.sub("-", str(cwd))


def claude_usage_from_lines(lines: Iterable[str]) -> TokenTotals:
    """Sum ``message.usage`` over distinct API messages in Claude Code transcript lines."""
    last: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for obj in _json_lines(lines):
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        model = str(msg.get("model") or "unknown")
        if model == "<synthetic>":
            continue
        key = (str(msg.get("id") or obj.get("uuid") or len(last)), str(obj.get("requestId") or ""))
        last[key] = (model, msg["usage"])
    t = TokenTotals()
    for model, u in last.values():
        cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        details = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
        t.calls += 1
        t.input_tokens += _int(u.get("input_tokens"))
        t.cache_read_tokens += _int(u.get("cache_read_input_tokens"))
        t.cache_write_tokens += _int(u.get("cache_creation_input_tokens"))
        t.cache_write_1h_tokens += _int(cc.get("ephemeral_1h_input_tokens"))
        t.output_tokens += _int(u.get("output_tokens"))
        t.reasoning_tokens += _int(details.get("thinking_tokens"))
        t.models[model] = t.models.get(model, 0) + 1
    return t


def claude_transcripts_for_cwd(cwd: str, *, config_dir: str | os.PathLike[str] | None = None) -> list[Path]:
    root = claude_projects_dir(config_dir)
    slug = claude_slug(cwd)
    exact = root / slug
    if exact.is_dir():
        return sorted(exact.glob("*.jsonl"))
    if len(slug) > CLAUDE_SLUG_MAX and root.is_dir():
        return sorted(p for d in root.glob(slug[:CLAUDE_SLUG_MAX] + "*") if d.is_dir() for p in d.glob("*.jsonl"))
    return []


@dataclass
class CrossCheck:
    """Transcript totals for a set of calls, and which calls had no transcript (reported, never guessed)."""
    totals: TokenTotals
    found: list[str]
    missing: list[str]
    files: int

    def as_dict(self) -> dict[str, Any]:
        return {"totals": self.totals.as_dict(), "calls_with_transcript": len(self.found),
                "calls_without_transcript": len(self.missing), "missing_cwds": self.missing[:20], "files": self.files}


def claude_usage_for_cwds(cwds: Iterable[str], *, config_dir: str | os.PathLike[str] | None = None) -> CrossCheck:
    t, found, missing, files = TokenTotals(), [], [], 0
    for cwd in dict.fromkeys(cwds):
        paths = claude_transcripts_for_cwd(cwd, config_dir=config_dir)
        if not paths:
            missing.append(cwd)
            continue
        found.append(cwd)
        files += len(paths)
        for p in paths:
            with p.open(encoding="utf-8", errors="replace") as fh:
                t.add(claude_usage_from_lines(fh))
    return CrossCheck(t, found, missing, files)


# ------------------------------------------------------------------------------------------------------------ Codex
def codex_sessions_dir(codex_home: str | os.PathLike[str] | None = None) -> Path:
    return Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


@dataclass
class CodexSession:
    path: Path
    session_id: str | None
    cwd: str | None
    started_at: str | None
    model: str | None
    totals: TokenTotals


def codex_session_from_lines(lines: Iterable[str], path: Path | None = None) -> CodexSession:
    sid = cwd = started = model = None
    t = TokenTotals()
    prev_total: dict[str, Any] | None = None
    for obj in _json_lines(lines):
        kind, p = obj.get("type"), obj.get("payload")
        if not isinstance(p, dict):
            continue
        if kind == "session_meta":
            sid, cwd, started = p.get("id") or p.get("session_id"), p.get("cwd"), p.get("timestamp") or obj.get("timestamp")
        elif kind == "turn_context":
            model = p.get("model") or model
        elif kind == "event_msg" and p.get("type") == "token_count":
            info = p.get("info")
            if not isinstance(info, dict) or not isinstance(info.get("last_token_usage"), dict):
                continue
            total = info.get("total_token_usage")
            if total is not None and total == prev_total:
                continue  # same cumulative total re-emitted: a duplicate event, not a new turn
            prev_total = total
            u = info["last_token_usage"]
            cached = _int(u.get("cached_input_tokens"))
            t.calls += 1
            t.input_tokens += max(0, _int(u.get("input_tokens")) - cached)
            t.cache_read_tokens += cached
            t.cache_write_tokens += _int(u.get("cache_write_input_tokens"))
            t.output_tokens += _int(u.get("output_tokens"))
            t.reasoning_tokens += _int(u.get("reasoning_output_tokens"))
    if model and t.calls:
        t.models[model] = t.calls
    return CodexSession(path or Path("-"), sid, cwd, started, model, t)


def _ts(v: Any) -> float | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v).timestamp()
    except ValueError:
        return None


def codex_usage(*, codex_home: str | os.PathLike[str] | None = None, since: float, until: float,
                calls: Iterable[tuple[str | None, str | None]], slack_s: float = 120.0) -> CrossCheck:
    """Sum the Codex rollouts of ``calls`` (pairs of thread id and cwd, either may be None) started within
    [since - slack, until + slack]. A rollout matches a call by session id or by realpath of its cwd; both are required
    as filters because other agents may share the same CODEX_HOME and a time window alone would count their sessions.
    A call with no matching rollout is reported as missing, never guessed."""
    want = [(tid or None, os.path.realpath(c) if c else None) for tid, c in calls]
    want_tid = {tid for tid, _ in want if tid}
    want_cwd = {c for _, c in want if c}
    t, seen_tid, seen_cwd, files = TokenTotals(), set(), set(), 0
    root = codex_sessions_dir(codex_home)
    if root.is_dir() and want:
        for path in root.rglob("rollout-*.jsonl"):
            try:
                if path.stat().st_mtime < since - slack_s:
                    continue
            except OSError:
                continue
            with path.open(encoding="utf-8", errors="replace") as fh:
                s = codex_session_from_lines(fh, path)
            cwd = os.path.realpath(s.cwd) if s.cwd else None
            by_id = bool(s.session_id and s.session_id in want_tid)
            if not (by_id or (cwd and cwd in want_cwd)):
                continue
            start = _ts(s.started_at)
            if not by_id and start is not None and not (since - slack_s <= start <= until + slack_s):
                continue  # a cwd match outside the window is another run's session; an exact id needs no window
            seen_tid.add(s.session_id)
            seen_cwd.add(cwd)
            files += 1
            t.add(s.totals)
    found, missing = [], []
    for tid, cwd in want:
        label = tid or cwd or "?"
        (found if (tid and tid in seen_tid) or (cwd and cwd in seen_cwd) else missing).append(label)
    return CrossCheck(t, found, missing, files)
