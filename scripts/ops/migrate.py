"""Forward-only-by-default schema migrations with dry-run, automatic pre-migration snapshot and a contract guard.

    python scripts/ops/migrate.py --db var/harness.db --role harness --migrations path/to/migrations.py \
        --snapshot-dir var/snapshots [--target N] [--apply]

A migrations module exposes ``MIGRATIONS = [Migration(version=1, name=..., up=<callable|list[str]>, down=<callable|list[str]>), ...]``
(contiguous versions from 1). The applied version lives in ``PRAGMA user_version`` (a header integer, so no table is added).
Default is a DRY RUN: the migrations are applied to an online-backup copy in a temp dir and the real DB is not touched.
``--apply`` (engine stopped: the owner lock is taken) first writes a snapshot (online backup + sidecar JSON with the file
SHA-256 and logical digest), then runs each migration in its own ``BEGIN IMMEDIATE`` transaction.

Contract guard: for ``--role harness`` every object defined by the frozen ``harness.sql`` must have byte-identical DDL after
each migration (no ALTER/DROP/re-create of contract tables, indexes, views); a violating migration is rolled back. The
default registry for real databases is EMPTY on purpose: there is no schema change to ship yet, this is the framework.
Migration callables must use ``conn.execute`` only (never ``executescript``, which would commit mid-transaction).
"""
# lint: allow-print
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import _common as C  # noqa: E402

Step = Callable[[sqlite3.Connection], None] | Sequence[str]


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up: Step
    down: Step | None = None  # None = irreversible: rollback must use the snapshot
    # Contract objects whose DDL this migration CHANGES (a frozen-contract evolution, e.g. a widened CHECK). While the
    # migration is not applied the database legitimately differs from the CURRENT harness.sql on exactly these objects,
    # so the guard exempts them then; once applied they must match harness.sql byte for byte like everything else.
    contract_exempt: tuple[str, ...] = ()


def run_step(conn: sqlite3.Connection, step: Step) -> None:
    if callable(step):
        step(conn)
    else:
        for stmt in step:
            conn.execute(stmt)


