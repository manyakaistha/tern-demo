# Operations runbook: setup, backup, restore, retention, migrations, rollback

Tools live in `scripts/ops/` (stdlib + the workspace packages; run with `uv run --all-packages python scripts/ops/<tool>.py`).
Every command prints one JSON line and exits `0` ok, `2` refused (nothing changed), `3` verification failed.
Behaviour is proven by `evals/test_e4_ops_backup_restore.py` (real SQLite, real engine subprocess, sandbox mail rows).

## 0. Data directory layout and signing key

```
<data>/harness.db   <data>/mail.db   [<data>/identity.db]   <data>/blobs/<hh>/<sha256>   <data>/ops/tombstones.jsonl
```

The databases are a *pluggable list*: `--db name=relpath[:role][?]` (role `harness|connector|identity`; trailing `?` = optional,
skipped and recorded when absent). Defaults: `harness=harness.db:harness`, `mail=mail.db`, `identity=identity.db:identity?`
(the identity DB from #35 is opt-in: amberd uses it only when `AMBER_IDENTITY_DB` is set; list it with `--db` when you run it).

Manifests, audit bundles and tombstones are signed with HMAC-SHA256. Generate a key once and keep it outside the data dir and
outside git (`python -c "import os;print(os.urandom(32).hex())" > ops.key`); pass `--key-file ops.key` or export `AMBER_OPS_KEY`.
HMAC is symmetric: whoever holds the key can also forge a manifest. Keep the key with the backup operator, not with the backups.

## 1. Setup / upgrade (reproducible order)

1. `uv sync --all-packages`
2. Stop the engine (`amberd`) unless you only take an online backup.
3. Backup (section 2) -> migrate dry-run (section 5) -> migrate `--apply` -> start the engine -> smoke check.
4. If the smoke check fails: stop the engine and roll back (section 6), then start the previous release.

## 2. Online backup (engine may keep running)

```
python scripts/ops/backup.py --data-dir var --out backups/<stamp> --key-file ops.key --sidecar ops/tombstones.jsonl
```

Each DB is copied with `sqlite3.Connection.backup` (single read snapshot, journal mode normalised, `integrity_check` run).
Copy order is deliberate: **harness DB first, connector DBs next, blobs last** so a COMMITTED ledger row always has its provider
row in the copy, a PREPARED row is reconciled against the provider by idempotency key on restart, and a provider row with no
ledger row is deduplicated by the provider's `UNIQUE(idempotency_key)`. The manifest records per file: SHA-256, size,
`user_version`, logical digest (schema + all rows), and for the harness DB the **pending-effects snapshot**: unresolved ledger
rows, open waits, pending approval tickets, dispatch receipts, plus a digest over them.
The target directory must be empty. Blobs whose content hash differs from their name abort the backup.

## 3. Restore (always into a fresh directory)

```
python scripts/ops/restore.py --backup backups/<stamp> --verify-only --key-file ops.key     # signature + checksums only
python scripts/ops/restore.py --backup backups/<stamp> --target var-restored --key-file ops.key
```

Refused (and nothing is created) on: bad signature / wrong key, missing, altered or unlisted files, a non-empty target,
failed `integrity_check`, logical-digest mismatch, or a pending-effects digest that differs from the backup. The restore is staged
next to the target and renamed into place last. Rows are never edited: nothing is re-queued, no lock/WAL files are copied.
Start the engine on the restored directory. PREPARED rows resolve through the engine's existing reclaim + `lookup` by
idempotency key (no re-send if the provider already has it); open approvals stay open and still need a human decision.
Disaster recovery: stop everything, move the damaged dir aside (never delete it before the restored engine is verified), restore,
start the engine, check `SELECT status, COUNT(*) FROM idempotency_ledger GROUP BY 1` against the manifest's `ledger_by_status`.

## 4. Retention, audit export and deletion (dry run unless `--execute`)

```
python scripts/ops/retention.py prune --data-dir var --policy policy.json --connector mail=mail.db --export-dir var/exports --key-file ops.key
python scripts/ops/retention.py prune ... --execute
python scripts/ops/retention.py delete-tenant --data-dir var --tenant acme [--job-id job_..] --connector mail=mail.db --key-file ops.key [--execute]
python scripts/ops/retention.py verify-tombstones --log var/ops/tombstones.jsonl --key-file ops.key
```

Policy: `{"terminal_job_retention_days": 90, "tenants": {"acme": {"terminal_job_retention_days": 30}}}`.
Never deleted (reported as `blocked`): non-terminal jobs; jobs with an unresolved (PREPARED) ledger row, an OPEN wait, an OPEN
approval ticket or an ACTIVE receipt. Artifacts still referenced by rows that remain (other jobs' node reads/outputs/approval
context/supersedes) are kept with their blob and re-homed to `job_id=NULL`. A blob file is removed only when no row references it.
A job whose delete would leave any dangling foreign key is rolled back whole. `prune --execute` first writes a signed,
checksummed audit bundle (rows as JSONL + the blobs about to go) and is refused without `--export-dir`. Every deleted job leaves a
hash-chained, signed tombstone (counts, digest of the deleted row hashes, export checksum); a tenant deletion adds a certificate
stating how many scope jobs remain (0 = complete). Back up `ops/tombstones.jsonl` (`--sidecar`).
Limits: only the `mail` connector DB has a purge hook (matched via ledger keys and thread ids); other connector DBs are reported
`unsupported` and untouched. "Project" deletion is a job-id set within a tenant (`--job-id`); the schema has no project column.
Harness commit and tombstone append are separate steps: a crash between them leaves the export bundle (its checksum is
recoverable) but no tombstone for that job.

## 5. Schema migrations

A migrations file exposes `MIGRATIONS = [Migration(version, name, up, down)]`, contiguous from 1 (`up`/`down` = list of SQL
statements or a callable using `conn.execute` only). The applied version is `PRAGMA user_version`; no table is added.
One migration ships, in `scripts/ops/migrations/harness.py`: v1 `ledger_status_unknown_outcome` adds `UNKNOWN_OUTCOME` to the `idempotency_ledger` status check (E5, #39). Pass that file as `--migrations` for a harness DB made before it. The current `harness.sql` already has the new status. Do not alter `harness.sql` outside a migration.

```
python scripts/ops/migrate.py --db var/harness.db --role harness --migrations m.py                    # DRY RUN on a temp copy
python scripts/ops/migrate.py --db var/harness.db --role harness --migrations m.py --snapshot-dir var/snapshots --apply
```

`--apply` needs the engine stopped (owner lock), writes `<db>.v<from>.<stamp>.snap.db` + `.json` (file SHA-256, pre-migration
logical digest), then applies each migration in its own transaction. For `--role harness` every object in the frozen
`harness.sql` must keep byte-identical DDL after each step, and `foreign_key_check` must be clean; otherwise that step is rolled
back and the run stops (earlier steps stay applied; roll back with the snapshot). Additive objects (new tables/indexes) are allowed.

## 6. Rollback

```
python scripts/ops/rollback.py --db var/harness.db --role harness --migrations m.py --to-version 0 --snapshot var/snapshots/<x>.json [--apply]
python scripts/ops/rollback.py --db var/harness.db --snapshot var/snapshots/<x>.json --apply
```

Down mode runs `down` newest-first and, when a snapshot is given, must reproduce its recorded logical digest. Snapshot mode
verifies the snapshot checksum, saves the current DB as `*.prerollback.db`, atomically replaces the DB (byte-identical to the
snapshot) and re-verifies. Both default to dry runs. Irreversible migrations (`down=None`) can only be rolled back by snapshot.
Rollback of data written after the migration is lost by design; the `.prerollback.db` safety copy keeps it.

## 7. Talkback (spoken replies)

After a voice question the assistant speaks its `spoken_summary`. `POST /api/assistant/speak` (JSON `{text, engine?}`,
`engine` = `auto` | `elevenlabs` | `local`) streams mp3 and reports the engine in the `X-Tern-TTS-Engine` response header;
`GET /api/assistant/speak/status` returns `{engine, voice, available, engines}` without spending credits.

* Set `ELEVENLABS_API_KEY` in `.env` (optionally `ELEVENLABS_VOICE_ID`, `ELEVENLABS_MODEL_ID`; defaults are a premade voice
  and `eleven_flash_v2_5`). The key stays in the amberd process and is never logged or returned. Input is stripped of
  markdown and capped at 1200 characters; a request body over 16 KB is refused.
* With no key, or if ElevenLabs errors or times out (8 s to first audio), amberd tries a local neural voice (`kokoro-onnx`,
  optional `tts-local` extra plus model files, see `.env.example`), then macOS `say` rendered by `ffmpeg`. After an
  ElevenLabs failure it is skipped for 30 s so each turn does not pay the failure latency.
* If no server engine works the endpoint returns 503 with `{"fallback": "browser"}` and the UI uses `speechSynthesis`.
* Users can mute talkback or force the local or browser voice in Settings, Voice (stored in the browser).
* No microphone? With `AMBER_VOICE_SIMULATE=1` (dev/test only; the route is 404 otherwise), `POST /api/assistant/voice/simulate`
  `{text, thread_id?, engine?, speak?}` runs a real voice-mode assistant turn and returns the reply plus the rendered audio
  (`tts.audio_b64`, engine, timings). `python scripts/voice_sim.py --url ... --out DIR "utterance" ...` talks in one thread and
  saves each spoken reply; `?voiceSim=1` adds a text box to the chat UI that injects text as if spoken, and
  `scripts/verify_talkback.py` drives that in a browser (speak, tap, Esc, typing barge-in, fallback, mute).
* Cost: ElevenLabs bills per character; each spoken reply is one request. Choose "This computer" to avoid spend.

## Known gaps

* The backup tools preserve whatever unresolved ledger statuses exist (`PREPARED`, and `UNKNOWN_OUTCOME` after migration v1) and would
  capture a new one automatically.
* Backups are not encrypted; protect the backup directory with storage-level encryption and ACLs.
* No Postgres path (`harness.sql` notes a Postgres port is untested).
