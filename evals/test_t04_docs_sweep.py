"""E-20: the deterministic exclusion sweep over every block (footnotes included) finds exactly the planted exclusions.

The regexes are the blueprint's (`exclud`, `by others`, `not included`, `FOB factory`, `available at additional cost`).
V-A's hits must be exactly footnotes 3, 5 and 6 on p.14 (so the fixtures' filler cannot create false exclusions);
V-C and Rev B (the other quote PDFs) must have none.
"""
from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path

from amber_connectors_sdk.blobs import BlobStore
from mcp_doc_parser.service import Service

RENDERED = Path(__file__).resolve().parents[1] / "fixtures" / "rendered"
SWEEP = re.compile(r"exclud|by others|not included|FOB factory|available at additional cost", re.I)


def sweep(name: str, kind: str = "pdf") -> list[tuple[int, str]]:
    with tempfile.TemporaryDirectory() as td:
        blobs = BlobStore(td)
        aid, _ = blobs.put_bytes((RENDERED / name).read_bytes())
        doc = asyncio.run(Service(blobs).load(aid, kind)).record["parsed"]
        hits = [(b["page"], b["text"]) for b in doc["blocks"] if SWEEP.search(b["text"])]
        hits += [(r["page"], " ".join(r["cells"].values())) for t in doc["tables"] for r in t["rows"]
                 if SWEEP.search(" ".join(r["cells"].values()))]
        return hits


def test_va_sweep_hits_exactly_footnotes_3_5_6():
    hits = sweep("quote_VA_northline.pdf")
    assert [(p, t.split(".")[0]) for p, t in hits] == [(14, "3"), (14, "5"), (14, "6")], hits


def test_other_quote_pdfs_and_spec_have_no_exclusion_hits():
    assert sweep("quote_VB_revB.pdf") == []
    assert sweep("quote_VX_apex.pdf") == []
    assert sweep("spec_26_23_00.pdf") == []
    import shutil
    if shutil.which("tesseract"):
        assert sweep("quote_VC_cobalt_scan.pdf") == []
