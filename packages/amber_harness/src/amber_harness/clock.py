"""Injectable clock (E-14). All persisted times are UTC ISO-8601 strings."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class SimClock:
    """Manually advanced clock for evals ("days of vendor mail in seconds")."""

    def __init__(self, start: datetime | str = "2026-12-01T09:00:00Z") -> None:
        self._t = parse_iso(start) if isinstance(start, str) else start

    def now(self) -> datetime:
        return self._t

    def advance(self, **kw: float) -> datetime:
        self._t = self._t + timedelta(**kw)
        return self._t


class FileClock:
    """A clock a DIFFERENT process can advance ("advance N days" from the demo-control service or a test driver).

    The file holds JSON: ``{"now": <iso>}`` (absolute, fully deterministic) or ``{"offset_seconds": N}`` (real time
    plus N seconds, so an idle demo still ticks). It is re-read on every ``now()``; a missing file means real time."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def now(self) -> datetime:
        d = self._read()
        if d.get("now"):
            return parse_iso(d["now"])
        return datetime.now(UTC) + timedelta(seconds=float(d.get("offset_seconds", 0)))


def advance_clock_file(path: str | Path, **kw: float) -> datetime:
    """Advance a ``FileClock`` file by ``days=``/``hours=``/... (atomic replace) and return the new time."""
    p = Path(path)
    clock = FileClock(p)
    d = clock._read()
    delta = timedelta(**kw)
    if d.get("now"):
        d["now"] = iso(parse_iso(d["now"]) + delta)
    else:
        d["offset_seconds"] = float(d.get("offset_seconds", 0)) + delta.total_seconds()
    tmp = p.with_suffix(p.suffix + ".tmp")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(d))
    os.replace(tmp, p)
    return clock.now()
