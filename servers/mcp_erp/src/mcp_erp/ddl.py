"""erp.db DDL = the erp.db block of ``contracts/connectors.sql`` (verbatim) + connector-private side tables.

The side tables carry facts the frozen block has no column for: a request fingerprint per idempotency key (so the
same key with different arguments is a CONFLICT, never a silent replay), the HITL approval that authorised a PO draft,
VOID audit, and DRAFT submittal patches that are not yet COMMITted.
"""
from __future__ import annotations

from amber_schemas.validate import contract_text

SIDE_TABLES = """
CREATE TABLE IF NOT EXISTS erp_idempotency (
  idempotency_key TEXT PRIMARY KEY,
  action          TEXT NOT NULL,
  request_hash    TEXT NOT NULL,
  result          TEXT NOT NULL CHECK (json_valid(result)),
  created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_approvals (
  po_number        TEXT PRIMARY KEY REFERENCES purchase_orders(po_number),
  hitl_approval_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_voids (
  po_number        TEXT PRIMARY KEY REFERENCES purchase_orders(po_number),
  idempotency_key  TEXT NOT NULL,
  reason           TEXT NOT NULL,
  voided_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submittal_drafts (
  idempotency_key TEXT PRIMARY KEY,
  submittal_id    TEXT NOT NULL REFERENCES submittals(submittal_id),
  patch           TEXT NOT NULL CHECK (json_valid(patch)),
  created_at      TEXT NOT NULL
);
-- Project directory: the non-vendor parties a submittal's ball can sit with (role -> sandbox address).
CREATE TABLE IF NOT EXISTS project_parties (
  role         TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  email        TEXT NOT NULL UNIQUE,
  status       TEXT NOT NULL CHECK (status IN ('ACTIVE','INACTIVE'))
);
-- E6 PO lifecycle (issue, supplier acknowledgment, amendment, delivery). The frozen purchase_orders row keeps the
-- current status (DRAFT | PENDING_APPROVAL = amended and awaiting re-issue | ISSUED | VOID); everything else is here.
CREATE TABLE IF NOT EXISTS po_versions (
  po_number     TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version       INTEGER NOT NULL CHECK (version >= 1),
  amount_usd    INTEGER NOT NULL CHECK (amount_usd > 0),
  terms         TEXT NOT NULL CHECK (json_valid(terms)),
  reason        TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  superseded_at TEXT,
  PRIMARY KEY (po_number, version)
);
-- One row per approval id ever used for a PO; an id is never reusable (not for another version, kind or PO).
CREATE TABLE IF NOT EXISTS po_authorizations (
  hitl_approval_id   TEXT PRIMARY KEY,
  po_number          TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version            INTEGER NOT NULL,
  kind               TEXT NOT NULL CHECK (kind IN ('DRAFT','ISSUE')),
  invalidated_at     TEXT,
  invalidated_reason TEXT
);
CREATE TABLE IF NOT EXISTS po_issues (
  po_number           TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version             INTEGER NOT NULL,
  idempotency_key     TEXT NOT NULL UNIQUE,
  hitl_approval_id    TEXT NOT NULL REFERENCES po_authorizations(hitl_approval_id),
  ordered_qty         INTEGER NOT NULL CHECK (ordered_qty > 0),
  as_of_date          TEXT NOT NULL,
  order_by_date       TEXT,
  required_on_site    TEXT,
  lead_time_days      INTEGER,
  issued_at           TEXT NOT NULL,
  PRIMARY KEY (po_number, version)
);
CREATE TABLE IF NOT EXISTS po_acks (
  ack_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key   TEXT NOT NULL UNIQUE,
  po_number         TEXT NOT NULL REFERENCES purchase_orders(po_number),
  acked_version     INTEGER NOT NULL,
  acked_amount      TEXT NOT NULL,
  acked_qty         INTEGER NOT NULL,
  acked_delivery_date TEXT NOT NULL,
  status            TEXT NOT NULL CHECK (status IN ('ACCEPTED','DISCREPANT','SUPERSEDED')),
  discrepancies     TEXT NOT NULL CHECK (json_valid(discrepancies)),
  citation          TEXT CHECK (citation IS NULL OR json_valid(citation)),
  recorded_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_deliveries (
  delivery_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key   TEXT NOT NULL UNIQUE,
  po_number         TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version           INTEGER NOT NULL,
  received_qty      INTEGER NOT NULL CHECK (received_qty >= 0),
  damaged_qty       INTEGER NOT NULL CHECK (damaged_qty >= 0),
  received_on       TEXT NOT NULL,
  note              TEXT NOT NULL DEFAULT '',
  citation          TEXT CHECK (citation IS NULL OR json_valid(citation)),
  recorded_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_exceptions (
  exception_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  po_number         TEXT NOT NULL REFERENCES purchase_orders(po_number),
  kind              TEXT NOT NULL CHECK (kind IN ('DAMAGE','OVER_DELIVERY','ACK_DISCREPANCY')),
  qty               INTEGER,
  detail            TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
  source_ref        TEXT,
  opened_at         TEXT NOT NULL,
  resolved_at       TEXT,
  resolution        TEXT
);
-- E6 PO lifecycle (issue, supplier acknowledgment, amendment, delivery). The frozen purchase_orders row keeps the
-- current status (DRAFT | PENDING_APPROVAL = amended and awaiting re-issue | ISSUED | VOID); everything else is here.
CREATE TABLE IF NOT EXISTS po_versions (
  po_number     TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version       INTEGER NOT NULL CHECK (version >= 1),
  amount_usd    INTEGER NOT NULL CHECK (amount_usd > 0),
  terms         TEXT NOT NULL CHECK (json_valid(terms)),
  reason        TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  superseded_at TEXT,
  PRIMARY KEY (po_number, version)
);
-- One row per approval id ever used for a PO; an id is never reusable (not for another version, kind or PO).
CREATE TABLE IF NOT EXISTS po_authorizations (
  hitl_approval_id   TEXT PRIMARY KEY,
  po_number          TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version            INTEGER NOT NULL,
  kind               TEXT NOT NULL CHECK (kind IN ('DRAFT','ISSUE')),
  invalidated_at     TEXT,
  invalidated_reason TEXT
);
CREATE TABLE IF NOT EXISTS po_issues (
  po_number           TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version             INTEGER NOT NULL,
  idempotency_key     TEXT NOT NULL UNIQUE,
  hitl_approval_id    TEXT NOT NULL REFERENCES po_authorizations(hitl_approval_id),
  ordered_qty         INTEGER NOT NULL CHECK (ordered_qty > 0),
  as_of_date          TEXT NOT NULL,
  order_by_date       TEXT,
  required_on_site    TEXT,
  lead_time_days      INTEGER,
  issued_at           TEXT NOT NULL,
  PRIMARY KEY (po_number, version)
);
CREATE TABLE IF NOT EXISTS po_acks (
  ack_id              INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key     TEXT NOT NULL UNIQUE,
  po_number           TEXT NOT NULL REFERENCES purchase_orders(po_number),
  acked_version       INTEGER NOT NULL,
  acked_amount        TEXT NOT NULL,
  acked_qty           INTEGER NOT NULL,
  acked_delivery_date TEXT NOT NULL,
  status              TEXT NOT NULL CHECK (status IN ('ACCEPTED','DISCREPANT','SUPERSEDED')),
  discrepancies       TEXT NOT NULL CHECK (json_valid(discrepancies)),
  citation            TEXT CHECK (citation IS NULL OR json_valid(citation)),
  recorded_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_deliveries (
  delivery_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key   TEXT NOT NULL UNIQUE,
  po_number         TEXT NOT NULL REFERENCES purchase_orders(po_number),
  version           INTEGER NOT NULL,
  received_qty      INTEGER NOT NULL CHECK (received_qty >= 0),
  damaged_qty       INTEGER NOT NULL CHECK (damaged_qty >= 0),
  received_on       TEXT NOT NULL,
  note              TEXT NOT NULL DEFAULT '',
  citation          TEXT CHECK (citation IS NULL OR json_valid(citation)),
  recorded_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS po_exceptions (
  exception_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  po_number         TEXT NOT NULL REFERENCES purchase_orders(po_number),
  kind              TEXT NOT NULL CHECK (kind IN ('DAMAGE','OVER_DELIVERY','ACK_DISCREPANCY')),
  qty               INTEGER,
  detail            TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
  source_ref        TEXT,
  opened_at         TEXT NOT NULL,
  resolved_at       TEXT,
  resolution        TEXT
);
CREATE TABLE IF NOT EXISTS erp_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def erp_block() -> str:
    sql = contract_text("connectors.sql")
    return sql[sql.index("-- ---------------- erp.db"):sql.index("-- ---------------- mail.db")]


def erp_ddl() -> str:
    return erp_block() + SIDE_TABLES
