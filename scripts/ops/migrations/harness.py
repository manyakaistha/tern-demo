"""Registered forward migrations of the harness DB (``scripts/ops/migrate.py --role harness --migrations <this file>``).

v1  ``idempotency_ledger`` status CHECK gains ``UNKNOWN_OUTCOME`` (E5 / #39). SQLite cannot ALTER a CHECK, so the table is
    rebuilt with the exact DDL of the CURRENT frozen ``harness.sql`` (the contract guard then verifies it byte for byte).
    The rebuild uses ``legacy_alter_table`` so ``dispatch_receipts``'s reference to the ledger is not rewritten.
    ``down`` restores the previous CHECK and REFUSES while any ``UNKNOWN_OUTCOME`` row exists (those rows are unresolved
    possibly-sent effects: use the pre-migration snapshot, never silently relabel them).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ops import _common as C  # noqa: E402
from ops.migrate import Migration, _contract_ddl  # noqa: E402

TABLE, INDEX = "idempotency_ledger", "ix_idem_job"
_NEW = "'PREPARED','COMMITTED','FAILED','COMPENSATED','UNKNOWN_OUTCOME'"
_OLD = "'PREPARED','COMMITTED','FAILED','COMPENSATED'"


def _rebuild(conn: sqlite3.Connection, table_ddl: str, index_ddl: str) -> None:
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute(f"DROP INDEX IF EXISTS {INDEX}")
        conn.execute(f"ALTER TABLE {TABLE} RENAME TO _idempotency_ledger_old")
        conn.execute(table_ddl)
        conn.execute(f"INSERT INTO {TABLE} SELECT * FROM _idempotency_ledger_old")
        conn.execute("DROP TABLE _idempotency_ledger_old")
        conn.execute(index_ddl)
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")


def up_unknown_outcome(conn: sqlite3.Connection) -> None:
    ddl = _contract_ddl()
    if _NEW not in ddl[TABLE]:
        raise C.OpsError("frozen harness.sql does not allow UNKNOWN_OUTCOME; refusing to rebuild the ledger")
    _rebuild(conn, ddl[TABLE], ddl[INDEX])


def down_unknown_outcome(conn: sqlite3.Connection) -> None:
    n = conn.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE status='UNKNOWN_OUTCOME'").fetchone()[0]
    if n:
        raise C.OpsError(f"{n} ledger row(s) are UNKNOWN_OUTCOME (possibly-sent effects); resolve them or restore the snapshot")
    ddl = _contract_ddl()
    _rebuild(conn, ddl[TABLE].replace(_NEW, _OLD), ddl[INDEX])


MIGRATIONS = [Migration(1, "ledger_status_unknown_outcome", up_unknown_outcome, down_unknown_outcome,
                        contract_exempt=(TABLE, INDEX))]
