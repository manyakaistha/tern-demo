"""vault.db: the artifacts index (the blob BYTES live in the shared content-addressed BlobStore, not in SQLite).

``connectors.sql`` has no vault block (the blueprint maps the vault to ``store/blobs/`` + an ``artifacts`` table), so this
module owns the DDL. One row per (logical_name, artifact_id) registration; ``seq`` is the version order (never timestamps).
"""
from __future__ import annotations

DDL = """
CREATE TABLE IF NOT EXISTS artifacts (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  artifact_id     TEXT NOT NULL CHECK (artifact_id GLOB 'sha256:*'),
  logical_name    TEXT NOT NULL,
  revision        TEXT NOT NULL,
  mime_type       TEXT NOT NULL,
  byte_size       INTEGER NOT NULL CHECK (byte_size >= 0),
  source_ref      TEXT,
  meta            TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta)),
  created_at      TEXT NOT NULL,
  supersedes      TEXT,
  superseded_by   TEXT,
  supersede_reason TEXT,
  UNIQUE (logical_name, artifact_id)
);
CREATE INDEX IF NOT EXISTS ix_artifacts_id ON artifacts(artifact_id);
CREATE INDEX IF NOT EXISTS ix_artifacts_name ON artifacts(logical_name, seq);
CREATE TABLE IF NOT EXISTS vault_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
