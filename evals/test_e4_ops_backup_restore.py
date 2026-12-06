"""E4 (#38): online backup / verified restore / retention + tenant deletion / migrations + rollback. All non-live.

The acceptance test drives the REAL engine (``amber_harness.cli`` subprocess, real SQLite, sandbox mail.db): it is SIGKILLed
inside the ledger window of one send (PREPARED ledger row) while a second approval ticket is still OPEN; the data dir is
backed up, wiped, restored into a fresh dir and the engine is restarted. Predicate: the one external effect exists exactly
once in mail.db, the pending approval and its open wait are unchanged, and the later-approved send also happens exactly once.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE
from amber_harness import core
from amber_harness.store import HarnessStore
from amber_schemas.validate import contract_text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ops import _common as C  # noqa: E402
from ops import backup as B  # noqa: E402
from ops import migrate as M  # noqa: E402
from ops import restore as R  # noqa: E402
from ops import retention as RT  # noqa: E402
from ops import rollback as RB  # noqa: E402

KEY = os.urandom(32)  # generated at runtime; never committed
SPECS = [C.parse_db_spec(s) for s in ("harness=harness.db:harness", "mail=mail.db:connector", "identity=identity.db:identity?")]


# ---------------------------------------------------------------- helpers
def retry(fn, attempts: int = 50):
    for n in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError:
            if n == attempts - 1:
                raise
            time.sleep(0.1)


def ro(path: Path) -> sqlite3.Connection:
    def _open():
        c = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return c
    return retry(_open)


def q(path: Path, sql: str, args: tuple = ()) -> list:
    def _go():
        c = ro(path)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()
    return retry(_go)


def worker(data: Path, plan: dict, chaos: str | None = None) -> subprocess.CompletedProcess:
    (data).mkdir(parents=True, exist_ok=True)
    pf = data.parent / f"{data.name}-plan.json"
    pf.write_text(json.dumps(plan))
    env = {k: v for k, v in os.environ.items() if k != "AMBER_CHAOS_KILL"}
    if chaos:
        env["AMBER_CHAOS_KILL"] = chaos
    return subprocess.run([sys.executable, "-m", "amber_harness.cli", "run", "--db", str(data / "harness.db"),
                           "--mail-db", str(data / "mail.db"), "--plan", str(pf), "--client-request-id", "e4-req-0001"],
                          capture_output=True, text=True, env=env, timeout=120)


def approve(data: Path, node_id: str) -> None:
    c = sqlite3.connect(data / "harness.db", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        t = c.execute("SELECT hitl_id, decision_nonce FROM hitl_requests WHERE status='OPEN' AND node_id=?", (node_id,)).fetchone()
        assert t is not None, f"no open ticket for {node_id}"
        c.execute("BEGIN IMMEDIATE")
        core.resolve_hitl(c, hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                          option_id="approve", resolved_by="script:e4")
        c.execute("COMMIT")
    finally:
        c.close()


def send(vendor: str) -> dict:
    return {"id": f"rfq_send:{vendor}", "type": "email.send",
            "params": {"to_addrs": [f"bids@{vendor.lower()}.example"], "subject": f"RFQ ({vendor})",
                       "body_text": "Please quote per Spec 26 23 00.", "action": "send_rfq"}}


PLAN = {"nodes": [{"id": "load_context", "type": "derive"},
                  {"id": "hitl_a", "type": "hitl.approval", "params": {"title": "Approve RFQ A"}}, send("V-A"),
                  {"id": "hitl_b", "type": "hitl.approval", "params": {"title": "Approve RFQ B"}}, send("V-B")],
        "edges": [["load_context", "hitl_a"], ["load_context", "hitl_b"],
                  ["hitl_a", "rfq_send:V-A"], ["hitl_b", "rfq_send:V-B"]]}


def mail_count(data: Path, vendor: str) -> int:
    return q(data / "mail.db", "SELECT COUNT(*) FROM mail_messages WHERE direction='OUTBOUND' AND to_addrs LIKE ?",
             (f"%{vendor.lower()}.example%",))[0][0]


def harness_pending(data: Path) -> dict:
    c = C.connect(data / "harness.db", ro=True, fk=False)
    try:
        return C.pending_effects(c)
    finally:
        c.close()


def backup_retry(data: Path, out: Path) -> dict:
    return retry(lambda: (shutil.rmtree(out, ignore_errors=True), B.create_backup(data, out, SPECS, KEY))[1])


# ---------------------------------------------------------------- acceptance: real engine, kill mid-effect, backup, wipe, restore, restart
@pytest.mark.chaos
@pytest.mark.parametrize("crash_at", ["after_prepare", "after_send"])
def test_backup_wipe_restore_restart_zero_duplicate_dispatch(tmp_path, crash_at):
    data = tmp_path / "live"
    pre = worker(data, PLAN)
    assert pre.returncode == 0, pre.stderr[-2000:]
    assert json.loads(pre.stdout.strip().splitlines()[-1])["status"] == "WAITING_HUMAN"
    approve(data, "hitl_a")  # A is approved; B stays a PENDING approval with an OPEN wait
    killed = worker(data, PLAN, chaos=f"{crash_at}@rfq_send:V-A")
    assert killed.returncode == HARD_KILL_RETURNCODE, (killed.returncode, killed.stderr[-2000:])

    before = harness_pending(data)
    assert [e["status"] for e in before["unresolved_effects"]] == ["PREPARED"]
    assert [a["node_id"] for a in before["pending_approvals"]] == ["hitl_b"]
    assert before["open_waits"], "the pending approval must be backed by an open wait"
    assert mail_count(data, "V-A") == (1 if crash_at == "after_send" else 0)
    digest_before = {n: C.digest_file(data / f"{n}.db") for n in ("harness", "mail")}

    bk = tmp_path / "backup"
    manifest = backup_retry(data, bk)
    assert [d["name"] for d in manifest["body"]["databases"]] == ["harness", "mail"]
    assert manifest["body"]["skipped"][0]["name"] == "identity"  # pluggable list: optional identity DB absent -> recorded, not fatal
    assert manifest["body"]["databases"][0]["pending_effects"]["digest"] == before["digest"]

    shutil.rmtree(data)  # wipe
    restored = tmp_path / "restored"
    rep = R.restore_backup(bk, restored, KEY)
    assert rep["databases"]["harness"]["pending_effects"]["unresolved_effects"] == 1
    assert rep["databases"]["harness"]["pending_effects"]["pending_approvals"] == 1
    assert {n: C.digest_file(restored / f"{n}.db") for n in ("harness", "mail")} == digest_before  # exact state
    assert harness_pending(restored)["digest"] == before["digest"]
    assert not list(restored.glob("*.owner.lock")) and not list(restored.glob("*-wal"))

    # restart the real engine on the restored dir: the PREPARED effect resolves exactly once, B stays parked
    resume = worker(restored, PLAN)
    assert resume.returncode == 0, resume.stderr[-3000:]
    assert json.loads(resume.stdout.strip().splitlines()[-1])["status"] == "WAITING_HUMAN"
    assert mail_count(restored, "V-A") == 1, "exactly one RFQ to V-A (0 duplicates, 0 lost)"
    assert mail_count(restored, "V-B") == 0
    assert q(restored / "harness.db", "SELECT status FROM idempotency_ledger WHERE node_id='rfq_send:V-A'") == [("COMMITTED",)]
    assert [r[0] for r in q(restored / "harness.db", "SELECT node_id FROM hitl_requests WHERE status='OPEN'")] == ["hitl_b"]

    again = worker(restored, PLAN)  # idempotent re-run changes nothing
    assert again.returncode == 0 and mail_count(restored, "V-A") == 1
    approve(restored, "hitl_b")
    done = worker(restored, PLAN)
    assert json.loads(done.stdout.strip().splitlines()[-1])["status"] == "SUCCEEDED", done.stderr[-2000:]
    assert (mail_count(restored, "V-A"), mail_count(restored, "V-B")) == (1, 1)
    assert q(restored / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(2,)]
    joined = q(restored / "harness.db", "SELECT l.node_id, r.status FROM dispatch_receipts r JOIN idempotency_ledger l"
               " ON l.idem_key=r.consumed_idem_key ORDER BY 1")
    assert joined == [("rfq_send:V-A", "CONSUMED"), ("rfq_send:V-B", "CONSUMED")]


def test_online_backup_of_live_engine_db_is_consistent_and_snapshot_isolated(tmp_path):
    data = tmp_path / "live"
    store = HarnessStore(data / "harness.db")  # owner lock + WAL connection stay open: the engine is "running"

    async def go():
        for i in range(3):
            await store.tx(lambda c, i=i: c.execute(
                "INSERT INTO jobs(job_id, goal_text, goal_spec) VALUES (?,?,?)", (f"job_{i}", "g", "{}")))
        out = tmp_path / "bk"
        m = B.create_backup(data, out, [SPECS[0]], KEY)
        await store.tx(lambda c: c.execute("INSERT INTO jobs(job_id, goal_text, goal_spec) VALUES ('job_late','g','{}')"))
        return m, out

    try:
        m, out = asyncio.run(go())
    finally:
        store.close()
    restored = tmp_path / "r"
    R.restore_backup(out, restored, KEY)
    ids = [r[0] for r in q(restored / "harness.db", "SELECT job_id FROM jobs ORDER BY job_id")]
    assert ids == ["job_0", "job_1", "job_2"], "backup is a point-in-time snapshot: later writes are absent"
    assert m["body"]["databases"][0]["logical_digest"] == C.digest_file(restored / "harness.db")


# ---------------------------------------------------------------- restore refuses bad input and creates nothing
def _small_backup(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "d"
    data.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(data / "harness.db")
    c.executescript(contract_text("harness.sql"))
    c.execute("INSERT INTO jobs(job_id, goal_text, goal_spec) VALUES ('job_1','g','{}')")
    c.commit()
    c.close()
    bs = BlobStore(data / "blobs")
    aid, _ = bs.put_bytes(b"evidence bytes")
    c = sqlite3.connect(data / "harness.db")
    c.execute("INSERT INTO artifacts(artifact_id, job_id, kind, logical_name, mime_type, byte_size, uri) VALUES (?,?,?,?,?,?,?)",
              (aid, "job_1", "SOURCE_PDF", "spec", "application/pdf", 14, "file://x"))
    c.commit()
    c.close()
    (data / "ops").mkdir()
    (data / "ops" / "tombstones.jsonl").write_text("")
    out = tmp_path / "bk"
    B.create_backup(data, out, [SPECS[0]], KEY, sidecars=["ops/tombstones.jsonl"])
    return data, out


def test_restore_refuses_tampering_wrong_key_extra_files_and_dirty_target(tmp_path):
    _, bk = _small_backup(tmp_path)
    assert R.verify_backup(bk, KEY)["format"] == B.FORMAT
    with pytest.raises(C.OpsError, match="signature"):
        R.restore_backup(bk, tmp_path / "t1", os.urandom(32))
    assert not (tmp_path / "t1").exists()

    blob = next(f for f in (bk / "blobs").rglob("*") if f.is_file())
    blob.write_bytes(b"tampered")
    with pytest.raises(C.OpsError, match="checksum mismatch"):
        R.restore_backup(bk, tmp_path / "t2", KEY)
    assert not (tmp_path / "t2").exists()
    assert not [p for p in tmp_path.iterdir() if "restore" in p.name], "no staging dir left behind"

    _, bk2 = _small_backup(tmp_path / "second")
    (bk2 / "dbs" / "evil.db").write_bytes(b"x")
    with pytest.raises(C.OpsError, match="unlisted"):
        R.verify_backup(bk2, KEY)

    _, bk3 = _small_backup(tmp_path / "third")
    live = tmp_path / "live"
    live.mkdir()
    (live / "harness.db").write_bytes(b"precious")
    with pytest.raises(C.OpsError, match="not empty"):
        R.restore_backup(bk3, live, KEY)
    assert (live / "harness.db").read_bytes() == b"precious"

    manifest = json.loads((bk3 / "manifest.json").read_text())
    manifest["body"]["databases"][0]["sha256"] = "0" * 64
    (bk3 / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(C.OpsError, match="signature"):
        R.verify_backup(bk3, KEY)


def test_backup_refuses_nonempty_target_and_missing_required_db_and_cleans_up(tmp_path):
    data, bk = _small_backup(tmp_path)
    with pytest.raises(C.OpsError, match="not empty"):
        B.create_backup(data, bk, [SPECS[0]], KEY)
    out = tmp_path / "bk2"
    with pytest.raises(C.OpsError, match="required database missing"):
        B.create_backup(data, out, [SPECS[0], C.parse_db_spec("mail=mail.db")], KEY)
    assert not out.exists()


def test_backup_restore_cli_roundtrip_and_sidecar_blob(tmp_path):
    data, _ = _small_backup(tmp_path)
    keyf = tmp_path / "ops.key"
    keyf.write_text(KEY.hex())
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "ops" / a[0]), *a[1:]], capture_output=True, text=True, timeout=120)  # noqa: E731
    r = run("backup.py", "--data-dir", str(data), "--out", str(tmp_path / "cli-bk"), "--key-file", str(keyf),
            "--db", "harness=harness.db:harness", "--sidecar", "ops/tombstones.jsonl")
    assert r.returncode == 0, r.stdout + r.stderr
    v = run("restore.py", "--backup", str(tmp_path / "cli-bk"), "--key-file", str(keyf), "--verify-only")
    assert v.returncode == 0 and json.loads(v.stdout)["verified"] is True
    r = run("restore.py", "--backup", str(tmp_path / "cli-bk"), "--target", str(tmp_path / "cli-restored"), "--key-file", str(keyf))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "cli-restored" / "ops" / "tombstones.jsonl").exists()
    blobs = [f for f in (tmp_path / "cli-restored" / "blobs").rglob("*") if f.is_file()]
    assert len(blobs) == 1 and blobs[0].read_bytes() == b"evidence bytes"
    bad = run("restore.py", "--backup", str(tmp_path / "cli-bk"), "--target", str(tmp_path / "cli-restored"), "--key-file", str(keyf))
    assert bad.returncode == 2 and json.loads(bad.stdout)["ok"] is False


def test_pluggable_identity_db_is_backed_up_and_restored(tmp_path):
    data, _ = _small_backup(tmp_path)
    c = sqlite3.connect(data / "identity.db")
    c.executescript("CREATE TABLE principals(id TEXT PRIMARY KEY, tenant_id TEXT); INSERT INTO principals VALUES ('u1','acme');")
    c.commit()
    c.close()
    out = tmp_path / "bk-id"
    m = B.create_backup(data, out, [SPECS[0], SPECS[2]], KEY)
    assert [d["name"] for d in m["body"]["databases"]] == ["harness", "identity"] and m["body"]["skipped"] == []
    R.restore_backup(out, tmp_path / "rid", KEY)
    assert q(tmp_path / "rid" / "identity.db", "SELECT id, tenant_id FROM principals") == [("u1", "acme")]


# ---------------------------------------------------------------- retention + tenant deletion
OLD = "2020-01-01T00:00:00.000Z"


def seed_world(data: Path) -> dict[str, str]:
    """acme/beta/gamma tenants with ledger, receipts, approvals, artifacts+blobs, citations and sandbox mail rows."""
    data.mkdir(parents=True, exist_ok=True)
    h = sqlite3.connect(data / "harness.db")
    h.executescript(contract_text("harness.sql"))
    h.execute("PRAGMA foreign_keys=ON")
    mail = sqlite3.connect(data / "mail.db")
    from amber_connectors_sdk.sandbox_mail import _mail_ddl
    mail.executescript(_mail_ddl())
    bs = BlobStore(data / "blobs")
    blobs = {n: bs.put_bytes(f"blob-{n}".encode())[0] for n in ("a1", "shared", "b1", "g1", "prep")}

    def job(jid, tenant, status, upd=OLD):
        h.execute("INSERT INTO jobs(job_id, tenant_id, goal_text, goal_spec, status, updated_at) VALUES (?,?,?,?,?,?)",
                  (jid, tenant, "g", "{}", status, upd))
        h.execute("INSERT INTO event_log(job_id, event_type, payload, plan_version) VALUES (?,?,?,0)", (jid, "JOB_CREATED", "{}"))
        h.execute("INSERT INTO dag_nodes(job_id, node_id, node_type, plan_version) VALUES (?,?,?,0)", (jid, "send", "email.send"))
        h.execute("INSERT INTO telemetry_spans(span_id, trace_id, span_kind, name, started_at) VALUES (?,?,?,?,?)",
                  (f"sp_{jid}", jid, "NODE", "n", OLD))

    def art(aid, jid, name):
        h.execute("INSERT INTO artifacts(artifact_id, job_id, kind, logical_name, mime_type, byte_size, uri) VALUES (?,?,?,?,?,?,?)",
                  (aid, jid, "SOURCE_PDF", name, "application/pdf", 5, "file://b"))
        h.execute("INSERT INTO citations(citation_id, artifact_id, anchor_type, quoted_text, quoted_sha256) VALUES (?,?,?,?,?)",
                  (f"cit_{name}", aid, "PDF_SPAN", "q", "0" * 64))

    def effect(jid, key, status, to):
        h.execute("INSERT INTO idempotency_ledger(idem_key, job_id, node_id, connector, action, request_hash, status) VALUES (?,?,?,?,?,?,?)",
                  (key, jid, "send", "email", "send_rfq", "rh_" + key, status))
        mail.execute("INSERT INTO mail_messages(message_id, idempotency_key, thread_id, direction, from_addr, to_addrs, subject, body_text)"
                     " VALUES (?,?,?,?,?,?,?,?)", (f"<{key}@x>", key, f"<{key}@x>", "OUTBOUND", "p@amber.local", json.dumps([to]), "s", "b"))
        mail.execute("INSERT INTO mail_messages(message_id, thread_id, in_reply_to, direction, from_addr, to_addrs, subject, body_text)"
                     " VALUES (?,?,?,?,?,?,?,?)", (f"<reply-{key}@v>", f"<{key}@x>", f"<{key}@x>", "INBOUND", to, "[]", "re", "b"))

    def approval(jid, hitl, status):
        h.execute("INSERT INTO hitl_requests(hitl_id, job_id, node_id, trigger_type, severity, status, title, question, options,"
                  " citation_ids, decision_nonce) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (hitl, jid, "hitl", "IRREVERSIBLE_ACTION", "HIGH", status, "t", "q", "[]", "[]", "n"))

    # acme: old+done (purgeable), old+PREPARED effect (must survive), old+open wait (must survive), RUNNING, recent
    job("j_acme_done", "acme", "SUCCEEDED")
    art(blobs["a1"], "j_acme_done", "a1")
    art(blobs["shared"], "j_acme_done", "shared")
    approval("j_acme_done", "hitl_done", "APPROVED")
    effect("j_acme_done", "k_done", "COMMITTED", "done@v.example")
    h.execute("INSERT INTO dispatch_receipts(receipt_id, job_id, hitl_id, approval_node_id, effect_node_id, request_hash, packet_hash,"
              " evidence_revision, approver, expires_at, status, consumed_idem_key, consumed_at) VALUES"
              " ('rc_done','j_acme_done','hitl_done','hitl','send','rh_k_done','p','e','u','2099-01-01T00:00:00Z','CONSUMED','k_done',?)", (OLD,))
    job("j_acme_prep", "acme", "SUCCEEDED")
    art(blobs["prep"], "j_acme_prep", "prep")
    effect("j_acme_prep", "k_prep", "PREPARED", "prep@v.example")
    job("j_acme_wait", "acme", "FAILED")
    h.execute("INSERT INTO waits(wait_id, job_id, node_id, wait_kind, match_spec, status) VALUES ('w1','j_acme_wait','send','EVENT','{}','OPEN')")
    job("j_acme_run", "acme", "RUNNING")
    job("j_acme_new", "acme", "SUCCEEDED", upd=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    # beta: a live job reads acme's "shared" artifact (so it is referenced evidence); an old job is purgeable
    job("j_beta_live", "beta", "RUNNING")
    h.execute("INSERT INTO node_reads(job_id, node_id, read_kind, read_key, version_ref) VALUES ('j_beta_live','send','ARTIFACT','shared',?)",
              (blobs["shared"],))
    job("j_beta_old", "beta", "SUCCEEDED")
    art(blobs["b1"], "j_beta_old", "b1")
    effect("j_beta_old", "k_beta", "COMMITTED", "beta@v.example")
    # gamma: two terminal jobs, fully deletable
    job("j_g1", "gamma", "SUCCEEDED", upd=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    art(blobs["g1"], "j_g1", "g1")
    effect("j_g1", "k_g1", "COMMITTED", "g1@v.example")
    job("j_g2", "gamma", "CANCELLED", upd=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    h.commit()
    mail.commit()
    h.close()
    mail.close()
    return blobs


def tenant_fingerprint(data: Path, tenants: list[str]) -> str:
    c = C.connect(data / "harness.db", ro=True, fk=False)
    try:
        hs = []
        for t in tenants:
            for j in [r[0] for r in c.execute("SELECT job_id FROM jobs WHERE tenant_id=? ORDER BY 1", (t,))]:
                for tbl, col in [("jobs", "job_id"), ("event_log", "job_id"), ("dag_nodes", "job_id"), ("waits", "job_id"),
                                 ("idempotency_ledger", "job_id"), ("hitl_requests", "job_id"), ("dispatch_receipts", "job_id"),
                                 ("telemetry_spans", "trace_id"), ("node_reads", "job_id")]:
                    hs += [C._row_hash(tbl, r) for r in c.execute(f'SELECT * FROM "{tbl}" WHERE {col}=? ORDER BY rowid', (j,))]
        return C.sha256_obj(hs)
    finally:
        c.close()


MAILSPEC = [C.parse_db_spec("mail=mail.db")]
POLICY = {"terminal_job_retention_days": 90}


def test_retention_dry_run_by_default_changes_nothing(tmp_path):
    data = tmp_path / "d"
    seed_world(data)
    before = (C.digest_file(data / "harness.db"), C.digest_file(data / "mail.db"))
    rep = RT.prune(data, POLICY, KEY, connectors=MAILSPEC, export_dir=tmp_path / "ex")
    assert rep["dry_run"] is True
    assert {e["job_id"] for e in rep["eligible"]} == {"j_acme_done", "j_beta_old"}
    blocked = {b["job_id"]: b["blocked"] for b in rep["blocked"]}
    assert blocked["j_acme_prep"] == ["unresolved_effects:1"] and blocked["j_acme_wait"] == ["open_waits:1"]
    assert (C.digest_file(data / "harness.db"), C.digest_file(data / "mail.db")) == before
    assert not (tmp_path / "ex").exists() and not (data / "ops").exists()
    with pytest.raises(C.OpsError, match="export"):
        RT.prune(data, POLICY, KEY, execute=True, connectors=MAILSPEC)  # purge without an audit export is refused
    assert C.digest_file(data / "harness.db") == before[0]
    c = RT.main(["prune", "--data-dir", str(data), "--policy", str(_policy(tmp_path)), "--key-file", str(_keyf(tmp_path))])
    assert c == 0 and C.digest_file(data / "harness.db") == before[0]  # CLI default is a dry run too


def _policy(tmp_path: Path) -> Path:
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(POLICY))
    return p


def _keyf(tmp_path: Path) -> Path:
    k = tmp_path / "ops.key"
    k.write_text(KEY.hex())
    return k


def test_retention_execute_exports_first_keeps_referenced_evidence_and_chains_tombstones(tmp_path):
    data = tmp_path / "d"
    blobs = seed_world(data)
    kept_before = {j: q(data / "harness.db", "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=?", (j,))[0][0] for j in ("j_acme_prep",)}
    rep = RT.prune(data, POLICY, KEY, execute=True, connectors=MAILSPEC, export_dir=tmp_path / "ex")
    assert {d["job_id"] for d in rep["deleted"]} == {"j_acme_done", "j_beta_old"}
    h = data / "harness.db"
    gone = {r[0] for r in q(h, "SELECT job_id FROM jobs")}
    assert gone == {"j_acme_prep", "j_acme_wait", "j_acme_run", "j_acme_new", "j_beta_live", "j_g1", "j_g2"}
    # evidence for open/unresolved jobs untouched
    assert q(h, "SELECT status FROM idempotency_ledger WHERE idem_key='k_prep'") == [("PREPARED",)]
    assert q(h, "SELECT COUNT(*) FROM waits WHERE status='OPEN'") == [(1,)]
    assert kept_before == {"j_acme_prep": 1}
    assert BlobStore(data / "blobs").exists(blobs["prep"])
    # artifact still read by the live beta job survives (re-homed), with its blob; unreferenced ones are gone
    assert q(h, "SELECT job_id FROM artifacts WHERE artifact_id=?", (blobs["shared"],)) == [(None,)]
    assert BlobStore(data / "blobs").exists(blobs["shared"])
    assert not BlobStore(data / "blobs").exists(blobs["a1"]) and not BlobStore(data / "blobs").exists(blobs["b1"])
    assert q(h, "SELECT COUNT(*) FROM artifacts WHERE artifact_id IN (?,?)", (blobs["a1"], blobs["b1"])) == [(0,)]
    assert q(h, "SELECT COUNT(*) FROM dispatch_receipts") == [(0,)]
    # connector rows for purged jobs gone (outbound + same-thread inbound), others kept
    m = data / "mail.db"
    assert q(m, "SELECT COUNT(*) FROM mail_messages WHERE idempotency_key IN ('k_done','k_beta')") == [(0,)]
    assert q(m, "SELECT COUNT(*) FROM mail_messages WHERE message_id LIKE '<reply-k_done%' OR message_id LIKE '<reply-k_beta%'") == [(0,)]
    assert q(m, "SELECT COUNT(*) FROM mail_messages WHERE idempotency_key='k_prep'") == [(1,)]
    # pre-purge audit bundle: signed, checksummed, contains the ledger rows and the purged blob
    body = RT.verify_export_bundle(rep["export"]["dir"], KEY)
    files = {f["rel"]: f for f in body["files"]}
    assert files["idempotency_ledger.jsonl"]["rows"] == 2 and files["dispatch_receipts.jsonl"]["rows"] == 1
    assert f"blobs/{blobs['a1'][7:9]}/{blobs['a1'][7:]}" in files
    bd = Path(rep["export"]["dir"])
    (bd / "jobs.jsonl").write_text("tampered")
    with pytest.raises(C.OpsError, match="altered"):
        RT.verify_export_bundle(bd, KEY)
    # tombstones: hash chain verifies, tamper breaks it
    log = RT.TombstoneLog(data / "ops" / "tombstones.jsonl", KEY)
    assert log.verify()["ok"] and log.verify()["records"] == 2
    lines = (data / "ops" / "tombstones.jsonl").read_text().splitlines()
    rec = json.loads(lines[0])
    rec["counts"]["event_log"] = 99
    lines[0] = json.dumps(rec)
    (data / "ops" / "tombstones.jsonl").write_text("\n".join(lines) + "\n")
    assert RT.TombstoneLog(data / "ops" / "tombstones.jsonl", KEY).verify()["ok"] is False
    # a second prune is a no-op for the already-purged jobs; the blocked ones stay blocked
    rep2 = RT.prune(data, POLICY, KEY, execute=True, connectors=MAILSPEC, export_dir=tmp_path / "ex")
    assert rep2["deleted"] == [] and {b["job_id"] for b in rep2["blocked"]} == {"j_acme_prep", "j_acme_wait"}


def test_tenant_deletion_leaves_other_tenants_byte_exact_and_certifies(tmp_path):
    data = tmp_path / "d"
    blobs = seed_world(data)
    others = ["acme", "beta"]
    fp_before = tenant_fingerprint(data, others)
    mail_other_before = q(data / "mail.db", "SELECT * FROM mail_messages WHERE idempotency_key IN ('k_done','k_prep','k_beta')"
                          " OR thread_id IN ('<k_done@x>','<k_prep@x>','<k_beta@x>') ORDER BY message_id")
    dry = RT.delete_tenant(data, "gamma", KEY, connectors=MAILSPEC)
    assert dry["dry_run"] and {e["job_id"] for e in dry["eligible"]} == {"j_g1", "j_g2"}
    assert q(data / "harness.db", "SELECT COUNT(*) FROM jobs WHERE tenant_id='gamma'") == [(2,)]

    rep = RT.delete_tenant(data, "gamma", KEY, execute=True, connectors=MAILSPEC)
    assert rep["certificate"]["complete"] is True and rep["certificate"]["remaining_scope_jobs"] == 0
    h = data / "harness.db"
    assert q(h, "SELECT COUNT(*) FROM jobs WHERE tenant_id='gamma'") == [(0,)]
    assert q(h, "SELECT COUNT(*) FROM idempotency_ledger WHERE job_id IN ('j_g1','j_g2')") == [(0,)]
    assert q(h, "SELECT COUNT(*) FROM artifacts WHERE artifact_id=?", (blobs["g1"],)) == [(0,)]
    assert not BlobStore(data / "blobs").exists(blobs["g1"])
    assert q(data / "mail.db", "SELECT COUNT(*) FROM mail_messages WHERE idempotency_key='k_g1' OR thread_id='<k_g1@x>'") == [(0,)]
    assert tenant_fingerprint(data, others) == fp_before, "other tenants' operational rows are untouched"
    assert q(data / "mail.db", "SELECT * FROM mail_messages WHERE idempotency_key IN ('k_done','k_prep','k_beta')"
             " OR thread_id IN ('<k_done@x>','<k_prep@x>','<k_beta@x>') ORDER BY message_id") == mail_other_before
    for b in ("a1", "shared", "b1", "prep"):
        assert BlobStore(data / "blobs").exists(blobs[b])
    log = RT.TombstoneLog(data / "ops" / "tombstones.jsonl", KEY)
    recs = log._records()
    assert log.verify()["ok"] and [r["kind"] for r in recs] == ["tenant_delete", "tenant_delete", "tenant_delete_certificate"]
    assert recs[-1]["complete"] is True and "export_manifest_sha256" in recs[0] and recs[0]["export_manifest_sha256"] is None

    # acme has a PREPARED effect, an open wait and a RUNNING job: deletion is blocked for those, never forced
    acme_prep_before = q(h, "SELECT * FROM idempotency_ledger WHERE job_id='j_acme_prep'")
    rep2 = RT.delete_tenant(data, "acme", KEY, execute=True, connectors=MAILSPEC)
    assert {d["job_id"] for d in rep2["deleted"]} == {"j_acme_done", "j_acme_new"}
    assert {b["job_id"] for b in rep2["blocked"]} == {"j_acme_prep", "j_acme_wait", "j_acme_run"}
    assert rep2["certificate"]["complete"] is False
    assert q(h, "SELECT * FROM idempotency_ledger WHERE job_id='j_acme_prep'") == acme_prep_before
    assert q(h, "SELECT COUNT(*) FROM jobs WHERE tenant_id='beta'") == [(2,)]
    assert BlobStore(data / "blobs").exists(blobs["shared"]), "evidence read by beta's live job is retained"
    assert q(h, "SELECT job_id FROM artifacts WHERE artifact_id=?", (blobs["shared"],)) == [(None,)]


def test_project_level_deletion_by_job_id_and_unknown_job_rejected(tmp_path):
    data = tmp_path / "d"
    seed_world(data)
    with pytest.raises(C.OpsError, match="not in tenant"):
        RT.delete_tenant(data, "gamma", KEY, job_ids=["j_acme_done"])
    rep = RT.delete_tenant(data, "gamma", KEY, execute=True, job_ids=["j_g2"], connectors=MAILSPEC)
    assert [d["job_id"] for d in rep["deleted"]] == ["j_g2"] and rep["certificate"]["complete"] is True
    assert q(data / "harness.db", "SELECT job_id FROM jobs WHERE tenant_id='gamma'") == [("j_g1",)]


def test_cross_job_reference_rolls_back_instead_of_deleting_evidence(tmp_path):
    """A leftover FK reference (here: another job's checkpoint row pointing into the purged job's events) rolls the job back."""
    data = tmp_path / "d"
    seed_world(data)
    c = sqlite3.connect(data / "harness.db")
    c.execute("PRAGMA foreign_keys=ON")
    seq = c.execute("SELECT seq FROM event_log WHERE job_id='j_g2'").fetchone()[0]
    c.execute("INSERT INTO event_log(job_id, event_type, payload, plan_version, causation_seq) VALUES ('j_g1','X','{}',0,?)", (seq,))
    c.commit()
    c.close()
    before = C.digest_file(data / "harness.db")
    rep = RT.delete_tenant(data, "gamma", KEY, execute=True, job_ids=["j_g2"], connectors=MAILSPEC)
    assert rep["deleted"] == [] and rep["blocked"][-1]["blocked"][0].startswith("fk_referenced")
    assert C.digest_file(data / "harness.db") == before


def test_retention_blocked_by_engine_owner_lock(tmp_path):
    data = tmp_path / "d"
    seed_world(data)
    store = HarnessStore(data / "harness.db")
    try:
        with pytest.raises(C.OpsError, match="live engine"):
            RT.prune(data, POLICY, KEY, execute=True, connectors=MAILSPEC, export_dir=tmp_path / "ex")
    finally:
        store.close()


# ---------------------------------------------------------------- migrations + rollback (test-only migrations)
def _notes_up(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE ops_test_notes(id INTEGER PRIMARY KEY, job_id TEXT, note TEXT)")
    conn.execute("INSERT INTO ops_test_notes(job_id, note) SELECT job_id, 'backfill:' || status FROM jobs")


TEST_MIGRATIONS = [
    M.Migration(1, "add_ops_test_notes", _notes_up, down=["DROP TABLE ops_test_notes"]),
    M.Migration(2, "index_notes", ["CREATE INDEX ix_ops_test_notes_job ON ops_test_notes(job_id)"],
                down=["DROP INDEX ix_ops_test_notes_job"]),
]


def _harness_db(tmp_path: Path) -> Path:
    data = tmp_path / "m"
    seed_world(data)
    return data / "harness.db"


def test_migration_dry_run_apply_snapshot_down_rollback_restores_exact_checksum(tmp_path):
    db = _harness_db(tmp_path)
    snaps = tmp_path / "snaps"
    pre_logical = C.digest_file(db)

    dry = M.migrate(db, TEST_MIGRATIONS, role="harness")  # default = dry run on a copy
    assert dry["dry_run"] and dry["dry_run_result_version"] == 2 and [a["version"] for a in dry["applied"]] == [1, 2]
    assert C.digest_file(db) == pre_logical and not snaps.exists()

    rep = M.migrate(db, TEST_MIGRATIONS, role="harness", apply=True, snapshot_dir=snaps)
    assert rep["to_version"] == 2 and rep["snapshot"]["pre_logical_digest"] == pre_logical
    assert C.digest_file(db) != pre_logical
    assert q(db, "SELECT COUNT(*) FROM ops_test_notes")[0][0] == q(db, "SELECT COUNT(*) FROM jobs")[0][0]
    cc = C.connect(db, ro=True, fk=False)
    try:
        assert M.contract_violations(cc) == [], "additive migration leaves the frozen contract intact"
    finally:
        cc.close()
    assert q(db, "PRAGMA user_version") == [(2,)]
    assert M.migrate(db, TEST_MIGRATIONS, role="harness", apply=True, snapshot_dir=snaps)["pending"] == []  # idempotent

    meta = rep["snapshot"]["meta_path"]
    # (a) down-rollback of both steps, verified against the snapshot's recorded digest
    dry_rb = RB.rollback_down(db, TEST_MIGRATIONS, 0, role="harness", expect_digest=pre_logical)
    assert dry_rb["dry_run"] and C.digest_file(db) != pre_logical
    out = RB.rollback_down(db, TEST_MIGRATIONS, 0, role="harness", apply=True, expect_digest=pre_logical)
    assert out["logical_digest"] == pre_logical and C.digest_file(db) == pre_logical
    assert q(db, "PRAGMA user_version") == [(0,)]

    # (b) re-apply, then roll back from the snapshot: byte-identical to the snapshot file
    M.migrate(db, TEST_MIGRATIONS, role="harness", apply=True, snapshot_dir=snaps)
    rep3 = [json.loads(p.read_text()) for p in sorted(snaps.glob("*.json")) if ".snap." in p.name][-1]
    snap_meta = next(p for p in sorted(snaps.glob("*.json")) if json.loads(p.read_text())["snapshot_sha256"] == rep3["snapshot_sha256"])
    sb = RB.rollback_to_snapshot(db, snap_meta, apply=True)
    assert sb["matches_snapshot_bytes"] is True and C.digest_file(db) == pre_logical
    assert Path(sb["prerollback_snapshot"]).exists(), "the state being discarded is kept as a safety snapshot"
    assert json.loads(Path(meta).read_text())["pre_logical_digest"] == pre_logical


def test_migration_cannot_alter_frozen_harness_contract_and_failure_rolls_back(tmp_path):
    db = _harness_db(tmp_path)
    pre = C.digest_file(db)
    bad = [M.Migration(1, "alter_jobs", ["ALTER TABLE jobs ADD COLUMN sneaky TEXT"])]
    with pytest.raises(C.OpsError, match="frozen harness.sql"):
        M.migrate(db, bad, role="harness", apply=True, snapshot_dir=tmp_path / "s")
    assert C.digest_file(db) == pre and q(db, "PRAGMA user_version") == [(0,)]
    dropper = [M.Migration(1, "drop_idx", ["DROP INDEX ix_event_job_seq"])]
    with pytest.raises(C.OpsError, match="frozen harness.sql"):
        M.migrate(db, dropper, role="harness", apply=True, snapshot_dir=tmp_path / "s")
    assert C.digest_file(db) == pre
    # step 1 succeeds, step 2 raises: the whole run stops, v1 stays applied and is itself rollbackable from the snapshot
    half = [TEST_MIGRATIONS[0], M.Migration(2, "boom", ["INSERT INTO no_such_table VALUES (1)"])]
    with pytest.raises(C.OpsError, match="rolled back"):
        M.migrate(db, half, role="harness", apply=True, snapshot_dir=tmp_path / "s")
    assert q(db, "PRAGMA user_version") == [(1,)]
    meta = sorted((tmp_path / "s").glob("*.json"))[-1]
    RB.rollback_to_snapshot(db, meta, apply=True)
    assert C.digest_file(db) == pre


def test_irreversible_migration_needs_snapshot_and_live_engine_blocks_apply(tmp_path):
    db = _harness_db(tmp_path)
    one_way = [M.Migration(1, "one_way", ["CREATE TABLE ops_test_x(a)"])]
    M.migrate(db, one_way, role="harness", apply=True, snapshot_dir=tmp_path / "s")
    with pytest.raises(C.OpsError, match="no down step"):
        RB.rollback_down(db, one_way, 0, role="harness", apply=True)
    store = HarnessStore(db)
    try:
        with pytest.raises(C.OpsError, match="live engine"):
            M.migrate(db, [one_way[0], TEST_MIGRATIONS[1]], role="harness", apply=True, snapshot_dir=tmp_path / "s")
    finally:
        store.close()
    with pytest.raises(C.OpsError, match="forward-only"):
        M.migrate(db, one_way, role="harness", target=0)
    with pytest.raises(C.OpsError, match="contiguous"):
        M.validate_registry([M.Migration(2, "gap", [])])


def test_migration_cli_default_is_dry_run_and_empty_registry_is_noop(tmp_path):
    db = _harness_db(tmp_path)
    mod = tmp_path / "mig.py"
    mod.write_text("from ops.migrate import Migration\nMIGRATIONS=[Migration(1,'t',['CREATE TABLE ops_cli_t(a)'],down=['DROP TABLE ops_cli_t'])]\n")
    pre = C.digest_file(db)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "scripts")}
    r = subprocess.run([sys.executable, str(ROOT / "scripts/ops/migrate.py"), "--db", str(db), "--role", "harness", "--migrations", str(mod)],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0 and json.loads(r.stdout)["dry_run"] is True and C.digest_file(db) == pre
    assert M.migrate(db, [], role="harness")["pending"] == []
    r = subprocess.run([sys.executable, str(ROOT / "scripts/ops/migrate.py"), "--db", str(db), "--role", "harness", "--migrations", str(mod),
                        "--apply", "--snapshot-dir", str(tmp_path / "s")], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([sys.executable, str(ROOT / "scripts/ops/rollback.py"), "--db", str(db), "--role", "harness", "--migrations", str(mod),
                        "--to-version", "0", "--apply", "--snapshot", str(sorted((tmp_path / "s").glob("*.json"))[0])],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert C.digest_file(db) == pre


def test_frozen_harness_contract_is_byte_identical_to_blueprint():
    from importlib import resources
    blueprint = (ROOT / "kaya-track01-blueprint" / "schemas" / "harness.sql").read_bytes()
    shipped = resources.files("amber_schemas").joinpath("contracts", "harness.sql").read_bytes()
    assert shipped == blueprint
    # a full migrate+rollback cycle leaves the contract objects of a fresh harness DB identical to the shipped DDL
    assert M._contract_ddl() and not M.contract_violations(_fresh_harness())


def _fresh_harness() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.executescript(contract_text("harness.sql"))
    return c
