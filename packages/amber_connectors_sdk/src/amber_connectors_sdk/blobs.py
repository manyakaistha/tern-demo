"""Content-addressed blob layout shared by EVERY process (FROZEN surface for Wave 2).

``artifact_id = "sha256:<hex>"`` lives at ``<root>/<hex[:2]>/<hex>``. amberd's harness store, mcp-vault
(writer) and the specialists (readers of ``*_ref`` / ``artifact_id`` inputs) all use this class, with
``root`` from ``AMBER_BLOB_DIR`` (default ``var/blobs``). Writes are atomic (tmp + fsync + rename) and
idempotent; a reader re-hashes the bytes, so a corrupted or mislabelled blob is never returned.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


class BlobIntegrityError(RuntimeError):
    pass


def artifact_id_for(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class BlobStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or os.environ.get("AMBER_BLOB_DIR", "var/blobs"))
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, artifact_id: str) -> Path:
        hx = artifact_id.removeprefix("sha256:")
        if len(hx) != 64 or any(ch not in "0123456789abcdef" for ch in hx):
            raise ValueError(f"not a sha256 artifact id: {artifact_id!r}")
        return self.root / hx[:2] / hx

    def put(self, artifact_id: str, data: bytes) -> Path:
        if artifact_id_for(data) != artifact_id:
            raise BlobIntegrityError(f"bytes do not hash to {artifact_id}")
        p = self.path_for(artifact_id)
        if p.exists():
            return p
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp{os.getpid()}")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return p

    def put_bytes(self, data: bytes) -> tuple[str, Path]:
        aid = artifact_id_for(data)
        return aid, self.put(aid, data)

    def get(self, artifact_id: str) -> bytes:
        data = self.path_for(artifact_id).read_bytes()
        if artifact_id_for(data) != artifact_id:
            raise BlobIntegrityError(f"blob {artifact_id} is corrupted")
        return data

    def exists(self, artifact_id: str) -> bool:
        return self.path_for(artifact_id).exists()
