"""T-04 downstream contract: a deterministic, LLM-free reader of ``ParsedDocument`` can level V-A / V-B / V-C from the
REAL rendered documents (this is what the cross-server E2E does with the leveler's extractor).

Reads: table rows with columns exactly ``Line | Description | Amount`` and, when no table exists (OCR scan), blocks
whose text is ``<line> <description> $<amount>``. Totals come from ``Total $N`` blocks. Compares to the scenario.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from mcp_doc_parser.service import Service

ROOT = Path(__file__).resolve().parents[1]
RENDERED = ROOT / "fixtures" / "rendered"
SCEN = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
V = {v["vendor_id"]: v for v in SCEN["vendors"]}
LINE_RE = re.compile(r"^(\d+) (.+?) \$([\d,]+)(?: - included)?$")
TOTAL_RE = re.compile(r"^Total \$([\d,]+)$")
COLS = ["Line", "Description", "Amount"]


def amount(s: str) -> int:
    m = re.search(r"\$([\d,]+)", s)
    assert m, s
    return int(m.group(1).replace(",", ""))


def items_from_tables(doc: dict) -> list[tuple[int, str, int]]:
    out = []
    for t in doc["tables"]:
        if t["columns"] == COLS:
            out += [(int(r["cells"]["Line"]), r["cells"]["Description"], amount(r["cells"]["Amount"])) for r in t["rows"]]
    return out


def items_from_blocks(doc: dict) -> list[tuple[int, str, int]]:
    out = []
    for b in doc["blocks"]:
        m = LINE_RE.match(b["text"])
        if m:
            out.append((int(m.group(1)), m.group(2), int(m.group(3).replace(",", ""))))
    return out


def printed_total(doc: dict) -> int:
    (t,) = [TOTAL_RE.match(b["text"]) for b in doc["blocks"] if TOTAL_RE.match(b["text"])]
    return int(t.group(1).replace(",", ""))


def expected(vid: str, rev_b: bool = False) -> list[tuple[int, str, int]]:
    items = V[vid]["quote"]["line_items"]
    return [(i["line"], i["desc"], i["amount"] + (V[vid]["rev_b"]["line_1_adder"] if rev_b and i["line"] == 1 else 0))
            for i in items]


@pytest.fixture(scope="module")
def parse():
    with tempfile.TemporaryDirectory() as td:
        blobs = BlobStore(td)
        svc = Service(blobs)

        def go(name: str, kind: str) -> dict:
            aid, _ = blobs.put_bytes((RENDERED / name).read_bytes())
            return asyncio.run(svc.load(aid, kind)).record["parsed"]
        yield go


def test_va_levels_from_stitched_table_with_the_arithmetic_trap_intact(parse):
    doc = parse("quote_VA_northline.pdf", "pdf")
    items = items_from_tables(doc)
    assert items == expected("V-A")
    assert sum(a for *_, a in items) == 1182400 and printed_total(doc) == 1128400   # printed total is the typo
    # fallback path (no table): the same items are readable from row text
    rows = [" ".join(r["cells"][c] for c in COLS) for r in doc["tables"][0]["rows"]]
    assert [tuple([int(LINE_RE.match(r).group(1))]) for r in rows] == [(i,) for i in range(1, 7)]


def test_vb_rev_a_xlsx_and_rev_b_pdf(parse):
    x = parse("VB_pricing.xlsx", "xlsx")
    items = items_from_tables(x)
    assert items == [(i, d, a) for i, d, a in expected("V-B")]
    assert sum(a for *_, a in items) == V["V-B"]["quote"]["printed_total"] == 1241750
    assert printed_total(x) == 1241750          # same `Total $N` reader as the PDFs: the xlsx total is one text cell
    rb = parse("quote_VB_revB.pdf", "pdf")
    rb_items = items_from_tables(rb)
    assert rb_items == expected("V-B", rev_b=True)
    assert sum(a for *_, a in rb_items) == printed_total(rb) == V["V-B"]["rev_b"]["printed_total"] == 1294350


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_vc_scan_levels_from_ocr_blocks_without_tables(parse):
    doc = parse("quote_VC_cobalt_scan.pdf", "pdf")
    assert doc["tables"] == []
    items = items_from_blocks(doc)
    assert items == expected("V-C")
    assert printed_total(doc) == sum(a for *_, a in items) == V["V-C"]["quote"]["printed_total"] == 1329000
