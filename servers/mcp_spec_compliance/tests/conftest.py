from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import norm_value
from mcp import Client
from mcp_spec_compliance.server import build_server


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
def make_quote() -> Callable[..., dict[str, Any]]:
    """Build a real, cited QuoteExtraction ENVELOPE for a vendor from statements ``(param, value, sentence)``;
    several statements for one parameter become a list value with ``conflict=true`` (as extract_quote produces)."""

    def _mk(vendor: str, statements: list[tuple[str, Any, str]], *, name: str | None = None) -> dict[str, Any]:
        d = T.Doc(name or f"quote_{vendor}", pages=2).block(1, "1 Switchgear lineup $1,000").block(1, "Total $1,000")
        for _, _, text in statements:
            d.block(2, text)
        doc = d.build()
        src = SourceSet([doc])
        tech: dict[str, dict[str, Any]] = {}
        for p, v, text in statements:
            uid = next(u.uid for u in src.units if u.text == text)
            cid = src.cite(uid, text)
            slot = tech.setdefault(p, {"vals": {}, "cids": []})
            slot["vals"].setdefault(norm_value(v), v)
            slot["cids"].append(cid)
        out: dict[str, dict[str, Any]] = {}
        for p, s_ in tech.items():
            vals = list(s_["vals"].values())
            if p == "blanket_compliance_statement":
                out[p] = {"value": vals[0], "citation_ids": s_["cids"]}
            elif len(vals) == 1:
                out[p] = {"value": vals[0], "citation_ids": s_["cids"], "conflict": False}
            else:
                out[p] = {"value": vals, "citation_ids": s_["cids"], "conflict": True}
        result = {"vendor_id": vendor, "rev": "A", "package_alias": {"text": "Switchgear lineup", "citation_id": src.cite("d0/b0", "Switchgear lineup")},
                  "line_items": [{"line": 1, "desc": "Switchgear lineup", "amount": 1000, "citation_id": src.cite("d0/b0", "$1,000")}],
                  "printed_total": {"amount": 1000, "citation_id": src.cite("d0/b1", "Total $1,000")}, "scope": {},
                  "lead_time": {"raw": "", "basis": "UNSTATED", "citation_id": src.cite("d0/b0", "Switchgear")}, "tech": out}
        return {"schema_version": "amber.envelope/1.0", "status": "OK", "result": result, "citations": src.citation_objects()}
    return _mk
