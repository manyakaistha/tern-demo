-- =====================================================================
-- Sandbox enterprise systems (SQLite) behind the demo connectors.
-- Each block = one system of record with its OWN db file, so connectors
-- cannot cheat by reading harness tables:
--   erp.db       -> mcp-erp        (vendors, budget, RFQs, quotes, POs, submittal log)
--   mail.db      -> mcp-email      (local SMTP/IMAP-like inbox simulator)
--   schedule.db  -> mcp-schedule   (P6-shaped tasks + relationships)
-- Verified by tools/verify_blueprint.py check 1.
-- =====================================================================

-- ---------------- erp.db ----------------
CREATE TABLE IF NOT EXISTS vendors (
  vendor_id      TEXT PRIMARY KEY,                    -- 'V-A'
  legal_name     TEXT NOT NULL,
  prequalified   INTEGER NOT NULL CHECK (prequalified IN (0,1)),
  prequal_scope  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(prequal_scope)), -- ["26 23 00","26 24 13"]
  rfq_email      TEXT NOT NULL,
  on_time_ratio  REAL CHECK (on_time_ratio BETWEEN 0 AND 1),
  mean_slip_weeks REAL,
  jobs_completed INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','HOLD','BLOCKED'))
);
CREATE TABLE IF NOT EXISTS budget_lines (
  budget_code    TEXT PRIMARY KEY,                    -- '26-2300-002'
  description    TEXT NOT NULL,
  budget_usd     INTEGER NOT NULL CHECK (budget_usd >= 0),
  committed_usd  INTEGER NOT NULL DEFAULT 0 CHECK (committed_usd >= 0)
);
CREATE TABLE IF NOT EXISTS equipment_items (
  erp_item_id    TEXT PRIMARY KEY,                    -- 'EQ-26-2300-002'
  package_id     TEXT NOT NULL,                       -- 'SWG-480V-DC02'
  description    TEXT NOT NULL,
  spec_section   TEXT NOT NULL,
  budget_code    TEXT NOT NULL REFERENCES budget_lines(budget_code)
);
CREATE TABLE IF NOT EXISTS rfq_packages (
  rfq_id         TEXT PRIMARY KEY,                    -- 'RFQ-DC02-2604'
  erp_item_id    TEXT NOT NULL REFERENCES equipment_items(erp_item_id),
  issued_at      TEXT,
  bid_due_at     TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','ISSUED','CLOSED','AWARDED','CANCELLED'))
);
CREATE TABLE IF NOT EXISTS rfq_invitations (
  rfq_id         TEXT NOT NULL REFERENCES rfq_packages(rfq_id),
  vendor_id      TEXT NOT NULL REFERENCES vendors(vendor_id),
  sent_message_id TEXT,                               -- links to mail.db
  response       TEXT NOT NULL DEFAULT 'PENDING' CHECK (response IN ('PENDING','QUOTED','NO_BID','NO_RESPONSE')),
  PRIMARY KEY (rfq_id, vendor_id)
);
CREATE TABLE IF NOT EXISTS quotes (
  quote_id       TEXT PRIMARY KEY,                    -- 'Q-V-B-B'
  rfq_id         TEXT NOT NULL REFERENCES rfq_packages(rfq_id),
  vendor_id      TEXT NOT NULL REFERENCES vendors(vendor_id),
  rev            TEXT NOT NULL,
  artifact_id    TEXT NOT NULL,                       -- sha256 of source doc in vault
  leveled_total_usd INTEGER,
  superseded_by  TEXT REFERENCES quotes(quote_id),
  received_at    TEXT NOT NULL,
  UNIQUE (rfq_id, vendor_id, rev)
);
CREATE TABLE IF NOT EXISTS purchase_orders (
  po_number      TEXT PRIMARY KEY,                    -- assigned by ERP: 'PO-DC02-000123'
  idempotency_key TEXT NOT NULL UNIQUE,               -- connector-side dedupe of create_po_draft
  vendor_id      TEXT NOT NULL REFERENCES vendors(vendor_id),
  erp_item_id    TEXT NOT NULL REFERENCES equipment_items(erp_item_id),
  budget_code    TEXT NOT NULL REFERENCES budget_lines(budget_code),
  amount_usd     INTEGER NOT NULL CHECK (amount_usd > 0),
  status         TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','PENDING_APPROVAL','ISSUED','VOID')),
  terms          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(terms)),
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  issued_at      TEXT
);
CREATE TABLE IF NOT EXISTS submittals (                -- powers job type #2: 'chase_late_submittals'
  submittal_id   TEXT PRIMARY KEY,                    -- '26 23 00-001'
  spec_section   TEXT NOT NULL,
  title          TEXT NOT NULL,
  responsible_vendor_id TEXT REFERENCES vendors(vendor_id),
  ball_in_court  TEXT NOT NULL CHECK (ball_in_court IN ('VENDOR','GC','ARCHITECT','ENGINEER','OWNER')),
  due_date       TEXT NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('NOT_SUBMITTED','SUBMITTED','IN_REVIEW','APPROVED','APPROVED_AS_NOTED','REVISE_RESUBMIT','REJECTED')),
  last_activity_at TEXT
);

-- ---------------- mail.db (inbox simulator) ----------------
CREATE TABLE IF NOT EXISTS mail_messages (
  message_id     TEXT PRIMARY KEY,                    -- RFC 5322 Message-ID
  idempotency_key TEXT UNIQUE,                        -- set on OUTBOUND sends; provider-side dedupe
  thread_id      TEXT NOT NULL,
  in_reply_to    TEXT,
  direction      TEXT NOT NULL CHECK (direction IN ('OUTBOUND','INBOUND')),
  from_addr      TEXT NOT NULL,
  to_addrs       TEXT NOT NULL CHECK (json_valid(to_addrs)),
  subject        TEXT NOT NULL,
  body_text      TEXT NOT NULL,
  attachments    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(attachments)), -- [{"filename","sha256","mime"}]
  deliver_at_sim_day REAL,                            -- scheduled delivery for scripted vendor replies
  delivered      INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0,1)),
  webhook_attempts INTEGER NOT NULL DEFAULT 0          -- simulator re-delivers to test dedupe
);
CREATE INDEX IF NOT EXISTS ix_mail_thread ON mail_messages(thread_id);

-- ---------------- schedule.db (P6-shaped) ----------------
CREATE TABLE IF NOT EXISTS sched_tasks (
  task_code      TEXT PRIMARY KEY,                    -- 'PR-SWGR-2A-DLV'
  task_name      TEXT NOT NULL,
  wbs            TEXT NOT NULL,
  duration_days  INTEGER NOT NULL CHECK (duration_days >= 0),
  constraint_type TEXT CHECK (constraint_type IN ('FINISH_ON_OR_BEFORE','START_ON_OR_AFTER','MANDATORY_FINISH')),
  constraint_date TEXT,
  early_start    TEXT, early_finish TEXT, late_start TEXT, late_finish TEXT,
  total_float_days INTEGER,                           -- computed by mcp-schedule CPM pass, never typed in
  is_long_lead   INTEGER NOT NULL DEFAULT 0 CHECK (is_long_lead IN (0,1))
);
CREATE TABLE IF NOT EXISTS sched_relationships (
  pred_task_code TEXT NOT NULL REFERENCES sched_tasks(task_code),
  succ_task_code TEXT NOT NULL REFERENCES sched_tasks(task_code),
  rel_type       TEXT NOT NULL DEFAULT 'FS' CHECK (rel_type IN ('FS','SS','FF','SF')),
  lag_days       INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (pred_task_code, succ_task_code)
);
