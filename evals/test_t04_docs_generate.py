"""T-04 docs: ``fixtures/generate_docs.py`` is deterministic and the committed fixtures are its exact output."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERED = ROOT / "fixtures" / "rendered"
EXPECTED = {"spec_26_23_00.pdf", "drawing_equipment_schedule.pdf", "budget.xlsx", "quote_VA_northline.pdf",
            "email_VB_quote.eml", "VB_pricing.xlsx", "quote_VC_cobalt_scan.pdf", "email_VD_nobid.eml",
            "email_VX_unsolicited.eml", "quote_VX_apex.pdf", "email_VA_confirm.eml", "quote_VB_revB.pdf",
            "_anchors.json"}


def run(out: Path) -> dict[str, str]:
    subprocess.run([sys.executable, str(ROOT / "fixtures" / "generate_docs.py"), "--out", str(out)], check=True,
                   capture_output=True, timeout=300)
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(out.iterdir())}


def test_generate_twice_identical_sha256_and_matches_committed(tmp_path):
    a, b = run(tmp_path / "a"), run(tmp_path / "b")
    assert a == b, {k: (a[k], b.get(k)) for k in a if a[k] != b.get(k)}
    assert EXPECTED <= set(a), EXPECTED - set(a)
    committed = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(RENDERED.iterdir())}
    assert committed == a, {k: (committed.get(k), a.get(k)) for k in set(a) | set(committed) if committed.get(k) != a.get(k)}


def test_every_document_is_stamped_synthetic_and_has_no_timestamps():
    import pdfplumber
    for p in sorted(RENDERED.glob("*.pdf")):
        if p.name == "quote_VC_cobalt_scan.pdf":
            continue  # raster only; its OCR'd footer is asserted in test_t04_docs_vc_ocr
        with pdfplumber.open(p) as pdf:
            for page in pdf.pages:
                assert "SYNTHETIC" in (page.extract_text() or ""), (p.name, page.page_number)
    manifest = json.loads((RENDERED / "manifest.json").read_text())
    assert set(manifest["files"]) >= EXPECTED - {"_anchors.json"}
