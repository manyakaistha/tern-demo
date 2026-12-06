"""mcp-vault core: ``BlobStore`` bytes + the ``artifacts`` index with a ``supersedes`` chain."""
from __future__ import annotations

import base64
import binascii
import json
import sqlite3
import string
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobIntegrityError, BlobStore
from amber_connectors_sdk.sqlite_actor import SqliteActor
from amber_connectors_sdk.tools import ToolFailure

from mcp_vault.ddl import DDL


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_revision(n_existing: int) -> str:
    return string.ascii_uppercase[n_existing] if n_existing < 26 else f"R{n_existing + 1}"


class VaultStore:
    def __init__(self, db: str | Path, *, blob_dir: str | Path | None = None) -> None:
        self.db = SqliteActor(db, init_sql=DDL, name="vault")
        self.blobs = BlobStore(blob_dir)

    def close(self) -> None:
        self.db.close()

    async def put(self, a: dict[str, Any]) -> dict[str, Any]:
        if ("local_path" in a) == ("content_b64" in a):
            raise ToolFailure("INVALID_INPUT", "give exactly one of local_path or content_b64")
        if "local_path" in a:
            p = Path(a["local_path"]).expanduser()
            if not p.is_file():
                raise ToolFailure("NOT_FOUND", f"local_path {a['local_path']!r} is not a readable file")
            data = p.read_bytes()
        else:
            try:
                data = base64.b64decode(a["content_b64"], validate=True)
            except (binascii.Error, ValueError) as e:
                raise ToolFailure("INVALID_INPUT", f"content_b64 is not valid base64: {e}") from e
        aid, _ = self.blobs.put_bytes(data)  # atomic + idempotent; the hash IS the identity
        name = a["logical_name"]

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            if c.execute("SELECT 1 FROM artifacts WHERE logical_name=? AND artifact_id=?", (name, aid)).fetchone():
                return {"artifact_id": aid, "created": False, "byte_size": len(data)}
            n = c.execute("SELECT COUNT(*) FROM artifacts WHERE logical_name=?", (name,)).fetchone()[0]
            c.execute("INSERT INTO artifacts(artifact_id, logical_name, revision, mime_type, byte_size, source_ref, meta,"
                      " created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (aid, name, a.get("revision") or default_revision(n), a["mime_type"], len(data), a.get("source_ref"),
                       json.dumps(a.get("meta") or {}, sort_keys=True), _now()))
            return {"artifact_id": aid, "created": True, "byte_size": len(data)}
        return await self.db.tx(_tx)

    async def get(self, artifact_id: str) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> sqlite3.Row | None:
            return c.execute("SELECT * FROM artifacts WHERE artifact_id=? ORDER BY seq DESC LIMIT 1", (artifact_id,)).fetchone()
        row = await self.db.read(_r)
        if row is None:
            raise ToolFailure("NOT_FOUND", f"artifact {artifact_id} is not in the vault index")
        try:
            self.blobs.get(artifact_id)  # re-hashes: a missing or corrupted blob is never returned
        except FileNotFoundError as e:
            raise ToolFailure("NOT_FOUND", f"artifact {artifact_id} is indexed but its blob is missing") from e
        except BlobIntegrityError as e:
            raise ToolFailure("INTERNAL", str(e)) from e
        meta = json.loads(row["meta"])
        if row["source_ref"] and "source_ref" not in meta:
            meta["source_ref"] = row["source_ref"]
        return {"artifact_id": artifact_id, "uri": self.blobs.path_for(artifact_id).resolve().as_uri(),
                "mime_type": row["mime_type"], "byte_size": row["byte_size"], "logical_name": row["logical_name"],
                "revision": row["revision"], "meta": meta}

    async def versions(self, logical_name: str) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> list[sqlite3.Row]:
            return c.execute("SELECT * FROM artifacts WHERE logical_name=? ORDER BY seq", (logical_name,)).fetchall()
        rows = await self.db.read(_r)
        return {"logical_name": logical_name,
                "versions": [{"artifact_id": r["artifact_id"], "revision": r["revision"], "created_at": r["created_at"],
                              "supersedes": r["supersedes"]} for r in rows]}

    async def supersede(self, old: str, new: str, reason: str) -> dict[str, Any]:
        if old == new:
            raise ToolFailure("INVALID_INPUT", "old_artifact_id and new_artifact_id are the same artifact")

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            names = [r[0] for r in c.execute(
                "SELECT o.logical_name FROM artifacts o JOIN artifacts n ON n.logical_name=o.logical_name"
                " WHERE o.artifact_id=? AND n.artifact_id=? ORDER BY o.seq", (old, new))]
            if not names:
                missing = [x for x in (old, new) if not c.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (x,)).fetchone()]
                if missing:
                    raise ToolFailure("NOT_FOUND", f"not in the vault index: {missing}")
                raise ToolFailure("CONFLICT", "old and new artifacts are registered under different logical_names")
            name = names[0]
            o = c.execute("SELECT * FROM artifacts WHERE logical_name=? AND artifact_id=?", (name, old)).fetchone()
            n = c.execute("SELECT * FROM artifacts WHERE logical_name=? AND artifact_id=?", (name, new)).fetchone()
            if o["superseded_by"] == new and n["supersedes"] == old:
                return {"logical_name": name, "current_artifact_id": self._head(c, name, new)}
            if o["superseded_by"] not in (None, new):
                raise ToolFailure("CONFLICT", f"{old} is already superseded by {o['superseded_by']}")
            if n["supersedes"] not in (None, old):
                raise ToolFailure("CONFLICT", f"{new} already supersedes {n['supersedes']}")
            cur, seen = o["supersedes"], set()
            while cur is not None and cur not in seen:  # refuse a cycle: new must not be an ancestor of old
                if cur == new:
                    raise ToolFailure("CONFLICT", f"{new} is an ancestor of {old}; superseding would create a cycle")
                seen.add(cur)
                nxt = c.execute("SELECT supersedes FROM artifacts WHERE logical_name=? AND artifact_id=?", (name, cur)).fetchone()
                cur = nxt["supersedes"] if nxt else None
            c.execute("UPDATE artifacts SET superseded_by=?, supersede_reason=? WHERE logical_name=? AND artifact_id=?",
                      (new, reason, name, old))
            c.execute("UPDATE artifacts SET supersedes=? WHERE logical_name=? AND artifact_id=?", (old, name, new))
            return {"logical_name": name, "current_artifact_id": self._head(c, name, new)}
        return await self.db.tx(_tx)

    @staticmethod
    def _head(c: sqlite3.Connection, name: str, aid: str) -> str:
        seen = {aid}
        while True:
            r = c.execute("SELECT superseded_by FROM artifacts WHERE logical_name=? AND artifact_id=?", (name, aid)).fetchone()
            if r is None or r["superseded_by"] is None or r["superseded_by"] in seen:
                return aid
            aid = r["superseded_by"]
            seen.add(aid)
