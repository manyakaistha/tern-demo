"""mcp-vault on a REAL vault.db + blob dir: put/get/versions/supersede, integrity and the supersedes chain."""
from __future__ import annotations

import base64
import hashlib
import sqlite3
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

from mcp_vault.seed import seed_database
from mcp_vault.server import SERVER, build_server
from mcp_vault.store import VaultStore

pytestmark = pytest.mark.anyio


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def aid(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


async def call(c: Client, tool: str, args: dict, *, error: str | None = None) -> dict:
    r = await c.call_tool(tool, args)
    sc = r.structured_content
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error and r.is_error, sc
        return sc
    assert sc["status"] == "OK", sc
    return sc["result"]


@pytest.fixture
def vault(tmp_path: Path):
    db = tmp_path / "vault.db"
    seed_database(db)
    store = VaultStore(db, blob_dir=tmp_path / "blobs")
    yield store, db, tmp_path
    store.close()


def rows(db: Path, sql: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_seed_is_byte_identical(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    assert seed_database(a) and seed_database(b) and not seed_database(a)
    assert a.read_bytes() == b.read_bytes()


async def test_put_get_roundtrip_on_the_shared_blob_layout(vault):
    store, db, tmp = vault
    data = b"SYNTHETIC quote V-A rev A"
    f = tmp / "src.bin"
    f.write_bytes(data)
    async with Client(build_server(store)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(registry()[SERVER])
        one = await call(c, "vault_put", {"content_b64": b64(data), "mime_type": "application/pdf",
                                          "logical_name": "quote:V-A", "revision": "A", "meta": {"vendor_id": "V-A"}})
        assert one == {"artifact_id": aid(data), "created": True, "byte_size": len(data)}
        two = await call(c, "vault_put", {"local_path": str(f), "mime_type": "application/pdf", "logical_name": "quote:V-A"})
        assert two == {**one, "created": False}  # same bytes, same name: one index row
        assert rows(db, "SELECT COUNT(*) FROM artifacts") == [(1,)]
        # the shared layout: $AMBER_BLOB_DIR/<hex[:2]>/<hex>, readable by the frozen BlobStore
        hx = one["artifact_id"].removeprefix("sha256:")
        assert (tmp / "blobs" / hx[:2] / hx).read_bytes() == data
        assert BlobStore(tmp / "blobs").get(one["artifact_id"]) == data
        got = await call(c, "vault_get", {"artifact_id": one["artifact_id"]})
        assert got["logical_name"] == "quote:V-A" and got["revision"] == "A" and got["byte_size"] == len(data)
        assert got["mime_type"] == "application/pdf" and got["meta"] == {"vendor_id": "V-A"}
        assert got["uri"].startswith("file://") and got["uri"].endswith(hx)
        # same bytes under another logical name is a second registration of the same blob
        other = await call(c, "vault_put", {"content_b64": b64(data), "mime_type": "application/pdf", "logical_name": "copy:V-A",
                                            "source_ref": "email:<m1@x>"})
        assert other["created"] is True and rows(db, "SELECT COUNT(*) FROM artifacts") == [(2,)]
        assert (await call(c, "vault_get", {"artifact_id": one["artifact_id"]}))["meta"]["source_ref"] == "email:<m1@x>"


async def test_put_input_errors_and_missing_artifacts(vault):
    store, db, tmp = vault
    async with Client(build_server(store)) as c:
        base = {"mime_type": "text/plain", "logical_name": "x"}
        await call(c, "vault_put", base, error="INVALID_INPUT")  # neither source
        await call(c, "vault_put", {**base, "content_b64": b64(b"a"), "local_path": str(tmp / "nope")}, error="INVALID_INPUT")
        await call(c, "vault_put", {**base, "content_b64": "***not base64***"}, error="INVALID_INPUT")
        await call(c, "vault_put", {**base, "local_path": str(tmp / "nope")}, error="NOT_FOUND")
        await call(c, "vault_get", {"artifact_id": "sha256:" + "0" * 64}, error="NOT_FOUND")
        assert rows(db, "SELECT COUNT(*) FROM artifacts") == [(0,)]
        # a blob that was tampered with after indexing is never returned
        a = await call(c, "vault_put", {**base, "content_b64": b64(b"good bytes")})
        BlobStore(tmp / "blobs").path_for(a["artifact_id"]).write_bytes(b"tampered")
        await call(c, "vault_get", {"artifact_id": a["artifact_id"]}, error="INTERNAL")
        BlobStore(tmp / "blobs").path_for(a["artifact_id"]).unlink()
        await call(c, "vault_get", {"artifact_id": a["artifact_id"]}, error="NOT_FOUND")


async def test_versions_and_supersede_chain(vault):
    store, db, tmp = vault
    revs = [b"SYNTHETIC quote V-B rev A", b"SYNTHETIC quote V-B rev B", b"SYNTHETIC quote V-B rev C"]
    async with Client(build_server(store)) as c:
        ids = []
        for r in revs:
            ids.append((await call(c, "vault_put", {"content_b64": b64(r), "mime_type": "application/pdf",
                                                    "logical_name": "quote:V-B"}))["artifact_id"])
        v = await call(c, "vault_versions", {"logical_name": "quote:V-B"})
        assert [(x["artifact_id"], x["revision"], x["supersedes"]) for x in v["versions"]] == [
            (ids[0], "A", None), (ids[1], "B", None), (ids[2], "C", None)]  # default revisions, insertion order
        assert (await call(c, "vault_versions", {"logical_name": "nothing"})) == {"logical_name": "nothing", "versions": []}

        s1 = await call(c, "vault_supersede", {"old_artifact_id": ids[0], "new_artifact_id": ids[1], "reason": "Rev B"})
        assert s1 == {"logical_name": "quote:V-B", "current_artifact_id": ids[1]}
        assert await call(c, "vault_supersede", {"old_artifact_id": ids[0], "new_artifact_id": ids[1], "reason": "Rev B"}) == s1
        s2 = await call(c, "vault_supersede", {"old_artifact_id": ids[1], "new_artifact_id": ids[2], "reason": "Rev C"})
        assert s2["current_artifact_id"] == ids[2]
        chain = {x["artifact_id"]: x["supersedes"] for x in (await call(c, "vault_versions", {"logical_name": "quote:V-B"}))["versions"]}
        assert chain == {ids[0]: None, ids[1]: ids[0], ids[2]: ids[1]}  # the supersedes chain, persisted
        assert rows(db, "SELECT artifact_id, superseded_by, supersede_reason FROM artifacts ORDER BY seq") == [
            (ids[0], ids[1], "Rev B"), (ids[1], ids[2], "Rev C"), (ids[2], None, None)]
        # chain integrity: a branch, a cycle, a self-supersede, an unknown or cross-name artifact are all refused
        await call(c, "vault_supersede", {"old_artifact_id": ids[0], "new_artifact_id": ids[2], "reason": "x"}, error="CONFLICT")
        await call(c, "vault_supersede", {"old_artifact_id": ids[2], "new_artifact_id": ids[0], "reason": "x"}, error="CONFLICT")
        await call(c, "vault_supersede", {"old_artifact_id": ids[2], "new_artifact_id": ids[2], "reason": "x"}, error="INVALID_INPUT")
        await call(c, "vault_supersede", {"old_artifact_id": ids[2], "new_artifact_id": "sha256:" + "1" * 64, "reason": "x"}, error="NOT_FOUND")
        other = (await call(c, "vault_put", {"content_b64": b64(b"unrelated"), "mime_type": "text/plain", "logical_name": "other"}))["artifact_id"]
        await call(c, "vault_supersede", {"old_artifact_id": ids[2], "new_artifact_id": other, "reason": "x"}, error="CONFLICT")
        # the head of the chain from any starting point
        assert (await call(c, "vault_supersede", {"old_artifact_id": ids[0], "new_artifact_id": ids[1], "reason": "Rev B"}))["current_artifact_id"] == ids[2]
