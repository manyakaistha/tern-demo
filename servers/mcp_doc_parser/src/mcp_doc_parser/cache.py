"""Parse cache keyed by ``(sha256, parser_version[, ocr hint])``.

The parsed record is stored as a content-addressed blob in the shared BlobStore; the pointer from the cache key to
that blob lives OUTSIDE the frozen blob layout, under ``<root>/_idx/doc_parser/``. Degraded results (no tesseract)
are never cached, so installing tesseract later is picked up without a flush.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobIntegrityError, BlobStore


class ParseCache:
    def __init__(self, blobs: BlobStore) -> None:
        self.blobs = blobs
        self.dir = blobs.root / "_idx" / "doc_parser"

    def _ptr(self, artifact_id: str, version: str) -> Path:
        v = hashlib.sha256(version.encode()).hexdigest()[:16]
        return self.dir / v / artifact_id.removeprefix("sha256:")

    def get(self, artifact_id: str, version: str) -> dict[str, Any] | None:
        p = self._ptr(artifact_id, version)
        try:
            rid = p.read_text().strip()
            return json.loads(self.blobs.get(rid))
        except (FileNotFoundError, BlobIntegrityError, ValueError):
            return None

    def put(self, artifact_id: str, version: str, record: dict[str, Any]) -> str:
        data = json.dumps(record, separators=(",", ":")).encode()
        rid, _ = self.blobs.put_bytes(data)
        p = self._ptr(artifact_id, version)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(rid)
        os.replace(tmp, p)
        return rid

    # --- "latest variant" pointer: get_block carries no hints, so it resolves ids against the parse most recently
    #     RETURNED for this artifact (block numbering differs between hint variants).
    def _latest(self, artifact_id: str) -> Path:
        return self.dir / "latest" / artifact_id.removeprefix("sha256:")

    def set_latest(self, artifact_id: str, version: str | None) -> None:
        p = self._latest(artifact_id)
        if version is None:
            p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(version)
        os.replace(tmp, p)

    def latest_version(self, artifact_id: str) -> str | None:
        try:
            return self._latest(artifact_id).read_text()
        except FileNotFoundError:
            return None
