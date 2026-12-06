-- =====================================================================
-- Amber Computer :: durable harness store  (SQLite 3.45+ dialect, WAL)
-- Verified by tools/verify_blueprint.py (creates it in-memory, inserts
-- sample rows, exercises the idempotency + dedupe + lease constraints).
-- Postgres port: TEXT json -> JSONB, INTEGER PK AUTOINCREMENT -> BIGSERIAL,
-- TEXT timestamps -> TIMESTAMPTZ, json_valid() CHECKs dropped. [Postgres DDL untested]
--
-- Connection pragmas (set by harness/store.py on every connect):
--   PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;
--   PRAGMA busy_timeout=5000;
-- synchronous=FULL (not NORMAL) so a committed event survives power loss,
-- not only process kill -9.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. jobs: one row per procurement mission (a "run")
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS jobs (
  job_id            TEXT PRIMARY KEY,                 -- 'job_' + ULID
  tenant_id         TEXT NOT NULL DEFAULT 'default',
  client_request_id TEXT,                             -- idempotent create_procurement_job
  goal_text         TEXT NOT NULL,                    -- verbatim NL goal
  goal_spec         TEXT NOT NULL CHECK (json_valid(goal_spec)),  -- GoalSpec (typed constraints)
  status            TEXT NOT NULL DEFAULT 'PLANNING' CHECK (status IN
                    ('PLANNING','RUNNING','WAITING_EXTERNAL','WAITING_HUMAN',
                     'SUCCEEDED','FAILED','CANCELLED','BUDGET_EXCEEDED')),
  plan_version      INTEGER NOT NULL DEFAULT 0,       -- bumps on every replan
  last_event_seq    INTEGER NOT NULL DEFAULT 0,       -- high-water mark folded into state
  max_usd           REAL    NOT NULL DEFAULT 5.00,    -- cost-runaway guard (per job)
  max_llm_calls     INTEGER NOT NULL DEFAULT 200,     -- loop guard
  spent_usd         REAL    NOT NULL DEFAULT 0,
  llm_calls         INTEGER NOT NULL DEFAULT 0,
  created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (tenant_id, client_request_id)
);

