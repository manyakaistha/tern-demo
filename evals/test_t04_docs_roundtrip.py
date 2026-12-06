"""T-04: ``get_block`` round-trips the EXACT text of every block id the citation verifier will string-match."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure
from mcp_doc_parser.service import Service

RENDERED = Path(__file__).resolve().parents[1] / "fixtures" / "rendered"


def ids_of(kind: str, rec: dict) -> list[tuple[str, str]]:
    p = rec["parsed"]
    out = []
    if kind == "eml":
        return [(b["block_id"], b["text"]) for b in p["body_blocks"]]
    out += [(b["block_id"], b["text"]) for b in p["blocks"]]
    for t in p["tables"]:
        for r in t["rows"]:
            out.append((f"{t['table_id']}.r{r['row_index']}", " ".join(r["cells"][c] for c in t["columns"] if r["cells"].get(c))))
            for ci, col in enumerate(t["columns"], start=1):
                if col in r["cells"]:
                    out.append((f"{t['table_id']}.r{r['row_index']}.c{ci}", r["cells"][col]))
    for s in p.get("sheets", []):
        out += [(f"{s['name']}!{ref}", str(v)) for ref, v in s["cells"].items()]
    return out


@pytest.mark.parametrize("name,kind", [("quote_VA_northline.pdf", "pdf"), ("spec_26_23_00.pdf", "pdf"),
                                       ("quote_VB_revB.pdf", "pdf"), ("VB_pricing.xlsx", "xlsx"), ("budget.xlsx", "xlsx"),
                                       ("email_VB_quote.eml", "eml"), ("email_VC_quote.eml", "eml")])
def test_get_block_returns_exact_text_for_every_block_id(name, kind):
    with tempfile.TemporaryDirectory() as td:
        blobs = BlobStore(td)
        aid, _ = blobs.put_bytes((RENDERED / name).read_bytes())
        svc = Service(blobs)
        rec = asyncio.run(svc.load(aid, kind)).record
        ids = ids_of(kind, rec)
        assert len(ids) >= 2
        for bid, text in ids:
            # cold: a NEW Service instance, parse served from the blob cache, sniffed (no kind hint)
            ld = asyncio.run(Service(blobs).load(aid, None))
            assert ld.cached
            got = Service.resolve(aid, ld.kind, ld.record, bid)
            assert got["text"] == text and got["block_id"] == bid and got["artifact_id"] == aid, (bid, got, text)
            assert got["anchor_type"] in ("PDF_SPAN", "PDF_TABLE_CELL", "XLSX_CELL", "EMAIL_SPAN")
        with pytest.raises(ToolFailure):
            Service.resolve(aid, kind, rec, "b999999")
