"""The vault has no fixture-derived rows (artifacts arrive through ``vault_put``); the seed is the empty schema,
written deterministically so two fresh files are byte-identical. Never touches a DB that already has the marker."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from mcp_vault.ddl import DDL


def seed_database(path: str | Path) -> bool:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='vault_meta'").fetchone():
            return False
        conn.execute("BEGIN")
        for stmt in _statements(DDL):
            conn.execute(stmt)
        conn.execute("INSERT INTO vault_meta(key, value) VALUES ('schema', 'artifacts/1')")
        conn.execute("COMMIT")
        return True
    finally:
        conn.close()


def _statements(script: str) -> list[str]:
    out, buf = [], ""
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf += line + "\n"
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out
