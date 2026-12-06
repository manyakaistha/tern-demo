"""T-04 / E-23: the V-C raster scan (200 dpi, 1.2 deg skew, seeded light noise) through the real OCR path.

Skips cleanly when tesseract is not installed (``make verify`` stays green on such a machine); the no-tesseract
behaviour itself is asserted in ``servers/mcp_doc_parser/tests`` with a PATH that lacks it.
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
pytestmark = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")


def iou(p, q):
    ix, iy = max(0, min(p[2], q[2]) - max(p[0], q[0])), max(0, min(p[3], q[3]) - max(p[1], q[1]))
    i = ix * iy
    return i / ((p[2] - p[0]) * (p[3] - p[1]) + (q[2] - q[0]) * (q[3] - q[1]) - i)


@pytest.fixture(scope="module")
def parsed():
    with tempfile.TemporaryDirectory() as td:
        blobs = BlobStore(td)
        aid, _ = blobs.put_bytes((RENDERED / "quote_VC_cobalt_scan.pdf").read_bytes())
        svc = Service(blobs)
        ld = asyncio.run(svc.load(aid, "pdf"))
        yield aid, ld.record["parsed"], ld.record


def test_scan_is_image_only_and_ocr_path_was_used(parsed):
    import pdfplumber
    with pdfplumber.open(RENDERED / "quote_VC_cobalt_scan.pdf") as pdf:
        assert all(len(p.chars) == 0 and len(p.images) == 1 for p in pdf.pages)
    _, doc, rec = parsed
    assert doc["extraction"]["method"] == "ocr" and doc["extraction"]["mean_ocr_conf"] >= 0.80
    assert rec["ocr_pages"] == [1, 2, 3] and not rec["degraded"]
    assert all("ocr_conf" in b and 0 <= b["ocr_conf"] <= 1 for b in doc["blocks"])
    assert any("SYNTHETIC" in b["text"] for b in doc["blocks"] if b["kind"] == "footer")


def test_vc_line_items_total_and_finish_recovered_exactly(parsed):
    _, doc, _ = parsed
    texts = [b["text"] for b in doc["blocks"]]
    blob = "\n".join(texts)
    q = SCEN["vendors"][2]["quote"]
    for it in q["line_items"]:
        # '<line> <description> $<amount>' on ONE block, amount as digits identical to the scenario
        want = re.compile(rf"^{it['line']} {re.escape(it['desc'])} \${it['amount']:,}$")
        assert any(want.match(t) for t in texts), (it, texts)
        assert f"${it['amount']:,}" in blob
    assert any(re.fullmatch(rf"Total \${q['printed_total']:,}", t) for t in texts), texts
    digits = {re.sub(r"\D", "", m) for m in re.findall(r"\$[\d,]+", blob)}
    assert str(q["printed_total"]) in digits and str(q["line_items"][0]["amount"]) in digits
    req9 = next(r for r in SCEN["spec_requirements"] if r["req_id"] == "R-09")
    assert req9["param"] == "finish"
    assert q["tech"]["finish"] == "ANSI 49 medium light gray"
    assert any(t == f"Finish: {q['tech']['finish']}" for t in texts), texts
    assert any(q["lead_time"]["raw"] in t for t in texts), [t for t in texts if "Ship" in t]


def test_ocr_block_boxes_share_the_original_skewed_frame_with_the_anchors(parsed):
    _, doc, _ = parsed
    anchors = json.loads((RENDERED / "_anchors.json").read_text())["documents"]["quote_VC_cobalt_scan.pdf"]["anchors"]
    rows = []
    for a in anchors:
        cands = [(iou(a["bbox"], b["bbox"]), b) for b in doc["blocks"] if b["page"] == a["page"]]
        best, blk = max(cands, key=lambda t: t[0])
        # Tesseract can capitalize the whole kAIC unit on otherwise identical text.
        observed = re.sub(r"\bkaic\b", "kAIC", blk["text"], flags=re.IGNORECASE)
        rows.append((a["id"], round(best, 2), observed == a["text"]))
    bad = [r for r in rows if r[1] < 0.5 or not r[2]]
    assert not bad, rows
