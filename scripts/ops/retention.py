"""Retention pruning with pre-purge audit export, and verifiable tenant / job-set deletion.

    python scripts/ops/retention.py prune --data-dir var --policy policy.json --export-dir var/exports --key-file ops.key [--execute]
    python scripts/ops/retention.py delete-tenant --data-dir var --tenant acme [--job-id job_..] --key-file ops.key [--export-dir ..] [--execute]
    python scripts/ops/retention.py verify-tombstones --log var/ops/tombstones.jsonl --key-file ops.key

EVERY deletion is a DRY RUN unless ``--execute`` is given; the dry run prints exactly what would go and what is blocked.

Safety rules (enforced per job, tested):
  * only TERMINAL jobs (SUCCEEDED/FAILED/CANCELLED/BUDGET_EXCEEDED) are ever deleted; anything else is blocked;
  * a job with an unresolved ledger row (PREPARED), an OPEN wait, an OPEN approval ticket or an ACTIVE receipt is blocked;
  * artifacts still referenced by rows that stay (another job's supersedes / node outputs / node_reads / approval context) are
    retained with their blob (re-homed to ``job_id=NULL``, the schema's shared/project-level slot); a blob file is deleted only
    when no remaining row references it;
  * per job the delete runs in one transaction with deferred foreign keys and ``PRAGMA foreign_key_check`` before COMMIT, so a
    leftover reference rolls the whole job back instead of deleting evidence;
  * ``prune`` writes a signed, checksummed audit bundle (rows as JSONL + the blobs about to be removed) and fsyncs it BEFORE
    deleting; ``--execute`` without an export dir is refused. ``delete-tenant`` exports only if ``--export-dir`` is given
    (erasure requests may forbid keeping a copy).
  * each deleted job leaves a hash-chained, HMAC-signed TOMBSTONE (counts, digest over the deleted row hashes, bundle checksum,
    retained artifacts); a tenant deletion also writes a certificate re-checked against the live DB (0 rows left).
Connector DBs: ``mail`` rows are matched through the harness ledger keys (outbound by ``idempotency_key``, plus inbound rows on
the same threads). Connector DBs without a purge hook are reported ``unsupported`` and left untouched.
"""
# lint: allow-print
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import _common as C  # noqa: E402

TERMINAL = ("SUCCEEDED", "FAILED", "CANCELLED", "BUDGET_EXCEEDED")
JOB_TABLES = ["event_log", "dag_nodes", "dag_edges", "node_reads", "waits", "checkpoints", "idempotency_ledger",
              "hitl_requests", "dispatch_receipts"]
DELETE_ORDER = ["dispatch_receipts", "idempotency_ledger", "waits", "hitl_requests", "node_reads", "dag_edges", "dag_nodes",
                "checkpoints", "event_log"]


def _q(n: int) -> str:
    return ",".join("?" * n)


