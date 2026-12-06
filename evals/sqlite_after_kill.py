"""Read a SQLite file that a just-killed process was writing.

On Windows a hard-killed writer's WAL/-shm can stay locked for a moment, and the next read from another connection
fails with ``sqlite3.OperationalError: disk I/O error``. Seen in evals/test_r1_call_trace.py and
evals/test_r1_days_scenario.py. Use these helpers for every test read that follows a ``hard_kill``: they retry on
OperationalError only, bounded, and re-raise the last error. Queries and assertions stay unchanged.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

ATTEMPTS = 50
DELAY_S = 0.1


def retry_locked(fn: Callable[[], T], *, attempts: int = ATTEMPTS, delay_s: float = DELAY_S) -> T:
    for n in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError:
            if n == attempts - 1:
                raise
            time.sleep(delay_s)
    raise AssertionError("unreachable")


def connect_ro(path: Path) -> sqlite3.Connection:
    """Read-only connection that has already completed one read (so the post-kill lock has cleared)."""
    def _open() -> sqlite3.Connection:
        c = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        try:
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        except sqlite3.OperationalError:
            c.close()
            raise
        c.row_factory = sqlite3.Row
        return c
    return retry_locked(_open)
