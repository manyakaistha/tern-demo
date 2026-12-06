# E4: Operations, backup/restore, retention/deletion, migrations, and rollback

Wave: **A (Start immediately)**
Dependencies: **None**
Features covered: **13, 65, 68**

## Owned files

- `scripts/ops/` (new directory: `backup.py`, `restore.py`, `retention.py`, `migrate.py`, `rollback.py`)
- `docs/operations.md` (new)
- `evals/test_e4_ops_backup_restore.py` (new)

## Problem statement

Enterprise customers require reproducible deployment, schema migrations with rollback, data retention and tenant/project deletion, and backup/restore procedures that preserve pending approvals and unresolved external effects without losing state or triggering duplicate sends.

## Implementation plan

1. **Consistent online backup (`scripts/ops/backup.py`):**
   - Use SQLite online backup API (`sqlite3.Connection.backup`) across `harness.db`, connector DBs, identity DB, and artifact blob store, writing a signed manifest with SHA-256 checksums, schema versions, and timestamp.
2. **Verified restore preserving pending & unresolved effects (`scripts/ops/restore.py`):**
   - Validate manifest checksums before restoring into a target data directory.
   - Verify that `PREPARED`, `UNKNOWN_OUTCOME`, open `WAIT`, and pending `APPROVAL` rows survive restore intact and do not re-dispatch on engine restart.
3. **Retention, export, and tenant/project deletion (`scripts/ops/retention.py`):**
   - Implement policy-driven retention pruning (archiving/exporting audit bundles before purge) and cryptographically verifiable tenant/project data deletion across DBs and blob storage while preserving required audit tombstones.
4. **Forward migrations and rollback (`scripts/ops/migrate.py`, `rollback.py`, `docs/operations.md`):**
   - Versioned migration runner with dry-run, automatic pre-migration snapshot, and tested rollback to the previous schema version.
   - Document reproducible setup, upgrade, backup, restore, and rollback runbooks in `docs/operations.md`.

## Acceptance criteria

- Taking a backup while a job has a pending approval and an unresolved/prepared external effect, wiping the working directory, restoring from backup, and restarting the engine preserves exact state with zero duplicate dispatches.
- Deleting a tenant/project removes its operational rows and blobs while leaving other tenants untouched.
- Running a migration and rolling it back restores the exact pre-migration schema and data checksum.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e4_ops_backup_restore.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
