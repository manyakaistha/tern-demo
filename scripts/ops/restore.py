"""Verified restore of an ``ops/backup.py`` backup into a FRESH data directory.

    python scripts/ops/restore.py --backup backups/2026-01-01 --target var-restored --key-file ops.key [--verify-only]

Refuses (and creates nothing) when: the manifest signature is wrong, any file is missing/extra/altered (SHA-256, size),
a restored DB fails ``integrity_check`` or its logical digest differs from the manifest, or the pending-effects digest
(PREPARED/unresolved ledger rows, open waits, pending approvals, receipts) differs from what the backup recorded.
The target must not exist or be empty (a restore never overwrites a live data dir). It is staged next to the target and
renamed into place only after every check passes. Restore never edits rows: nothing is re-queued or re-dispatched; on
restart the engine's own reclaim/reconcile path resolves PREPARED rows against the provider by idempotency key.
"""
# lint: allow-print
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import _common as C  # noqa: E402
from ops.backup import FORMAT  # noqa: E402


def load_manifest(backup_dir: str | Path, key: bytes) -> dict:
    mp = Path(backup_dir) / "manifest.json"
    if not mp.is_file():
        raise C.OpsError(f"no manifest.json in {backup_dir}")
    m = json.loads(mp.read_text(encoding="utf-8"))
    body, sig = m.get("body"), m.get("signature")
    if not isinstance(body, dict) or not isinstance(sig, dict) or not C.check_signature(body, sig, key):
        raise C.OpsError("manifest signature invalid (wrong key or tampered manifest)")
    if body.get("format") != FORMAT:
        raise C.OpsError(f"unsupported backup format {body.get('format')!r}")
    return body


def verify_backup(backup_dir: str | Path, key: bytes) -> dict:
    """Signature + per-file SHA-256/size + no unlisted files. Returns the manifest body."""
    root = Path(backup_dir)
    body = load_manifest(root, key)
    listed: dict[str, dict] = {}
    for d in body["databases"]:
        listed[d["file"]] = d
    for b in body["blobs"]:
        listed[f"blobs/{b['rel']}"] = b
    for s in body["sidecars"]:
        listed[s["file"]] = s
    for rel, meta in listed.items():
        p = root / rel
        if not p.is_file():
            raise C.OpsError(f"backup file missing: {rel}")
        if p.stat().st_size != meta["bytes"] or C.sha256_file(p) != meta["sha256"]:
            raise C.OpsError(f"checksum mismatch: {rel}")
    present = {f.relative_to(root).as_posix() for f in root.rglob("*") if f.is_file()} - {"manifest.json"}
    extra = present - set(listed)
    if extra:
        raise C.OpsError(f"unlisted files in backup: {sorted(extra)}")
    return body


def restore_backup(backup_dir: str | Path, target_dir: str | Path, key: bytes) -> dict:
    root = Path(backup_dir)
    target = Path(target_dir)
    body = verify_backup(root, key)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise C.OpsError(f"restore target {target} exists and is not empty; restore only into a fresh directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = target.parent / f".{target.name}.restore-{os.getpid()}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    try:
        report: dict = {"databases": {}, "blobs": len(body["blobs"]), "sidecars": [s["rel"] for s in body["sidecars"]]}
        for d in body["databases"]:
            dst = stage / d["rel"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / d["file"], dst)
            conn = C.connect(dst, ro=True, fk=False)
            try:
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise C.OpsError(f"{d['name']}: integrity_check failed after restore")
                if C.logical_digest(conn) != d["logical_digest"]:
                    raise C.OpsError(f"{d['name']}: logical digest differs from manifest")
                info = {"user_version": conn.execute("PRAGMA user_version").fetchone()[0], "logical_digest": d["logical_digest"]}
                if d["role"] == "harness":
                    pe = C.pending_effects(conn)
                    if pe["digest"] != d["pending_effects"]["digest"]:
                        raise C.OpsError(f"{d['name']}: pending-effects state differs from backup")
                    info["pending_effects"] = {
                        "ledger_by_status": pe["ledger_by_status"], "unresolved_effects": len(pe["unresolved_effects"]),
                        "open_waits": len(pe["open_waits"]), "pending_approvals": len(pe["pending_approvals"]),
                        "receipts": len(pe["receipts"]), "digest": pe["digest"]}
                report["databases"][d["name"]] = info
            finally:
                conn.close()
        for b in body["blobs"]:
            dst = stage / body["blob_rel"] / b["rel"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / "blobs" / b["rel"], dst)
        for s in body["sidecars"]:
            dst = stage / s["rel"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / s["file"], dst)
        # no .owner.lock / -wal / -shm are ever copied: the engine takes a fresh lock on first start
        if target.exists():
            target.rmdir()
        os.replace(stage, target)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    report["target"] = str(target)
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--backup", required=True)
    p.add_argument("--target")
    p.add_argument("--key-file")
    p.add_argument("--verify-only", action="store_true", help="check signature + checksums, restore nothing")
    a = p.parse_args(argv)
    try:
        key = C.load_key(a.key_file)
        if a.verify_only:
            body = verify_backup(a.backup, key)
            print(json.dumps({"ok": True, "verified": True, "files": len(body["databases"]) + len(body["blobs"]) + len(body["sidecars"])}))
            return 0
        if not a.target:
            p.error("--target is required unless --verify-only")
        rep = restore_backup(a.backup, a.target, key)
    except C.OpsError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps({"ok": True, **rep}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
