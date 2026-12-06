"""Shared primitives for the ops tools: hashing, signing, DB specs, online backup, logical digests, owner locks."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KEY_ENV = "AMBER_OPS_KEY"  # hex-encoded HMAC key; or pass --key-file
RESOLVED_LEDGER = ("COMMITTED", "FAILED", "COMPENSATED")


class OpsError(RuntimeError):
    """Operator-facing failure: nothing was modified (or the modification was rolled back)."""


# ------------------------------------------------------------------ hashing / signing
def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def sha256_obj(obj: Any) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def load_key(key_file: str | Path | None = None) -> bytes:
    """HMAC key from ``--key-file`` (hex or raw bytes) or ``$AMBER_OPS_KEY`` (hex). Never generated implicitly."""
    raw: bytes | None = None
    if key_file:
        raw = Path(key_file).read_bytes().strip()
    elif os.environ.get(KEY_ENV):
        raw = os.environ[KEY_ENV].strip().encode()
    if not raw:
        raise OpsError(f"no signing key: pass --key-file or set ${KEY_ENV} (hex)")
    try:
        key = bytes.fromhex(raw.decode())
    except (ValueError, UnicodeDecodeError):
        key = raw
    if len(key) < 16:
        raise OpsError("signing key must be at least 16 bytes")
    return key


def key_id(key: bytes) -> str:
    return hashlib.sha256(b"key-id:" + key).hexdigest()[:12]


def sign(body: Any, key: bytes) -> dict[str, str]:
    return {"alg": "HMAC-SHA256", "key_id": key_id(key), "value": hmac.new(key, canonical(body), "sha256").hexdigest()}


def check_signature(body: Any, sig: dict[str, str], key: bytes) -> bool:
    want = hmac.new(key, canonical(body), "sha256").hexdigest()
    return sig.get("alg") == "HMAC-SHA256" and hmac.compare_digest(want, str(sig.get("value", "")))


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ------------------------------------------------------------------ DB specs (pluggable list)
ROLES = ("harness", "connector", "identity")


@dataclass(frozen=True)
class DbSpec:
    """One database in a data directory. ``rel`` is relative to the data dir and is the restore layout."""

    name: str
    rel: str
    role: str = "connector"
    optional: bool = False

    def path(self, data_dir: Path) -> Path:
        return data_dir / self.rel


def parse_db_spec(text: str) -> DbSpec:
    """``name=relpath[:role][?]`` e.g. ``harness=harness.db:harness``, ``identity=identity.db:identity?`` (? = optional)."""
    name, _, rest = text.partition("=")
    if not name or not rest:
        raise OpsError(f"bad --db spec {text!r}; want name=relpath[:role][?]")
    optional = rest.endswith("?")
    rest = rest.rstrip("?")
    rel, role = rest, ""
    if ":" in rest and rest.rsplit(":", 1)[1] in ROLES:
        rel, role = rest.rsplit(":", 1)
    role = role or ("harness" if name == "harness" else "identity" if name == "identity" else "connector")
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise OpsError(f"db path must be relative to the data dir: {rel!r}")
    return DbSpec(name=name, rel=rel.replace("\\", "/"), role=role, optional=optional)


DEFAULT_DBS = ["harness=harness.db:harness", "mail=mail.db:connector", "identity=identity.db:identity?"]


# ------------------------------------------------------------------ sqlite helpers
def connect(path: str | Path, *, ro: bool = False, fk: bool = True) -> sqlite3.Connection:
    p = Path(path)
    if ro:
        c = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True, timeout=10, isolation_level=None)
    else:
        c = sqlite3.connect(p, timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=10000")
    if fk:
        c.execute("PRAGMA foreign_keys=ON")
    return c


def online_backup(src_path: str | Path, dst_path: str | Path) -> None:
    """Consistent copy of a possibly-live DB via the SQLite online backup API; the result is one self-contained file."""
    if not Path(src_path).exists():
        raise OpsError(f"database not found: {src_path}")
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()
    src = sqlite3.connect(src_path, timeout=10)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)  # single step: one read snapshot even while the engine keeps writing
        dst.execute("PRAGMA journal_mode=DELETE")  # no -wal/-shm sidecars: the file alone is the backup
        dst.commit()
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise OpsError(f"integrity_check failed on backup of {src_path}")
    finally:
        dst.close()
        src.close()


def _row_hash(table: str, row: sqlite3.Row) -> str:
    vals = [v.hex() if isinstance(v, (bytes, bytearray)) else v for v in tuple(row)]
    return hashlib.sha256(canonical([table, vals])).hexdigest()


def logical_digest(conn: sqlite3.Connection) -> str:
    """sha256 over schema text + every row of every table + user_version. Independent of file layout/journal mode."""
    h = hashlib.sha256()
    h.update(f"user_version={conn.execute('PRAGMA user_version').fetchone()[0]}\n".encode())
    objs = conn.execute(
        "SELECT type, name, COALESCE(sql,'') FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
    for t, n, s in objs:
        h.update(canonical([t, n, s]))
    tables = [n for t, n, _ in objs if t == "table"]
    for t in sorted(tables):
        for row in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid'):
            h.update(_row_hash(t, row).encode())
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        for row in conn.execute("SELECT * FROM sqlite_sequence ORDER BY name"):
            h.update(_row_hash("sqlite_sequence", row).encode())
    return h.hexdigest()


def digest_file(path: str | Path) -> str:
    c = connect(path, ro=True, fk=False)
    try:
        return logical_digest(c)
    finally:
        c.close()


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def pending_effects(conn: sqlite3.Connection) -> dict[str, Any]:
    """State that MUST survive a restore bit-for-bit: unresolved ledger rows, open waits, pending approvals, receipts.

    ``UNKNOWN_OUTCOME`` is not a status in the frozen harness.sql; the unresolved set is "ledger status not in
    COMMITTED/FAILED/COMPENSATED" (today: PREPARED), so a future unresolved status is captured automatically.
    """
    if not has_table(conn, "idempotency_ledger"):
        return {"applicable": False}
    marks = ",".join("?" * len(RESOLVED_LEDGER))
    unresolved = [dict(r) for r in conn.execute(
        "SELECT idem_key, job_id, node_id, connector, action, request_hash, status FROM idempotency_ledger"
        f" WHERE status NOT IN ({marks}) ORDER BY idem_key", RESOLVED_LEDGER)]
    waits = [dict(r) for r in conn.execute(
        "SELECT wait_id, job_id, node_id, wait_kind, match_spec, wake_at FROM waits WHERE status='OPEN' ORDER BY wait_id")]
    approvals = [dict(r) for r in conn.execute(
        "SELECT hitl_id, job_id, node_id, decision_nonce, expires_at FROM hitl_requests WHERE status='OPEN' ORDER BY hitl_id")]
    receipts = [dict(r) for r in conn.execute(
        "SELECT receipt_id, hitl_id, effect_node_id, request_hash, status, consumed_idem_key"
        " FROM dispatch_receipts ORDER BY receipt_id")]
    by_status = dict(Counter(r[0] for r in conn.execute("SELECT status FROM idempotency_ledger")))
    body: dict[str, Any] = {"applicable": True, "ledger_by_status": by_status, "unresolved_effects": unresolved,
                            "open_waits": waits, "pending_approvals": approvals, "receipts": receipts}
    body["digest"] = sha256_obj(body)
    return body


@contextlib.contextmanager
def exclusive_owner(db_path: str | Path) -> Iterator[None]:
    """Hold the harness single-owner lock (``<db>.owner.lock``) so no engine writes while ops mutates the DB."""
    from amber_harness import store as hstore

    lock = f"{db_path}.owner.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    if not hstore._try_lock(fd):
        os.close(fd)
        raise OpsError(f"{db_path} is owned by a live engine process; stop it first")
    try:
        yield
    finally:
        hstore._unlock(fd)
        os.close(fd)


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
