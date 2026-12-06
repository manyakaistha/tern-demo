from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp import Client
from mcp_bid_leveler.server import SERVER, build_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def store(tmp_path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


@pytest.fixture
async def client(store: BlobStore):
    async with Client(build_server(store=store)) as c:
        yield c


@pytest.fixture
def extract(store: BlobStore, client: Client) -> Callable[..., Awaitable[dict[str, Any]]]:
    sc = T.scenario()

    async def _extract(docs: list[dict[str, Any]], vendor: str, **kw: Any) -> dict[str, Any]:
        return await T.call_checked(client, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, d) for d in docs], "vendor_id": vendor,
            "package_id": sc["project"]["package_id"], "scope_items": sc["scope_items"], **kw})
    return _extract
