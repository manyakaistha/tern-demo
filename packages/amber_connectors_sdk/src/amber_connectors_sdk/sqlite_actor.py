"""Single-owner SQLite actor (blueprint E-46).

One dedicated OS thread creates and exclusively owns the ``sqlite3`` connection; every access is
submitted to that thread and awaited from asyncio. Consequences:

* MCP tools and node handlers stay ``async`` and never touch SQLite from a worker thread;
* all writes are serialized (single writer), so ``BEGIN IMMEDIATE`` never contends in-process;
* using the raw connection from any other thread raises ``sqlite3.ProgrammingError``
  (``check_same_thread=True``), which ``tests`` assert.

Pragmas follow ``harness.sql``: WAL, ``synchronous=FULL`` (a committed event survives power loss,
not only ``kill -9``), foreign keys on, ``busy_timeout=5000`` (other *processes* may read).
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypeVar

R = TypeVar("R")


class SqliteActor:
    def __init__(self, path: str | Path, *, init_sql: str | None = None, name: str = "db") -> None:
        self.path = str(path)
        self.name = name
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"sqlite-{name}")
        self._conn: sqlite3.Connection | None = None
        self._owner: threading.Thread | None = None
        self._ex.submit(self._open, init_sql).result()

    def _open(self, init_sql: str | None) -> None:
        c = sqlite3.connect(self.path, isolation_level=None, check_same_thread=True)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=5000")
        if init_sql:
            c.executescript(init_sql)
        self._conn = c
        self._owner = threading.current_thread()

    @property
    def raw_connection(self) -> sqlite3.Connection:
        """For tests only: proves foreign-thread use is refused."""
        assert self._conn is not None
        return self._conn

    def _run_tx(self, fn: Callable[[sqlite3.Connection], R]) -> R:
        assert threading.current_thread() is self._owner, "SQLite touched off its owner thread"
        c = self._conn
        assert c is not None
        c.execute("BEGIN IMMEDIATE")
        try:
            out = fn(c)
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
        return out

    def _run_read(self, fn: Callable[[sqlite3.Connection], R]) -> R:
        assert threading.current_thread() is self._owner, "SQLite touched off its owner thread"
        assert self._conn is not None
        return fn(self._conn)

    async def tx(self, fn: Callable[[sqlite3.Connection], R]) -> R:
        """Run ``fn(conn)`` inside one ``BEGIN IMMEDIATE`` transaction on the owner thread."""
        return await asyncio.get_running_loop().run_in_executor(self._ex, self._run_tx, fn)

    async def read(self, fn: Callable[[sqlite3.Connection], R]) -> R:
        return await asyncio.get_running_loop().run_in_executor(self._ex, self._run_read, fn)

    def close(self) -> None:
        def _close() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
        try:
            self._ex.submit(_close).result()
        finally:
            self._ex.shutdown(wait=True)