def load_migrations(path: str | Path | None) -> list[Migration]:
    if not path:
        return []
    spec = importlib.util.spec_from_file_location("amber_ops_migrations", path)
    if spec is None or spec.loader is None:
        raise C.OpsError(f"cannot load migrations from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return validate_registry(list(mod.MIGRATIONS))


def validate_registry(migs: list[Migration]) -> list[Migration]:
    migs = sorted(migs, key=lambda m: m.version)
    for i, m in enumerate(migs, 1):
        if m.version != i:
            raise C.OpsError(f"migration versions must be contiguous from 1; got {[x.version for x in migs]}")
    return migs


def current_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


# ------------------------------------------------------------------ frozen-contract guard
def _contract_ddl() -> dict[str, str]:
    from amber_schemas.validate import contract_text

    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(contract_text("harness.sql"))
        return {n: s for n, s in ref.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    finally:
        ref.close()


def contract_violations(conn: sqlite3.Connection, exempt: Sequence[str] = ()) -> list[str]:
    """Contract objects (tables/indexes/views of harness.sql) that are missing or whose DDL text changed.
    ``exempt`` names objects a not-yet-applied migration is about to change (``Migration.contract_exempt``)."""
    live = {n: s for n, s in conn.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    out = []
    for name, ddl in _contract_ddl().items():
        if name in exempt:
            continue
        if name not in live:
            out.append(f"{name}: missing")
        elif live[name] != ddl:
            out.append(f"{name}: DDL differs from frozen harness.sql")
    return out


def pending_exempt(migs: Sequence[Migration], *, from_version: int) -> tuple[str, ...]:
    """Objects exempt from the contract guard while migrations ``>= from_version`` are NOT applied."""
    return tuple(sorted({n for m in migs if m.version >= from_version for n in m.contract_exempt}))


def check_after_step(conn: sqlite3.Connection, role: str, exempt: Sequence[str] = ()) -> None:
    if role == "harness":
        v = contract_violations(conn, exempt)
        if v:
            raise C.OpsError("migration violates frozen harness.sql contract: " + "; ".join(v))
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise C.OpsError(f"migration leaves {len(bad)} foreign-key violation(s)")


# ------------------------------------------------------------------ snapshot
def make_snapshot(db: Path, snapshot_dir: Path, *, to_version: int) -> dict:
    conn = C.connect(db, fk=False)
    try:
        frm = current_version(conn)
        pre_digest = C.logical_digest(conn)
    finally:
        conn.close()
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{time.monotonic_ns() % 10**6:06d}"
    snap = snapshot_dir / f"{db.stem}.v{frm}.{stamp}.snap.db"
    C.online_backup(db, snap)
    meta = {"db": db.name, "from_version": frm, "to_version": to_version, "snapshot": snap.name,
            "snapshot_sha256": C.sha256_file(snap), "pre_logical_digest": pre_digest, "created_at": C.utc_now_iso()}
    C.write_json(snap.with_suffix(".json"), meta)
    meta["snapshot_path"] = str(snap)
    meta["meta_path"] = str(snap.with_suffix(".json"))
    return meta


def _apply(conn: sqlite3.Connection, migs: list[Migration], target: int, role: str) -> list[dict]:
    done = []
    for m in migs:
        if m.version <= current_version(conn) or m.version > target:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            run_step(conn, m.up)
            conn.execute(f"PRAGMA user_version={int(m.version)}")
            check_after_step(conn, role, pending_exempt(migs, from_version=m.version + 1))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        done.append({"version": m.version, "name": m.name})
    return done


def migrate(db_path: str | Path, migrations: list[Migration], *, role: str = "connector", target: int | None = None,
            apply: bool = False, snapshot_dir: str | Path | None = None) -> dict:
    db = Path(db_path)
    migs = validate_registry(list(migrations))
    target = len(migs) if target is None else target
    if not 0 <= target <= len(migs):
        raise C.OpsError(f"target {target} outside registry 0..{len(migs)}")
    if not db.exists():
        raise C.OpsError(f"database not found: {db}")
    conn = C.connect(db, ro=True, fk=False)
    try:
        frm = current_version(conn)
        pre_violations = (contract_violations(conn, pending_exempt(migs, from_version=frm + 1))
                          if role == "harness" else [])
    finally:
        conn.close()
    if pre_violations:
        raise C.OpsError("database already deviates from frozen harness.sql: " + "; ".join(pre_violations))
    if target < frm:
        raise C.OpsError(f"db is at v{frm}, target v{target}: use rollback.py (migrate is forward-only)")
    pending = [{"version": m.version, "name": m.name} for m in migs if frm < m.version <= target]
    report: dict = {"db": str(db), "from_version": frm, "target_version": target, "pending": pending, "applied": [],
                    "dry_run": not apply}
    if not pending:
        return report
    if not apply:
        with tempfile.TemporaryDirectory() as td:
            trial = Path(td) / "trial.db"
            C.online_backup(db, trial)
            conn = C.connect(trial, fk=False)
            try:
                report["applied"] = _apply(conn, migs, target, role)
                report["dry_run_result_version"] = current_version(conn)
            finally:
                conn.close()
        return report
    if snapshot_dir is None:
        raise C.OpsError("--snapshot-dir is required with --apply (automatic pre-migration snapshot)")
    with C.exclusive_owner(db):
        snap = make_snapshot(db, Path(snapshot_dir), to_version=target)
        report["snapshot"] = {k: snap[k] for k in ("snapshot_path", "meta_path", "snapshot_sha256", "pre_logical_digest")}
        conn = C.connect(db, fk=False)
        try:
            try:
                report["applied"] = _apply(conn, migs, target, role)
            except BaseException as e:
                report["failed"] = f"{type(e).__name__}: {e}"
                report["applied"] = []
                report["state_after_failure_version"] = current_version(conn)
                raise C.OpsError(f"migration failed and was rolled back (db still at v{current_version(conn)}); "
                                 f"snapshot kept at {snap['snapshot_path']}: {e}") from e
            report["post_logical_digest"] = C.logical_digest(conn)
            report["to_version"] = current_version(conn)
        finally:
            conn.close()
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db", required=True)
    p.add_argument("--role", choices=C.ROLES, default="connector")
    p.add_argument("--migrations", help="python file exposing MIGRATIONS (default: none registered)")
    p.add_argument("--target", type=int)
    p.add_argument("--snapshot-dir")
    p.add_argument("--apply", action="store_true", help="really migrate (default is a dry run on a temp copy)")
    a = p.parse_args(argv)
    try:
        rep = migrate(a.db, load_migrations(a.migrations), role=a.role, target=a.target, apply=a.apply, snapshot_dir=a.snapshot_dir)
    except C.OpsError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps({"ok": True, **rep}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
