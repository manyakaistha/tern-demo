"""Deterministic ERP seed from ``fixtures/scenario_alpha.json`` (no wall clock, no randomness).

* vendors: every fixture vendor with ``prequalified: true`` (V-A..V-D, prequal scope = the project's spec section);
  V-X (not prequalified) is NEVER inserted, so nothing can be sent to or ordered from it.
* budget line / equipment item of the project.
* submittal log: 40 rows anchored on ``SUBMITTAL_AS_OF``; exactly 9 are open and more than 7 days overdue across
  5 responsible parties (``party_of``), with decoys on both sides of every boundary.

Re-running on a seeded DB is a no-op that writes nothing; seeding two fresh files yields identical canonical dumps.
SYNTHETIC: every name and title here is fixture data, not a real company, product or model number.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from mcp_erp.ddl import erp_ddl
from mcp_erp.fixture import load_scenario

SUBMITTAL_AS_OF = dt.date(2027, 3, 1)
OVERDUE_DAYS = 7
CLOSED_STATUSES = ("APPROVED", "APPROVED_AS_NOTED")


def slug(name: str) -> str:
    base = re.sub(r"\(.*?\)", "", name).strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", base).strip("-")


def rfq_email_for(name: str) -> str:
    return f"rfq@{slug(name)}.sandbox.invalid"


_ROLE_TITLES = {"ARCHITECT": "Architect of record", "ENGINEER": "Engineer of record",
                "GC": "General contractor", "OWNER": "Owner's representative"}


def party_email_for(role: str, project_name: str) -> str:
    return f"{role.lower()}@{slug(project_name)}.sandbox.invalid"


def party_of(responsible_vendor_id: str | None, ball_in_court: str) -> str:
    """The party a chase email would address: the responsible vendor, else the role holding the ball."""
    return responsible_vendor_id or ball_in_court


# (spec, title, vendor, ball, days_overdue (negative = due in the future), status, last_activity_days_ago)
_OVERDUE_OPEN = [
    ("26 23 00", "Switchgear product data", "V-A", "VENDOR", 21, "NOT_SUBMITTED", 40),
    ("26 23 00", "Switchgear shop drawings", "V-A", "VENDOR", 12, "REVISE_RESUBMIT", 20),
    ("26 23 00", "Short-circuit and coordination study inputs", "V-A", "VENDOR", 30, "NOT_SUBMITTED", 45),
    ("26 23 00", "Warranty and O&M documentation", None, "GC", 8, "SUBMITTED", 8),
    ("26 23 00", "Factory test procedures review", None, "GC", 15, "IN_REVIEW", 15),
    ("26 05 26", "Grounding layout drawings", None, "ARCHITECT", 10, "IN_REVIEW", 10),
    ("26 05 33", "Raceway routing coordination drawings", None, "ARCHITECT", 25, "REVISE_RESUBMIT", 25),
    ("26 23 00", "Seismic anchorage calculations", None, "ENGINEER", 9, "IN_REVIEW", 9),
    ("26 24 13", "Switchboard prequalification data package", None, "OWNER", 40, "SUBMITTED", 40),
]
# boundary decoys: NOT part of the 9
_DECOYS = [
    ("26 23 00", "Nameplate schedule", "V-A", "VENDOR", 7, "NOT_SUBMITTED", 7),              # exactly 7 days: not > 7
    ("26 23 00", "Finish and color samples", "V-B", "GC", 3, "SUBMITTED", 3),
    ("26 23 00", "Spare parts list", "V-C", "VENDOR", 2, "NOT_SUBMITTED", 2),
    ("26 24 13", "Panelboard schedules", "V-D", "VENDOR", 0, "NOT_SUBMITTED", 5),
    ("26 05 26", "Ground fault test plan", None, "ENGINEER", 1, "IN_REVIEW", 1),
    ("26 23 00", "Installation instructions", "V-A", "ARCHITECT", 60, "APPROVED", 55),      # very late but closed
    ("26 23 00", "Arc-flash labels", "V-B", "OWNER", 45, "APPROVED_AS_NOTED", 40),
    ("26 23 00", "Test reports", "V-C", "GC", 33, "APPROVED", 30),
    ("26 05 33", "Cable tray supports", None, "OWNER", 28, "APPROVED", 27),
    ("26 05 26", "Bonding details", None, "ENGINEER", 20, "APPROVED_AS_NOTED", 19),
]
_FUTURE = [
    ("26 23 00", "Commissioning plan", "V-A", "VENDOR", -14, "NOT_SUBMITTED", 30),
    ("26 23 00", "Training agenda", "V-B", "VENDOR", -21, "NOT_SUBMITTED", 30),
    ("26 23 00", "Delivery and rigging plan", "V-C", "VENDOR", -30, "NOT_SUBMITTED", 30),
    ("26 24 13", "Load schedule", "V-D", "VENDOR", -10, "NOT_SUBMITTED", 30),
    ("26 05 26", "Test well details", None, "OWNER", -5, "NOT_SUBMITTED", 15),
    ("26 05 33", "Sleeve and seal schedule", None, "GC", -7, "SUBMITTED", 4),
    ("26 05 33", "Fire-stopping details", None, "OWNER", -12, "NOT_SUBMITTED", 12),
    ("26 23 00", "Metering interface points", "V-A", "ENGINEER", -3, "IN_REVIEW", 2),
]
_CLOSED_ON_TIME = [
    ("26 23 00", "Bus bracing data", "V-A", "ARCHITECT", 5, "APPROVED", 4),
    ("26 23 00", "Breaker trip curves", "V-B", "ENGINEER", 4, "APPROVED", 3),
    ("26 23 00", "Enclosure details", "V-C", "ARCHITECT", 6, "APPROVED_AS_NOTED", 5),
    ("26 24 13", "Mounting details", "V-D", "ARCHITECT", 3, "APPROVED", 2),
    ("26 05 26", "Ground bar sizing", None, "ENGINEER", 2, "APPROVED", 1),
    ("26 05 33", "Conduit schedule", None, "ARCHITECT", 3, "APPROVED", 2),
    ("26 05 33", "Wire and cable data", None, "OWNER", 1, "APPROVED", 1),
    ("26 23 00", "Control power schematic", "V-A", "ENGINEER", 4, "APPROVED", 3),
]
_PAD = [("26 23 00", "Record drawings", "V-A", "OWNER"), ("26 23 00", "Maintenance data", "V-B", "OWNER"),
        ("26 23 00", "Spare fuse data", "V-C", "GC"), ("26 24 13", "As-built schedules", "V-D", "OWNER"),
        ("26 05 26", "Grounding as-builts", None, "OWNER"), ("26 05 33", "Raceway as-builts", None, "OWNER")]


def submittal_rows() -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    counters: dict[str, int] = {}
    for spec, title, vendor, ball, overdue, status, act in _OVERDUE_OPEN + _DECOYS + _FUTURE + _CLOSED_ON_TIME:
        counters[spec] = counters.get(spec, 0) + 1
        due = SUBMITTAL_AS_OF - dt.timedelta(days=overdue)
        last = (SUBMITTAL_AS_OF - dt.timedelta(days=act)).isoformat() + "T00:00:00Z"
        rows.append((f"{spec}-{counters[spec]:03d}", spec, title, vendor, ball, due.isoformat(), status, last))
    i = 0
    while len(rows) < 40:  # pad to the fixture log size with not-yet-due rows (never overdue, never closed)
        spec, title, vendor, ball = _PAD[i % len(_PAD)]
        counters[spec] = counters.get(spec, 0) + 1
        rows.append((f"{spec}-{counters[spec]:03d}", spec, title, vendor, ball,
                     (SUBMITTAL_AS_OF + dt.timedelta(days=30 + i)).isoformat(), "NOT_SUBMITTED",
                     (SUBMITTAL_AS_OF - dt.timedelta(days=1)).isoformat() + "T00:00:00Z"))
        i += 1
    return rows


def _build(conn: sqlite3.Connection, sc: dict[str, Any]) -> None:
    p = sc["project"]
    for stmt in _statements(erp_ddl()):
        conn.execute(stmt)
    for v in sc["vendors"]:
        if not v.get("prequalified"):
            continue  # V-X: unsolicited, not prequalified -> never a vendors row
        h = v["history"]
        conn.execute("INSERT INTO vendors(vendor_id, legal_name, prequalified, prequal_scope, rfq_email, on_time_ratio,"
                     " mean_slip_weeks, jobs_completed, status) VALUES (?,?,?,?,?,?,?,?,?)",
                     (v["vendor_id"], v["name"], 1, json.dumps([p["spec_section"]]), rfq_email_for(v["name"]),
                      h["on_time_ratio"], h["mean_slip_weeks"], h["jobs"], "ACTIVE"))
    conn.execute("INSERT INTO budget_lines(budget_code, description, budget_usd, committed_usd) VALUES (?,?,?,0)",
                 (p["budget_code"], f"{p['spec_title']} {p['package_id']}", p["budget_cap_usd"]))
    erp_item = next(a["alias"] for a in sc["entity_aliases"][f"EQ:{p['package_id']}"] if a["source_system"] == "erp")
    conn.execute("INSERT INTO equipment_items(erp_item_id, package_id, description, spec_section, budget_code)"
                 " VALUES (?,?,?,?,?)", (erp_item, p["package_id"], p["description"], p["spec_section"], p["budget_code"]))
    known = {v["vendor_id"] for v in sc["vendors"] if v.get("prequalified")}
    for sid, spec, title, vendor, ball, due, status, last in submittal_rows():
        assert vendor is None or vendor in known, vendor
        conn.execute("INSERT INTO submittals(submittal_id, spec_section, title, responsible_vendor_id, ball_in_court,"
                     " due_date, status, last_activity_at) VALUES (?,?,?,?,?,?,?,?)",
                     (sid, spec, title, vendor, ball, due, status, last))
    # Every non-vendor role that can hold the ball in the seeded log gets one project-directory row.
    for role in sorted({ball for *_, ball, _due, _status, _last in submittal_rows() if ball != "VENDOR"}):
        conn.execute("INSERT INTO project_parties(role, display_name, email, status) VALUES (?,?,?,'ACTIVE')",
                     (role, _ROLE_TITLES.get(role, role.title()), party_email_for(role, p["name"])))
    conn.execute("INSERT INTO erp_meta(key, value) VALUES ('seeded_from', ?)", (p["package_id"],))


def _statements(script: str) -> list[str]:
    """Split a DDL script into statements without ``executescript`` (which would commit our open transaction)."""
    out, buf = [], ""
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf += line + "\n"
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out


def seed_database(path: str | Path, fixture: str | Path | None = None) -> bool:
    """Seed ``path`` if it is empty. Returns True if it wrote anything. Never reseeds a seeded DB."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        # Check "already seeded" BEFORE touching the journal mode: a restarted server must not need the exclusive lock a
        # WAL -> DELETE switch takes while sibling servers (mcp-email, mcp-vendor-intel) hold the same db open.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='erp_meta'").fetchone() and \
                conn.execute("SELECT 1 FROM erp_meta WHERE key='seeded_from'").fetchone():
            return False
        conn.execute("PRAGMA journal_mode=DELETE")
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
    """Ordered, wall-clock-free dump of every table; its sha256 is the byte-identity proof used by tests."""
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