-- ---------------------------------------------------------------------
-- 2. event_log: append-only source of truth. State = fold(events).
--    Inbound webhooks/emails are deduped by dedupe_key (UNIQUE).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_log (
  seq           INTEGER PRIMARY KEY AUTOINCREMENT,    -- global total order
  job_id        TEXT NOT NULL REFERENCES jobs(job_id),
  event_type    TEXT NOT NULL,                        -- see EVENT TYPES below
  node_id       TEXT,                                 -- emitting/affected node, if any
  payload       TEXT NOT NULL CHECK (json_valid(payload)),
  dedupe_key    TEXT,                                 -- e.g. 'email:<Message-ID>' / 'hitl:<id>:<decision_nonce>'
  causation_seq INTEGER REFERENCES event_log(seq),    -- which event caused this one
  actor         TEXT NOT NULL DEFAULT 'system',       -- system | agent:<node> | human:<user> | vendor:<id>
  plan_version  INTEGER NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (job_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS ix_event_job_seq ON event_log(job_id, seq);
-- EVENT TYPES (closed set, validated in code):
--  JOB_CREATED, PLAN_COMPILED, PLAN_REVISED, NODE_READY, NODE_STARTED,
--  NODE_SUCCEEDED, NODE_FAILED, NODE_RETRY_SCHEDULED, NODE_INVALIDATED,
--  NODE_WAITING, NODE_WOKEN, SIDE_EFFECT_PREPARED, SIDE_EFFECT_COMMITTED,
--  SIDE_EFFECT_COMPENSATED, ARTIFACT_INGESTED, ARTIFACT_SUPERSEDED,
--  EXTERNAL_EVENT_RECEIVED, HITL_OPENED, HITL_RESOLVED, CONSTRAINT_CHANGED,
--  BUDGET_WARNING, BUDGET_EXCEEDED, MCP_CALL_STARTED, MCP_CALL_INTERRUPTED,
--  JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED

-- ---------------------------------------------------------------------
-- 3. dag_nodes + dag_edges: the typed execution graph (per plan_version)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dag_nodes (
  job_id            TEXT NOT NULL REFERENCES jobs(job_id),
  node_id           TEXT NOT NULL,                    -- stable, e.g. 'level_bids', 'rfq_send:V-B'
  node_type         TEXT NOT NULL,                    -- registry key, e.g. 'bid_leveler.level'
  status            TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN
                    ('PENDING','READY','RUNNING','WAITING','SUCCEEDED','FAILED',
                     'STALE','SATISFIED','SKIPPED','CANCELLED')),
  params            TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(params)),
  input_fingerprint TEXT,       -- sha256 over sorted (input artifact_id@version, params, constraint subset)
  output_ref        TEXT,       -- artifact_id of the node's validated output envelope
  side_effecting    INTEGER NOT NULL DEFAULT 0 CHECK (side_effecting IN (0,1)),
  attempt           INTEGER NOT NULL DEFAULT 0,
  max_attempts      INTEGER NOT NULL DEFAULT 3,
  next_attempt_at   TEXT,                             -- exponential backoff w/ jitter
  lease_owner       TEXT,                             -- worker id holding the node
  lease_expires_at  TEXT,                             -- crashed worker => lease expires => re-run
  plan_version      INTEGER NOT NULL,
  last_error        TEXT,
  updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY (job_id, node_id)
);
CREATE INDEX IF NOT EXISTS ix_nodes_ready ON dag_nodes(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS dag_edges (
  job_id     TEXT NOT NULL,
  from_node  TEXT NOT NULL,
  to_node    TEXT NOT NULL,
  edge_kind  TEXT NOT NULL DEFAULT 'data' CHECK (edge_kind IN ('data','control','condition')),
  condition  TEXT,                                    -- JSONLogic expr for conditional branches
  PRIMARY KEY (job_id, from_node, to_node),
  FOREIGN KEY (job_id, from_node) REFERENCES dag_nodes(job_id, node_id),
  FOREIGN KEY (job_id, to_node)   REFERENCES dag_nodes(job_id, node_id)
);

-- node_reads: what each node ACTUALLY consumed on its last successful run.
-- Drives selective invalidation: a superseded artifact or changed constraint
-- key dirties exactly the nodes that read it (+ their descendants).
CREATE TABLE IF NOT EXISTS node_reads (
  job_id        TEXT NOT NULL,
  node_id       TEXT NOT NULL,
  read_kind     TEXT NOT NULL CHECK (read_kind IN ('ARTIFACT','CONSTRAINT','NODE_OUTPUT')),
  read_key      TEXT NOT NULL,          -- logical_name ('quote:V-B') | GoalSpec key ('required_on_site_date') | upstream node_id
  version_ref   TEXT NOT NULL,          -- artifact_id | sha256(constraint value) | upstream output_ref
  PRIMARY KEY (job_id, node_id, read_kind, read_key),
  FOREIGN KEY (job_id, node_id) REFERENCES dag_nodes(job_id, node_id)
);
CREATE INDEX IF NOT EXISTS ix_reads_key ON node_reads(job_id, read_kind, read_key);

-- ---------------------------------------------------------------------
-- 4. waits: durable suspension. No polling loop per job; the scheduler
--    wakes a node when a matching event is appended or wake_at passes.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS waits (
  wait_id      TEXT PRIMARY KEY,
  job_id       TEXT NOT NULL REFERENCES jobs(job_id),
  node_id      TEXT NOT NULL,
  wait_kind    TEXT NOT NULL CHECK (wait_kind IN ('EVENT','TIMER','HITL','QUORUM')),
  match_spec   TEXT NOT NULL CHECK (json_valid(match_spec)), -- {"event_type":"EXTERNAL_EVENT_RECEIVED","kind":"vendor_quote","vendor_id":"V-B"}
  quorum_n     INTEGER,                               -- e.g. wake when >=2 of 3 quotes in
  wake_at      TEXT,                                  -- timeout/deadline (bid due date)
  status       TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','SATISFIED','TIMED_OUT','CANCELLED')),
  satisfied_by INTEGER REFERENCES event_log(seq),
  created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_waits_open ON waits(status, wake_at);

-- ---------------------------------------------------------------------
-- 5. checkpoints: periodic snapshots of folded state (fast resume +
--    time-travel). Resume = latest snapshot + replay events seq > upto_seq.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS checkpoints (
  job_id      TEXT NOT NULL REFERENCES jobs(job_id),
  upto_seq    INTEGER NOT NULL,                       -- state includes all events <= this seq
  state_json  TEXT NOT NULL CHECK (json_valid(state_json)),
  state_hash  TEXT NOT NULL,                          -- sha256(canonical json) for replay determinism checks
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY (job_id, upto_seq)
);

-- ---------------------------------------------------------------------
-- 6. idempotency_ledger: every external side effect goes through here.
--    key = sha256(job_id | node_id | action | canonical(action_args))
--    PREPARED row is written in the SAME transaction as the node's
--    "about to act" event; connector called with key as Idempotency-Key;
--    COMMITTED row records the external reference. On retry/restart a
--    COMMITTED key short-circuits (returns stored response); a PREPARED
--    key triggers reconcile() against the connector (lookup by key) before
--    any re-send.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS idempotency_ledger (
  idem_key        TEXT PRIMARY KEY,
  job_id          TEXT NOT NULL REFERENCES jobs(job_id),
  node_id         TEXT NOT NULL,
  connector       TEXT NOT NULL,                      -- 'email', 'erp', 'slack', ...
  action          TEXT NOT NULL,                      -- 'send_rfq', 'create_po_draft', ...
  request_hash    TEXT NOT NULL,                      -- detects same key, different payload (bug)
  mode            TEXT NOT NULL DEFAULT 'COMMIT' CHECK (mode IN ('DRAFT','COMMIT')),
  status          TEXT NOT NULL CHECK (status IN ('PREPARED','COMMITTED','FAILED','COMPENSATED','UNKNOWN_OUTCOME')),
  external_ref    TEXT,                               -- Message-ID, PO number, Slack ts
  response_json   TEXT CHECK (response_json IS NULL OR json_valid(response_json)),
  compensation    TEXT CHECK (compensation IS NULL OR json_valid(compensation)), -- how to undo (void PO draft, send retraction)
  prepared_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  committed_at    TEXT
);
CREATE INDEX IF NOT EXISTS ix_idem_job ON idempotency_ledger(job_id, status);

-- ---------------------------------------------------------------------
-- 7. artifacts: content-addressed immutable store (bytes live on disk at
--    store/blobs/<sha256[0:2]>/<sha256>). Revisions are new artifacts that
--    point at what they supersede (Rev B supersedes Rev A).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS artifacts (
  artifact_id    TEXT PRIMARY KEY,                    -- 'sha256:<hex>'
  job_id         TEXT REFERENCES jobs(job_id),        -- NULL = shared/project-level (spec, schedule)
  kind           TEXT NOT NULL CHECK (kind IN
                 ('SOURCE_PDF','SOURCE_XLSX','SOURCE_EMAIL','SOURCE_SCHEDULE','SOURCE_SPEC',
                  'PARSED_DOC','NODE_OUTPUT','REPORT','PO_DRAFT','AWARD_PACKET')),
  logical_name   TEXT NOT NULL,                       -- 'quote:V-B', 'spec:26 23 00', 'schedule:DC02'
  revision       TEXT NOT NULL DEFAULT 'A',           -- 'A','B',... or addendum number
  supersedes     TEXT REFERENCES artifacts(artifact_id),
  mime_type      TEXT NOT NULL,
  byte_size      INTEGER NOT NULL,
  uri            TEXT NOT NULL,                       -- file://store/blobs/.. or s3://..
  source_ref     TEXT,                                -- email Message-ID / drive file id
  meta           TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta)),
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_artifacts_logical ON artifacts(logical_name, created_at);

-- ---------------------------------------------------------------------
-- 8. citations: every fact in every output points at one or more rows.
--    verified=1 only after the deterministic verifier re-located
--    quoted_text at the anchor in the parsed artifact.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS citations (
  citation_id     TEXT PRIMARY KEY,                   -- 'cit_' + sha256(anchor)[:16]
  artifact_id     TEXT NOT NULL REFERENCES artifacts(artifact_id),
  anchor_type     TEXT NOT NULL CHECK (anchor_type IN
                  ('PDF_SPAN','PDF_TABLE_CELL','XLSX_CELL','EMAIL_SPAN','SCHEDULE_TASK','DB_ROW')),
  page            INTEGER,                            -- 1-indexed
  bbox            TEXT CHECK (bbox IS NULL OR json_valid(bbox)),  -- [x0,y0,x1,y1] PDF points, top-left origin
  table_id        TEXT,
  row_index       INTEGER,
  col_key         TEXT,
  sheet_cell      TEXT,                               -- 'Pricing!D14'
  email_id        TEXT,                               -- RFC 5322 Message-ID
  char_start      INTEGER,
  char_end        INTEGER,
  schedule_task_id TEXT,                              -- P6 task_code
  quoted_text     TEXT NOT NULL,
  quoted_sha256   TEXT NOT NULL,
  verified        INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0,1)),
  verifier        TEXT,                               -- 'exact', 'normalized_ws', 'ocr_fuzzy>=0.92'
  created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_cit_artifact ON citations(artifact_id);

