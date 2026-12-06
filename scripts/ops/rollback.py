"""Rollback of ``ops/migrate.py`` migrations, two ways, both verified.

    python scripts/ops/rollback.py --db var/harness.db --role harness --migrations m.py --to-version 0 --snapshot-dir var/snapshots [--apply]
    python scripts/ops/rollback.py --db var/harness.db --snapshot var/snapshots/harness.v0....snap.json --apply

* ``--to-version N`` (down mode): runs ``down`` of each applied migration, newest first, each in its own transaction, under the
  contract guard. Fails before touching anything if a needed migration is irreversible (use the snapshot instead).
  When a snapshot for exactly that version is given/found, the resulting logical digest MUST equal the recorded pre-migration digest.
* ``--snapshot META.json`` (snapshot mode): verifies the snapshot file SHA-256, saves the current DB as a ``.prerollback`` safety
  snapshot, then atomically replaces the DB with the snapshot copy (stale -wal/-shm removed). The result is byte-identical to
  the pre-migration snapshot and its logical digest is re-verified against the recorded one.
Default is a dry run; ``--apply`` needs the engine stopped (owner lock).
"""
# lint: allow-print
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import _common as C  # noqa: E402
from ops import migrate as M  # noqa: E402


def _load_meta(path: str | Path) -> dict:
    p = Path(path)
    meta = json.loads(p.read_text(encoding="utf-8"))
    snap = p.with_name(meta["snapshot"])
    if not snap.is_file() or C.sha256_file(snap) != meta["snapshot_sha256"]:
        raise C.OpsError(f"snapshot {snap} missing or checksum mismatch")
    meta["snapshot_path"] = str(snap)
    return meta


def rollback_to_snapshot(db_path: str | Path, meta_path: str | Path, *, apply: bool = False) -> dict:
    db = Path(db_path)
    meta = _load_meta(meta_path)
    snap = Path(meta["snapshot_path"])
    if C.digest_file(snap) != meta["pre_logical_digest"]:
        raise C.OpsError("snapshot logical digest differs from the recorded pre-migration digest")
    report = {"db": str(db), "mode": "snapshot", "restore_to_version": meta["from_version"], "dry_run": not apply,
              "expected_logical_digest": meta["pre_logical_digest"]}
    if not apply:
        return report
    with C.exclusive_owner(db):
        safety = snap.with_name(snap.name.replace(".snap.db", ".prerollback.db"))
        if db.exists():
            C.online_backup(db, safety)
            report["prerollback_snapshot"] = str(safety)
        tmp = db.with_name(db.name + ".rollback-tmp")
        shutil.copyfile(snap, tmp)
        for suffix in ("-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        os.replace(tmp, db)
    now = C.digest_file(db)
    if now != meta["pre_logical_digest"]:
        raise C.OpsError("post-rollback logical digest mismatch")
    report["logical_digest"] = now
    report["file_sha256"] = C.sha256_file(db)
    report["matches_snapshot_bytes"] = report["file_sha256"] == meta["snapshot_sha256"]
    return report


def rollback_down(db_path: str | Path, migrations: list[M.Migration], to_version: int, *, role: str = "connector",
                  apply: bool = False, expect_digest: str | None = None) -> dict:
    db = Path(db_path)
    migs = M.validate_registry(list(migrations))
    conn = C.connect(db, ro=True, fk=False)
    try:
        cur = M.current_version(conn)
    finally:
        conn.close()
    if not 0 <= to_version <= cur:
        raise C.OpsError(f"db at v{cur}; cannot roll back to v{to_version}")
    steps = [m for m in reversed(migs) if to_version < m.version <= cur]
    irreversible = [m.version for m in steps if m.down is None]
    if irreversible:
        raise C.OpsError(f"migration(s) {irreversible} have no down step; roll back with --snapshot")
    report = {"db": str(db), "mode": "down", "from_version": cur, "to_version": to_version, "dry_run": not apply,
              "steps": [{"version": m.version, "name": m.name} for m in steps]}

    def run(conn) -> None:
        for m in steps:
            conn.execute("BEGIN IMMEDIATE")
            try:
                M.run_step(conn, m.down)
                conn.execute(f"PRAGMA user_version={m.version - 1}")
                M.check_after_step(conn, role, M.pending_exempt(migs, from_version=m.version))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    if not apply:
        with tempfile.TemporaryDirectory() as td:
            trial = Path(td) / "trial.db"
            C.online_backup(db, trial)
            c = C.connect(trial, fk=False)
            try:
                run(c)
                report["dry_run_logical_digest"] = C.logical_digest(c)
            finally:
                c.close()
        if expect_digest and report["dry_run_logical_digest"] != expect_digest:
            raise C.OpsError("dry-run rollback would not reproduce the recorded pre-migration digest; use --snapshot")
        return report
    with C.exclusive_owner(db):
        c = C.connect(db, fk=False)
        try:
            run(c)
            report["logical_digest"] = C.logical_digest(c)
        finally:
            c.close()
    if expect_digest and report["logical_digest"] != expect_digest:
        raise C.OpsError("down-rollback finished but logical digest differs from the recorded pre-migration digest; "
                         "restore with --snapshot")
    report["matches_expected_digest"] = bool(expect_digest)
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db", required=True)
    p.add_argument("--role", choices=C.ROLES, default="connector")
    p.add_argument("--migrations")
    p.add_argument("--to-version", type=int)
    p.add_argument("--snapshot", help="snapshot META.json written by migrate.py")
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.snapshot and a.to_version is None:
            rep = rollback_to_snapshot(a.db, a.snapshot, apply=a.apply)
        elif a.to_version is not None:
            exp = _load_meta(a.snapshot)["pre_logical_digest"] if a.snapshot else None
            rep = rollback_down(a.db, M.load_migrations(a.migrations), a.to_version, role=a.role, apply=a.apply, expect_digest=exp)
        else:
            p.error("give --to-version (down mode) or --snapshot (snapshot mode)")
    except C.OpsError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps({"ok": True, **rep}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
