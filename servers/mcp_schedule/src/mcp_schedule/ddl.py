"""schedule.db DDL = the schedule.db block of ``contracts/connectors.sql`` (verbatim) + connector-private side tables."""
from __future__ import annotations

from amber_schemas.validate import contract_text

SIDE_TABLES = """
CREATE TABLE IF NOT EXISTS sched_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS package_tasks (
  package_alias TEXT PRIMARY KEY,                     -- any alias of the canonical package (spec / drawing / quote / erp / p6)
  task_code     TEXT NOT NULL REFERENCES sched_tasks(task_code),
  alias_source  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_proposals (
  proposal_id     TEXT PRIMARY KEY,
  task_code       TEXT NOT NULL REFERENCES sched_tasks(task_code),
  forecast_hash   TEXT NOT NULL,
  proposed_finish TEXT NOT NULL,
  basis           TEXT NOT NULL,
  citation_ids    TEXT NOT NULL CHECK (json_valid(citation_ids)),
  status          TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','APPLIED','DISCARDED')),
  created_at      TEXT NOT NULL,
  UNIQUE (task_code, forecast_hash)
);
CREATE TABLE IF NOT EXISTS proposal_keys (
  idempotency_key TEXT PRIMARY KEY,
  proposal_id     TEXT NOT NULL REFERENCES schedule_proposals(proposal_id)
);
"""


def schedule_block() -> str:
    sql = contract_text("connectors.sql")
    return sql[sql.index("-- ---------------- schedule.db"):]


def schedule_ddl() -> str:
    return schedule_block() + SIDE_TABLES