-- ---------------------------------------------------------------------
-- 9. entities + entity_links: cross-system entity resolution
--    ('MSG-2' == '480V Main Dist Swgr' == 'Item #26-04' == 'SWGR-2A')
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS entities (
  entity_id     TEXT PRIMARY KEY,                     -- canonical: 'EQ:SWG-480V-DC02'
  entity_type   TEXT NOT NULL,                        -- EQUIPMENT | VENDOR | SPEC_SECTION | BUDGET_CODE | TASK
  canonical_name TEXT NOT NULL,
  attributes    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes))
);
CREATE TABLE IF NOT EXISTS entity_aliases (
  entity_id     TEXT NOT NULL REFERENCES entities(entity_id),
  alias         TEXT NOT NULL,                        -- normalized (upper, collapsed ws)
  source_system TEXT NOT NULL,                        -- 'quote:V-A', 'drawing_schedule', 'erp', 'p6'
  citation_id   TEXT REFERENCES citations(citation_id),
  method        TEXT NOT NULL CHECK (method IN ('EXACT','RULE','EMBEDDING','LLM','HUMAN')),
  confidence    REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  PRIMARY KEY (alias, source_system)
);

-- ---------------------------------------------------------------------
-- 10. hitl_requests: typed interrupt tickets
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS hitl_requests (
  hitl_id       TEXT PRIMARY KEY,                     -- 'hitl_' + ULID
  job_id        TEXT NOT NULL REFERENCES jobs(job_id),
  node_id       TEXT NOT NULL,
  trigger_type  TEXT NOT NULL CHECK (trigger_type IN
                ('CRITICAL_NON_COMPLIANCE','EVIDENCE_CONFLICT','LOW_CONFIDENCE','BUDGET_THRESHOLD',
                 'SCHEDULE_RISK','MISSING_DATA','VENDOR_ARITHMETIC_DISCREPANCY',
                 'IRREVERSIBLE_ACTION','COST_GUARD')),
  severity      TEXT NOT NULL CHECK (severity IN ('INFO','LOW','MEDIUM','HIGH','CRITICAL')),
  status        TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN
                ('OPEN','APPROVED','REJECTED','EDITED','EXPIRED','CANCELLED','SUPERSEDED')),
  title         TEXT NOT NULL,
  question      TEXT NOT NULL,
  options       TEXT NOT NULL CHECK (json_valid(options)),      -- [{"id":"approve","label":...,"effect":...}]
  proposed_diff TEXT CHECK (proposed_diff IS NULL OR json_valid(proposed_diff)),
  citation_ids  TEXT NOT NULL CHECK (json_valid(citation_ids)),
  context_ref   TEXT REFERENCES artifacts(artifact_id),        -- full evidence pack
  decision_nonce TEXT NOT NULL,                       -- resolve must echo it (prevents stale double-approve)
  resolution    TEXT CHECK (resolution IS NULL OR json_valid(resolution)),
  resolved_by   TEXT,
  resolved_at   TEXT,
  expires_at    TEXT,
  created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_hitl_open ON hitl_requests(status, job_id);

