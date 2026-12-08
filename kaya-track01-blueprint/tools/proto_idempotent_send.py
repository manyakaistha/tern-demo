"""Prototype of the side-effect protocol (PREPARE -> act -> COMMIT, reconcile on restart),
exercised with a REAL `kill -9` of the worker process. This is the seed of
evals/chaos/test_kill9_no_duplicates.py in the product repo.

    python tools/proto_idempotent_send.py   -> runs both crash windows, asserts exactly-once delivery

Fake email provider = separate SQLite DB with UNIQUE(idempotency_key) and a lookup API,
which mirrors providers that accept an Idempotency-Key header (or our own local inbox
simulator). The harness never re-sends a PREPARED action without reconcile() first.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HARNESS_SQL = Path(__file__).resolve().parents[1] / "schemas" / "harness.sql"
# A real hard kill with no cleanup: SIGKILL on POSIX; on Windows os.kill(pid, 9) is TerminateProcess(exit code 9).
HARD_KILL = 9 if os.name == "nt" else signal.SIGKILL
HARD_KILL_RETURNCODE = 9 if os.name == "nt" else -signal.SIGKILL


def connect(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=FULL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def idem_key(job_id: str, node_id: str, action: str, args: dict) -> str:
    return hashlib.sha256(f"{job_id}|{node_id}|{action}|{json.dumps(args, sort_keys=True)}".encode()).hexdigest()


class FakeEmailProvider:
    def __init__(self, path: str):
        self.c = connect(path)
        self.c.execute("CREATE TABLE IF NOT EXISTS sent (idempotency_key TEXT PRIMARY KEY, message_id TEXT, to_addr TEXT, body TEXT)")

    def send(self, key: str, to: str, body: str) -> str:
        mid = f"<{key[:12]}@amber.local>"
        # provider-side idempotency: same key => same message, no second delivery
        self.c.execute("INSERT OR IGNORE INTO sent VALUES (?,?,?,?)", (key, mid, to, body))
        return mid

    def lookup(self, key: str) -> str | None:
        r = self.c.execute("SELECT message_id FROM sent WHERE idempotency_key=?", (key,)).fetchone()
        return r[0] if r else None

    def count(self, to: str) -> int:
        return self.c.execute("SELECT COUNT(*) FROM sent WHERE to_addr=?", (to,)).fetchone()[0]


def run_node(db: str, provider_db: str, crash_at: str | None) -> str:
    """Execute node rfq_send:V-B. crash_at in {None, 'after_prepare', 'after_send'}."""
    c = connect(db)
    prov = FakeEmailProvider(provider_db)
    job, node, action, args = "job_01JDEMO0000000000000000000", "rfq_send:V-B", "send_rfq", {"to": "bids@tarnhollow.example", "template": "rfq_v1"}
    key = idem_key(job, node, action, args)
    row = c.execute("SELECT status, external_ref FROM idempotency_ledger WHERE idem_key=?", (key,)).fetchone()
    if row and row[0] == "COMMITTED":
        return f"short-circuit COMMITTED {row[1]}"
    if row and row[0] == "PREPARED":
        found = prov.lookup(key)                      # reconcile BEFORE any re-send
        if found:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE idempotency_ledger SET status='COMMITTED', external_ref=?, committed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE idem_key=?", (found, key))
            c.execute("INSERT INTO event_log(job_id,event_type,node_id,payload,dedupe_key,plan_version) VALUES (?,?,?,?,?,1)",
                      (job, "SIDE_EFFECT_COMMITTED", node, json.dumps({"key": key, "ref": found, "via": "reconcile"}), f"commit:{key}"))
            c.execute("COMMIT")
            return f"reconciled (already delivered) {found}"
    else:
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status) VALUES (?,?,?,?,?,?, 'PREPARED')",
                  (key, job, node, "email", action, hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()))
        c.execute("INSERT INTO event_log(job_id,event_type,node_id,payload,dedupe_key,plan_version) VALUES (?,?,?,?,?,1)",
                  (job, "SIDE_EFFECT_PREPARED", node, json.dumps({"key": key}), f"prepare:{key}"))
        c.execute("COMMIT")
    if crash_at == "after_prepare":
        os.kill(os.getpid(), HARD_KILL)
    mid = prov.send(key, args["to"], "RFQ SWG-480V-DC02")
    if crash_at == "after_send":
        os.kill(os.getpid(), HARD_KILL)
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE idempotency_ledger SET status='COMMITTED', external_ref=?, committed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE idem_key=?", (mid, key))
    c.execute("INSERT INTO event_log(job_id,event_type,node_id,payload,dedupe_key,plan_version) VALUES (?,?,?,?,?,1)",
              (job, "SIDE_EFFECT_COMMITTED", node, json.dumps({"key": key, "ref": mid}), f"commit:{key}"))
    c.execute("COMMIT")
    return f"sent {mid}"


def scenario(crash_at: str) -> dict:
    tmp = tempfile.mkdtemp(prefix="amber_kill9_")
    db, pdb = f"{tmp}/harness.db", f"{tmp}/provider.db"
    c = connect(db)
    c.executescript(HARNESS_SQL.read_text(encoding="utf-8"))
    c.execute("INSERT INTO jobs(job_id,goal_text,goal_spec) VALUES ('job_01JDEMO0000000000000000000','procure SWG-480V-DC02','{}')")
    c.close()
    me = [sys.executable, "-I", __file__, "--worker", db, pdb]
    first = subprocess.run(me + [crash_at], capture_output=True, text=True)
    second = subprocess.run(me + ["none"], capture_output=True, text=True)
    third = subprocess.run(me + ["none"], capture_output=True, text=True)   # idempotent re-run after success
    prov = FakeEmailProvider(pdb)
    c = connect(db)
    return {
        "crash_at": crash_at,
        "first_returncode": first.returncode,          # HARD_KILL_RETURNCODE (-9 POSIX, 9 Windows)
        "second": second.stdout.strip(),
        "third": third.stdout.strip(),
        "emails_delivered": prov.count("bids@tarnhollow.example"),
        "ledger_status": c.execute("SELECT status FROM idempotency_ledger").fetchall(),
        "events": [r[0] for r in c.execute("SELECT event_type FROM event_log ORDER BY seq")],
    }


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        _, _, db, pdb, crash = sys.argv
        print(run_node(db, pdb, None if crash == "none" else crash))
        sys.exit(0)
    ok = True
    for crash in ("after_prepare", "after_send"):
        r = scenario(crash)
        good = r["first_returncode"] == HARD_KILL_RETURNCODE and r["emails_delivered"] == 1 and r["ledger_status"] == [("COMMITTED",)] and r["third"].startswith("short-circuit")
        ok &= good
        print(("PASS " if good else "FAIL ") + json.dumps(r))
    sys.exit(0 if ok else 1)
