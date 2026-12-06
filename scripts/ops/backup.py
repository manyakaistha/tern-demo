"""Online backup of a data directory: harness DB, connector DBs, identity DB (pluggable list), blob store, sidecars.

    python scripts/ops/backup.py --data-dir var --out backups/2026-01-01 --key-file ops.key \
        [--db harness=harness.db:harness --db mail=mail.db --db identity=identity.db:identity?] [--sidecar ops/tombstones.jsonl]

The engine may keep running: every DB is copied with ``sqlite3.Connection.backup`` (one consistent read snapshot each).
Cross-DB order is deliberate (exactly-once): the harness DB is copied FIRST, connector DBs after it, blobs last.
  * a ledger row COMMITTED in the harness copy was committed before the connector copy started, so the connector copy has it;
  * a PREPARED row may or may not have its external effect in the connector copy: restart reconciles by idempotency key;
  * a connector row with no harness ledger row is harmless: the provider dedupes on UNIQUE(idempotency_key).
The manifest is HMAC-SHA256 signed and lists SHA-256, size, schema version and logical digest of every file, plus a
snapshot of the pending effects (unresolved ledger rows, open waits, pending approvals, receipts) that restore re-proves.
"""
# lint: allow-print
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import _common as C  # noqa: E402

FORMAT = "amber-ops-backup/1"
ORDER = {"harness": 0, "connector": 1, "identity": 2}


def _is_blob_name(name: str) -> bool:
    return len(name) == 64 and all(ch in "0123456789abcdef" for ch in name)


def create_backup(data_dir: str | Path, out_dir: str | Path, dbs: list[C.DbSpec], key: bytes, *,
                  blob_rel: str = "blobs", sidecars: list[str] | None = None) -> dict:
    data = Path(data_dir)
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise C.OpsError(f"backup target {out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    manifest_dbs: list[dict] = []
    skipped: list[dict] = []
    warnings: list[str] = []
    try:
        for spec in sorted(dbs, key=lambda s: (ORDER.get(s.role, 9), s.name)):
            src = spec.path(data)
            if not src.exists():
                if spec.optional:
                    skipped.append({"name": spec.name, "rel": spec.rel, "reason": "absent (optional)"})
                    continue
                raise C.OpsError(f"required database missing: {spec.name} ({src})")
            dst = out / "dbs" / f"{spec.name}.db"
            C.online_backup(src, dst)
            conn = C.connect(dst, ro=True, fk=False)
            try:
                entry = {"name": spec.name, "role": spec.role, "rel": spec.rel, "file": f"dbs/{spec.name}.db",
                         "sha256": C.sha256_file(dst), "bytes": dst.stat().st_size,
                         "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
                         "logical_digest": C.logical_digest(conn)}
                if spec.role == "harness":
                    entry["pending_effects"] = C.pending_effects(conn)
                    blob_ids = [r[0] for r in conn.execute("SELECT artifact_id FROM artifacts")] if C.has_table(conn, "artifacts") else []
                else:
                    blob_ids = []
            finally:
                conn.close()
            manifest_dbs.append(entry)
            entry["_blob_ids"] = blob_ids

        blobs: list[dict] = []
        broot = data / blob_rel
        if broot.is_dir():
            for p in sorted(x for x in broot.rglob("*") if x.is_file()):
                if ".tmp" in p.name:
                    continue  # half-written atomic-put temp; never a committed blob
                digest = C.sha256_file(p)
                if _is_blob_name(p.name) and digest != p.name:
                    raise C.OpsError(f"blob {p} is corrupted (content hash != name); refusing to back it up")
                rel = p.relative_to(broot).as_posix()
                dst = out / "blobs" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dst)
                blobs.append({"rel": rel, "sha256": digest, "bytes": p.stat().st_size})
        have = {b["sha256"] for b in blobs}
        for e in manifest_dbs:
            for aid in e.pop("_blob_ids", []):
                if aid.removeprefix("sha256:") not in have:
                    warnings.append(f"{e['name']}: artifact {aid} has no blob in the store")

        side: list[dict] = []
        for rel in sidecars or []:
            p = data / rel
            if not p.is_file():
                warnings.append(f"sidecar {rel} absent")
                continue
            dst = out / "sidecars" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dst)
            side.append({"rel": rel, "file": f"sidecars/{rel}", "sha256": C.sha256_file(dst), "bytes": dst.stat().st_size})

        body = {"format": FORMAT, "created_at": C.utc_now_iso(), "blob_rel": blob_rel, "databases": manifest_dbs,
                "skipped": skipped, "blobs": blobs, "sidecars": side, "warnings": warnings}
        manifest = {"body": body, "signature": C.sign(body, key)}
        C.write_json(out / "manifest.json", manifest)
        return manifest
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data-dir", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--key-file")
    p.add_argument("--db", action="append", help="name=relpath[:role][?] (repeatable; default harness/mail/identity?)")
    p.add_argument("--blob-dir", default="blobs", help="blob store, relative to the data dir")
    p.add_argument("--sidecar", action="append", default=[], help="extra data-dir-relative file to include")
    a = p.parse_args(argv)
    try:
        specs = [C.parse_db_spec(s) for s in (a.db or C.DEFAULT_DBS)]
        m = create_backup(a.data_dir, a.out, specs, C.load_key(a.key_file), blob_rel=a.blob_dir, sidecars=a.sidecar)
    except C.OpsError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    b = m["body"]
    print(json.dumps({"ok": True, "out": a.out, "databases": [d["name"] for d in b["databases"]], "blobs": len(b["blobs"]),
                      "skipped": b["skipped"], "warnings": b["warnings"], "signature_key_id": m["signature"]["key_id"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