-- ---------------------------------------------------------------------
-- 10b. dispatch_receipts (R-28): single-use authorization for one external effect.
--      Minted ONLY when a ticket is APPROVED (never EDITED/REJECTED), one per
--      proposed_diff.effects[*], bound to effect_node_id and request_hash (= idempotency_ledger.request_hash,
--      i.e. the exact packet the approver saw), the approver, the evidence revision
--      (digest of the approval node's reads) and an expiry. Claimed inside the same
--      transaction that inserts the PREPARED ledger row; consumed_idem_key UNIQUE =>
--      one effect consumes at most one receipt and one receipt releases at most one effect.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dispatch_receipts (
  receipt_id        TEXT PRIMARY KEY,
  job_id            TEXT NOT NULL REFERENCES jobs(job_id),
  hitl_id           TEXT NOT NULL REFERENCES hitl_requests(hitl_id),
  approval_node_id  TEXT NOT NULL,
  effect_node_id    TEXT NOT NULL,                    -- the ONE node this receipt releases
  request_hash      TEXT NOT NULL,                    -- == idempotency_ledger.request_hash of the released effect
  packet_hash       TEXT NOT NULL,                    -- sha256(canonical(proposed_diff.effects)) the approver saw
  evidence_revision TEXT NOT NULL,                    -- sha256 over the approval node's node_reads at approval time
  approver          TEXT NOT NULL,
  minted_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  expires_at        TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','CONSUMED')),
  consumed_idem_key TEXT UNIQUE REFERENCES idempotency_ledger(idem_key),
  consumed_at       TEXT,
  UNIQUE (hitl_id, effect_node_id, request_hash),
  CHECK ((status = 'CONSUMED') = (consumed_idem_key IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_receipts_claim ON dispatch_receipts(job_id, effect_node_id, request_hash, status);

-- ---------------------------------------------------------------------
-- 11. telemetry_spans: per-call latency/tokens/cost (OTel-shaped)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS telemetry_spans (
  span_id            TEXT PRIMARY KEY,
  trace_id           TEXT NOT NULL,                   -- = job_id
  parent_span_id     TEXT,
  node_id            TEXT,
  span_kind          TEXT NOT NULL CHECK (span_kind IN ('NODE','LLM','MCP_CALL','CONNECTOR','DETERMINISTIC','DB')),
  name               TEXT NOT NULL,                   -- 'mcp-bid-leveler/level_bids', 'anthropic.messages'
  model              TEXT,                            -- 'claude-sonnet-5-5' ...
  effort             TEXT,
  input_tokens       INTEGER NOT NULL DEFAULT 0,      -- uncached input
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
  output_tokens      INTEGER NOT NULL DEFAULT 0,      -- includes thinking tokens (billed as output)
  cost_usd           REAL    NOT NULL DEFAULT 0,      -- computed from pricing table in config/pricing.yaml
  started_at         TEXT NOT NULL,
  ended_at           TEXT,
  duration_ms        INTEGER,
  status             TEXT NOT NULL DEFAULT 'OK' CHECK (status IN ('OK','ERROR','TIMEOUT','CANCELLED','INTERRUPTED')),
  attrs              TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attrs))
);
CREATE INDEX IF NOT EXISTS ix_spans_trace ON telemetry_spans(trace_id, started_at);

-- Per-job economics roll-up used by get_job_state and the pitch-deck slide
CREATE VIEW IF NOT EXISTS v_job_economics AS
SELECT trace_id AS job_id,
       COUNT(*) FILTER (WHERE span_kind='LLM')          AS llm_calls,
       SUM(input_tokens)       AS input_tokens,
       SUM(cache_read_tokens)  AS cache_read_tokens,
       SUM(cache_write_tokens) AS cache_write_tokens,
       SUM(output_tokens)      AS output_tokens,
       ROUND(SUM(cost_usd), 4) AS cost_usd,
       SUM(CASE WHEN span_kind='NODE' THEN duration_ms ELSE 0 END) AS node_busy_ms
FROM telemetry_spans GROUP BY trace_id;
