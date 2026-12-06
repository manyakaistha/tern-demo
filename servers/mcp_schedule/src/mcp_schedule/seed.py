"""Deterministic schedule seed: 60 P6-shaped tasks (``network.py``) anchored on ``scenario_alpha.json``.

``total_float_days`` and the early/late dates are COMPUTED by the CPM pass (``cpm.py``) at seed time, never typed in.
Every alias of the project's equipment package (spec / drawing schedule / vendor quotes / ERP / P6) resolves to the P6
task; the Phase-3 distractor (``SWGR-2B``) is deliberately NOT mapped. Re-seeding a seeded DB writes nothing.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from mcp_schedule import cpm, network
from mcp_schedule.ddl import schedule_ddl
from mcp_schedule.fixture import load_scenario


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


def _build(conn: sqlite3.Connection, sc: dict[str, Any]) -> None:
    p = sc["project"]
    data_date = date.fromisoformat(p["rfq_issue_date"])
    tasks = network.task_dicts(p["required_on_site_date"])
    rels = network.rel_dicts()
    assert len(tasks) == 60, len(tasks)
    computed = cpm.compute(tasks, rels, data_date)
    for stmt in _statements(schedule_ddl()):
        conn.execute(stmt)
    for code in sorted(tasks):
        t, r = tasks[code], computed[code]
        conn.execute("INSERT INTO sched_tasks(task_code, task_name, wbs, duration_days, constraint_type, constraint_date,"
                     " early_start, early_finish, late_start, late_finish, total_float_days, is_long_lead)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (code, t["task_name"], t["wbs"], t["duration_days"], t["constraint_type"], t["constraint_date"],
                      r["early_start"], r["early_finish"], r["late_start"], r["late_finish"], r["total_float_days"],
                      t["is_long_lead"]))
    for r in sorted(rels, key=lambda x: (x["pred"], x["succ"])):
        conn.execute("INSERT INTO sched_relationships(pred_task_code, succ_task_code, rel_type, lag_days) VALUES (?,?,?,?)",
                     (r["pred"], r["succ"], r["rel_type"], r["lag_days"]))
    aliases = sc["entity_aliases"][f"EQ:{p['package_id']}"]
    p6 = next(a["alias"] for a in aliases if a["source_system"] == "p6")
    assert p6 in tasks, p6
    for a in aliases:
        conn.execute("INSERT INTO package_tasks(package_alias, task_code, alias_source) VALUES (?,?,?)",
                     (a["alias"], p6, a["source_system"]))
    conn.execute("INSERT INTO sched_meta(key, value) VALUES ('data_date', ?)", (data_date.isoformat(),))
    conn.execute("INSERT INTO sched_meta(key, value) VALUES ('seeded_from', ?)", (p["package_id"],))


def seed_database(path: str | Path, fixture: str | Path | None = None) -> bool:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sched_meta'").fetchone() and \
                conn.execute("SELECT 1 FROM sched_meta WHERE key='seeded_from'").fetchone():
            return False
        conn.execute("BEGIN")
        try:
            _build(conn, load_scenario(fixture))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return True
    finally:
        conn.close()


def canonical_dump(path: str | Path) -> str:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = []
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                                    " ORDER BY name").fetchall():
            rows = conn.execute(f"SELECT * FROM {name}").fetchall()  # noqa: S608 - names come from sqlite_master
            out.append({"table": name, "rows": sorted(json.dumps(r, default=str) for r in rows)})
        return json.dumps(out, sort_keys=True)
    finally:
        conn.close()


def dump_sha256(path: str | Path) -> str:
    return hashlib.sha256(canonical_dump(path).encode()).hexdigest()