# ------------------------------------------------------------------ tombstones (hash chain)
class TombstoneLog:
    def __init__(self, path: str | Path, key: bytes) -> None:
        self.path, self.key = Path(path), key

    def _records(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def append(self, rec: dict) -> dict:
        prev = self._records()
        rec = {**rec, "seq": len(prev) + 1, "ts": C.utc_now_iso(), "prev_hash": prev[-1]["hash"] if prev else "0" * 64}
        rec["hash"] = C.sha256_obj(rec)
        rec["sig"] = C.sign(rec["hash"], self.key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec

    def verify(self) -> dict:
        prev = "0" * 64
        recs = self._records()
        for i, r in enumerate(recs, 1):
            body = {k: v for k, v in r.items() if k not in ("hash", "sig")}
            if r["seq"] != i or r["prev_hash"] != prev or C.sha256_obj(body) != r["hash"] or not C.check_signature(r["hash"], r["sig"], self.key):
                return {"ok": False, "broken_at": i, "records": len(recs)}
            prev = r["hash"]
        return {"ok": True, "records": len(recs), "head": prev}


# ------------------------------------------------------------------ connector purge hooks
def mail_rows_for(conn: sqlite3.Connection, idem_keys: list[str]) -> list[sqlite3.Row]:
    if not idem_keys or not C.has_table(conn, "mail_messages"):
        return []
    out = conn.execute(f"SELECT * FROM mail_messages WHERE idempotency_key IN ({_q(len(idem_keys))})", idem_keys).fetchall()
    threads = sorted({r["thread_id"] for r in out})
    if threads:
        seen = {r["message_id"] for r in out}
        out += [r for r in conn.execute(f"SELECT * FROM mail_messages WHERE thread_id IN ({_q(len(threads))})", threads)
                if r["message_id"] not in seen]
    return out


CONNECTOR_HOOKS = {"mail": mail_rows_for}


# ------------------------------------------------------------------ planning
def _rows(conn: sqlite3.Connection, table: str, col: str, ids: list[str]) -> list[sqlite3.Row]:
    return conn.execute(f'SELECT * FROM "{table}" WHERE {col} IN ({_q(len(ids))})', ids).fetchall()


def _scalar(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> int:
    return conn.execute(sql, args).fetchone()[0]


def plan_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    job = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if job is None:
        return {"job_id": job_id, "blocked": ["no_such_job"]}
    blocked: list[str] = []
    if job["status"] not in TERMINAL:
        blocked.append(f"not_terminal:{job['status']}")
    marks = _q(len(C.RESOLVED_LEDGER))
    n = _scalar(conn, f"SELECT COUNT(*) FROM idempotency_ledger WHERE job_id=? AND status NOT IN ({marks})", (job_id, *C.RESOLVED_LEDGER))
    if n:
        blocked.append(f"unresolved_effects:{n}")
    n = _scalar(conn, "SELECT COUNT(*) FROM waits WHERE job_id=? AND status='OPEN'", (job_id,))
    if n:
        blocked.append(f"open_waits:{n}")
    n = _scalar(conn, "SELECT COUNT(*) FROM hitl_requests WHERE job_id=? AND status='OPEN'", (job_id,))
    if n:
        blocked.append(f"pending_approvals:{n}")
    n = _scalar(conn, "SELECT COUNT(*) FROM dispatch_receipts WHERE job_id=? AND status='ACTIVE'", (job_id,))
    if n:
        blocked.append(f"active_receipts:{n}")

    arts = [r["artifact_id"] for r in conn.execute("SELECT artifact_id FROM artifacts WHERE job_id=?", (job_id,))]
    retained = _retained_artifacts(conn, job_id, arts)
    deleted_arts = [a for a in arts if a not in retained]
    counts = {t: _scalar(conn, f'SELECT COUNT(*) FROM "{t}" WHERE job_id=?', (job_id,)) for t in JOB_TABLES}
    counts["telemetry_spans"] = _scalar(conn, "SELECT COUNT(*) FROM telemetry_spans WHERE trace_id=?", (job_id,))
    counts["artifacts"] = len(deleted_arts)
    counts["citations"] = _scalar(conn, f"SELECT COUNT(*) FROM citations WHERE artifact_id IN ({_q(len(deleted_arts))})", tuple(deleted_arts)) if deleted_arts else 0
    counts["jobs"] = 1
    return {"job_id": job_id, "tenant_id": job["tenant_id"], "status": job["status"], "updated_at": job["updated_at"],
            "blocked": blocked, "counts": counts, "deleted_artifacts": deleted_arts, "retained_artifacts": sorted(retained)}


def _retained_artifacts(conn: sqlite3.Connection, job_id: str, arts: list[str]) -> set[str]:
    """Artifacts of this job still referenced by rows that will remain (fixpoint over supersedes chains)."""
    retained: set[str] = set()
    for a in arts:
        if (_scalar(conn, "SELECT COUNT(*) FROM hitl_requests WHERE context_ref=? AND job_id<>?", (a, job_id))
                or _scalar(conn, "SELECT COUNT(*) FROM dag_nodes WHERE output_ref=? AND job_id<>?", (a, job_id))
                or _scalar(conn, "SELECT COUNT(*) FROM node_reads WHERE version_ref=? AND job_id<>?", (a, job_id))
                or _scalar(conn, "SELECT COUNT(*) FROM artifacts WHERE supersedes=? AND COALESCE(job_id,'')<>?", (a, job_id))):
            retained.add(a)
    changed = True
    while changed:
        changed = False
        for a in arts:
            if a in retained:
                continue
            if any(conn.execute("SELECT 1 FROM artifacts WHERE artifact_id=? AND supersedes=?", (r, a)).fetchone() for r in retained):
                retained.add(a)
                changed = True
    return retained


def candidates(conn: sqlite3.Connection, policy: dict, now: datetime) -> list[str]:
    default_days = policy.get("terminal_job_retention_days")
    per = policy.get("tenants", {})
    out: list[str] = []
    marks = _q(len(TERMINAL))
    for j in conn.execute(f"SELECT job_id, tenant_id, updated_at FROM jobs WHERE status IN ({marks}) ORDER BY job_id", TERMINAL):
        days = per.get(j["tenant_id"], {}).get("terminal_job_retention_days", default_days)
        if days is None:
            continue
        cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if j["updated_at"] < cutoff:
            out.append(j["job_id"])
    return out


# ------------------------------------------------------------------ export bundle
def _dump_row(r: sqlite3.Row) -> dict:
    return {k: (v.hex() if isinstance(v, (bytes, bytearray)) else v) for k, v in dict(r).items()}


def write_export_bundle(conn: sqlite3.Connection, jobs: list[dict], connector_rows: dict[str, list[sqlite3.Row]], export_dir: Path,
                        blob_root: Path, key: bytes, kind: str) -> dict:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{time.monotonic_ns() % 10**6:06d}"
    d = export_dir / f"{kind}-{stamp}"
    d.mkdir(parents=True, exist_ok=False)
    ids = [j["job_id"] for j in jobs]
    files: list[dict] = []

    def put(rel: str, rows: list[dict]) -> None:
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        files.append({"rel": rel, "rows": len(rows), "sha256": C.sha256_file(p)})

    put("jobs.jsonl", [_dump_row(r) for r in _rows(conn, "jobs", "job_id", ids)])
    for t in JOB_TABLES:
        put(f"{t}.jsonl", [_dump_row(r) for r in _rows(conn, t, "job_id", ids)])
    put("telemetry_spans.jsonl", [_dump_row(r) for r in _rows(conn, "telemetry_spans", "trace_id", ids)])
    all_del = sorted({a for j in jobs for a in j["deleted_artifacts"]})
    put("artifacts.jsonl", [_dump_row(r) for r in _rows(conn, "artifacts", "artifact_id", all_del)] if all_del else [])
    put("citations.jsonl", [_dump_row(r) for r in _rows(conn, "citations", "artifact_id", all_del)] if all_del else [])
    for name, rows in connector_rows.items():
        put(f"connector_{name}.jsonl", [_dump_row(r) for r in rows])
    for a in all_del:
        hx = a.removeprefix("sha256:")
        src = blob_root / hx[:2] / hx
        if src.is_file():
            dst = d / "blobs" / hx[:2] / hx
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            files.append({"rel": f"blobs/{hx[:2]}/{hx}", "rows": 0, "sha256": C.sha256_file(dst)})
    body = {"format": "amber-ops-audit-export/1", "kind": kind, "created_at": C.utc_now_iso(), "job_ids": ids, "files": files}
    manifest = {"body": body, "signature": C.sign(body, key)}
    C.write_json(d / "manifest.json", manifest)
    return {"dir": str(d), "manifest_sha256": C.sha256_file(d / "manifest.json"), "files": len(files)}


def verify_export_bundle(bundle_dir: str | Path, key: bytes) -> dict:
    d = Path(bundle_dir)
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    if not C.check_signature(m["body"], m["signature"], key):
        raise C.OpsError("export manifest signature invalid")
    for f in m["body"]["files"]:
        if C.sha256_file(d / f["rel"]) != f["sha256"]:
            raise C.OpsError(f"export file altered: {f['rel']}")
    return m["body"]


# ------------------------------------------------------------------ execution
def _delete_job(conn: sqlite3.Connection, plan: dict) -> dict[str, Any]:
    """Delete one planned job inside the CALLER's open transaction. Returns row digest + counts."""
    jid = plan["job_id"]
    dele = plan["deleted_artifacts"]
    hashes: list[str] = []

    def take(table: str, rows: list[sqlite3.Row]) -> None:
        hashes.extend(C._row_hash(table, r) for r in rows)

    take("jobs", conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchall())
    for t in DELETE_ORDER:
        take(t, conn.execute(f'SELECT * FROM "{t}" WHERE job_id=?', (jid,)).fetchall())
    take("telemetry_spans", conn.execute("SELECT * FROM telemetry_spans WHERE trace_id=?", (jid,)).fetchall())
    if dele:
        take("citations", _rows(conn, "citations", "artifact_id", dele))
        take("artifacts", _rows(conn, "artifacts", "artifact_id", dele))
    conn.execute("PRAGMA defer_foreign_keys=ON")
    for t in DELETE_ORDER:
        conn.execute(f'DELETE FROM "{t}" WHERE job_id=?', (jid,))
    conn.execute("DELETE FROM telemetry_spans WHERE trace_id=?", (jid,))
    if dele:
        conn.execute(f"UPDATE entity_aliases SET citation_id=NULL WHERE citation_id IN"
                     f" (SELECT citation_id FROM citations WHERE artifact_id IN ({_q(len(dele))}))", dele)
        conn.execute(f"DELETE FROM citations WHERE artifact_id IN ({_q(len(dele))})", dele)
        conn.execute(f"DELETE FROM artifacts WHERE artifact_id IN ({_q(len(dele))})", dele)
    if plan["retained_artifacts"]:
        conn.execute(f"UPDATE artifacts SET job_id=NULL WHERE artifact_id IN ({_q(len(plan['retained_artifacts']))})", plan["retained_artifacts"])
    conn.execute("DELETE FROM jobs WHERE job_id=?", (jid,))
    viol = conn.execute("PRAGMA foreign_key_check").fetchall()
    if viol:
        raise C.OpsError(f"fk_referenced:{sorted({v[2] for v in viol})}")
    return {"rows_digest": hashlib.sha256("".join(sorted(hashes)).encode()).hexdigest(), "rows": len(hashes)}


def purge_jobs(data_dir: str | Path, job_ids: list[str], *, key: bytes, kind: str, execute: bool = False,
               harness_rel: str = "harness.db", connectors: list[C.DbSpec] | None = None, blob_rel: str = "blobs",
               export_dir: str | Path | None = None, require_export: bool = False,
               tombstone_rel: str = "ops/tombstones.jsonl", tenant_id: str | None = None) -> dict[str, Any]:
    data = Path(data_dir)
    hdb = data / harness_rel
    connectors = connectors or []
    report: dict[str, Any] = {"kind": kind, "dry_run": not execute, "eligible": [], "blocked": [], "deleted": [],
                              "connectors": {}, "blobs_deleted": [], "blobs_retained": []}
    if execute and require_export and export_dir is None:
        raise C.OpsError("--execute needs --export-dir: retention exports an audit bundle before purging")
    ro = C.connect(hdb, ro=True, fk=False)
    try:
        plans = [plan_job(ro, j) for j in job_ids]
    finally:
        ro.close()
    for p in plans:
        (report["blocked"] if p["blocked"] else report["eligible"]).append(
            {k: p[k] for k in p if k in ("job_id", "tenant_id", "status", "blocked", "counts", "retained_artifacts")})
    ok = [p for p in plans if not p["blocked"]]
    for spec in connectors:
        if spec.name not in CONNECTOR_HOOKS:
            report["connectors"][spec.name] = {"unsupported": "no purge hook; left untouched"}
    if not execute or not ok:
        report["blobs_would_delete"] = sorted({a for p in ok for a in p["deleted_artifacts"]})
        return report

    def conn_rows(ro_h: sqlite3.Connection, plan: dict) -> dict[str, list[sqlite3.Row]]:
        keys = [r[0] for r in ro_h.execute("SELECT idem_key FROM idempotency_ledger WHERE job_id=?", (plan["job_id"],))]
        out: dict[str, list[sqlite3.Row]] = {}
        for spec in connectors:
            hook = CONNECTOR_HOOKS.get(spec.name)
            if hook and spec.path(data).exists():
                cc = C.connect(spec.path(data), ro=True, fk=False)
                try:
                    out[spec.name] = hook(cc, keys)
                finally:
                    cc.close()
        return out

    log = TombstoneLog(data / tombstone_rel, key)
    bundle = None
    with C.exclusive_owner(hdb):
        ro = C.connect(hdb, ro=True, fk=False)
        try:
            per_job_conn = {p["job_id"]: conn_rows(ro, p) for p in ok}
            if export_dir is not None:
                merged: dict[str, list[sqlite3.Row]] = {}
                for rows in per_job_conn.values():
                    for n, rs in rows.items():
                        merged.setdefault(n, []).extend(rs)
                bundle = write_export_bundle(ro, ok, merged, Path(export_dir), data / blob_rel, key, kind)
                report["export"] = bundle
        finally:
            ro.close()
        conn = C.connect(hdb, fk=True)
        try:
            for p in ok:
                jid = p["job_id"]
                conn.execute("BEGIN IMMEDIATE")
                try:
                    res = _delete_job(conn, p)
                    cstats: dict[str, int] = {}
                    for spec in connectors:
                        rows = per_job_conn[jid].get(spec.name)
                        if rows:
                            cc = C.connect(spec.path(data), fk=False)
                            try:
                                cc.execute("BEGIN IMMEDIATE")
                                ids = [r["message_id"] for r in rows]
                                cc.execute(f"DELETE FROM mail_messages WHERE message_id IN ({_q(len(ids))})", ids)
                                cc.execute("COMMIT")
                                cstats[spec.name] = len(ids)
                            finally:
                                cc.close()
                    conn.execute("COMMIT")
                except BaseException as e:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    if isinstance(e, C.OpsError):
                        report["blocked"].append({"job_id": jid, "blocked": [str(e)]})
                        continue
                    raise
                still_ref = _blobs_still_referenced(conn, p["deleted_artifacts"])
                for a in p["deleted_artifacts"]:
                    if a in still_ref:
                        report["blobs_retained"].append(a)
                        continue
                    hx = a.removeprefix("sha256:")
                    f = data / blob_rel / hx[:2] / hx
                    if f.is_file():
                        f.unlink()
                        report["blobs_deleted"].append(a)
                tomb = log.append({"kind": kind, "tenant_id": p["tenant_id"], "job_id": jid, "status_at_delete": p["status"],
                                   "counts": p["counts"], "rows": res["rows"], "rows_digest": res["rows_digest"],
                                   "connector_rows_deleted": cstats, "retained_artifacts": p["retained_artifacts"],
                                   "export_manifest_sha256": bundle["manifest_sha256"] if bundle else None})
                report["deleted"].append({"job_id": jid, "tombstone_seq": tomb["seq"], "rows_digest": res["rows_digest"]})
        finally:
            conn.close()
    return report


def _blobs_still_referenced(conn: sqlite3.Connection, arts: list[str]) -> set[str]:
    return {a for a in arts if conn.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (a,)).fetchone()}


def prune(data_dir: str | Path, policy: dict, key: bytes, *, execute: bool = False, now: datetime | None = None, **kw: Any) -> dict:
    now = now or datetime.now(timezone.utc)
    hdb = Path(data_dir) / kw.get("harness_rel", "harness.db")
    ro = C.connect(hdb, ro=True, fk=False)
    try:
        ids = candidates(ro, policy, now)
    finally:
        ro.close()
    return purge_jobs(data_dir, ids, key=key, kind="retention_purge", execute=execute, require_export=True, **kw)


def delete_tenant(data_dir: str | Path, tenant_id: str, key: bytes, *, execute: bool = False, job_ids: list[str] | None = None,
                  **kw: Any) -> dict:
    hdb = Path(data_dir) / kw.get("harness_rel", "harness.db")
    ro = C.connect(hdb, ro=True, fk=False)
    try:
        ids = [r[0] for r in ro.execute("SELECT job_id FROM jobs WHERE tenant_id=? ORDER BY job_id", (tenant_id,))]
    finally:
        ro.close()
    if job_ids:
        unknown = set(job_ids) - set(ids)
        if unknown:
            raise C.OpsError(f"jobs not in tenant {tenant_id!r}: {sorted(unknown)}")
        ids = [j for j in ids if j in set(job_ids)]
    rep = purge_jobs(data_dir, ids, key=key, kind="tenant_delete", execute=execute, tenant_id=tenant_id, **kw)
    if execute:
        ro = C.connect(hdb, ro=True, fk=False)
        try:
            left = [r[0] for r in ro.execute("SELECT job_id FROM jobs WHERE tenant_id=?", (tenant_id,))]
        finally:
            ro.close()
        scope_left = [j for j in left if j in set(ids)]
        digests = sorted(d["rows_digest"] for d in rep["deleted"])
        cert = TombstoneLog(Path(data_dir) / kw.get("tombstone_rel", "ops/tombstones.jsonl"), key).append(
            {"kind": "tenant_delete_certificate", "tenant_id": tenant_id, "scope_job_ids": ids,
             "deleted_job_ids": [d["job_id"] for d in rep["deleted"]], "blocked_job_ids": [b["job_id"] for b in rep["blocked"]],
             "aggregate_rows_digest": hashlib.sha256("".join(digests).encode()).hexdigest(),
             "remaining_scope_jobs_in_db": len(scope_left), "complete": not scope_left and not rep["blocked"]})
        rep["certificate"] = {"seq": cert["seq"], "complete": cert["complete"], "remaining_scope_jobs": len(scope_left),
                              "aggregate_rows_digest": cert["aggregate_rows_digest"]}
    return rep


# ------------------------------------------------------------------ CLI
def _common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data-dir", required=True)
    p.add_argument("--harness-db", default="harness.db", help="relative to --data-dir")
    p.add_argument("--connector", action="append", default=[], help="name=relpath (e.g. mail=mail.db); repeatable")
    p.add_argument("--blob-dir", default="blobs")
    p.add_argument("--tombstone-log", default="ops/tombstones.jsonl", help="relative to --data-dir")
    p.add_argument("--export-dir")
    p.add_argument("--key-file")
    p.add_argument("--execute", action="store_true", help="really delete (default: dry run)")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prune")
    _common_args(pr)
    pr.add_argument("--policy", required=True, help='JSON: {"terminal_job_retention_days": 90, "tenants": {"acme": {...}}}')
    pr.add_argument("--now", help="ISO time override (tests/audits)")
    dt = sub.add_parser("delete-tenant")
    _common_args(dt)
    dt.add_argument("--tenant", required=True)
    dt.add_argument("--job-id", action="append", default=[], help="limit to these jobs (project-level deletion)")
    vt = sub.add_parser("verify-tombstones")
    vt.add_argument("--log", required=True)
    vt.add_argument("--key-file")
    a = p.parse_args(argv)
    try:
        key = C.load_key(a.key_file)
        if a.cmd == "verify-tombstones":
            res = TombstoneLog(a.log, key).verify()
            print(json.dumps(res))
            return 0 if res["ok"] else 3
        specs = [C.parse_db_spec(s if "=" in s else f"{s}={s}") for s in a.connector]
        kw = dict(harness_rel=a.harness_db, connectors=specs, blob_rel=a.blob_dir, export_dir=a.export_dir,
                  tombstone_rel=a.tombstone_log)
        if a.cmd == "prune":
            now = datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else None
            rep = prune(a.data_dir, json.loads(Path(a.policy).read_text(encoding="utf-8")), key, execute=a.execute, now=now, **kw)
        else:
            rep = delete_tenant(a.data_dir, a.tenant, key, execute=a.execute, job_ids=a.job_id or None, **kw)
    except C.OpsError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps({"ok": True, **rep}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
