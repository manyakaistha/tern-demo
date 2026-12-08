"""Service-level tests on the REAL rendered fixture bytes (no mocks): blocks, bboxes, tables, cache, OCR degrade."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure
from mcp_doc_parser import pdfparse
from mcp_doc_parser.service import Service, sniff

RENDERED = Path(__file__).resolve().parents[3] / "fixtures" / "rendered"


def put(blobs: BlobStore, name: str) -> str:
    return blobs.put_bytes((RENDERED / name).read_bytes())[0]


def load(svc: Service, aid: str, kind: str | None, ocr: str = "auto"):
    return asyncio.run(svc.load(aid, kind, ocr))


@pytest.fixture
def blobs(tmp_path):
    return BlobStore(tmp_path / "blobs")


def test_sniff_real_files():
    assert sniff((RENDERED / "spec_26_23_00.pdf").read_bytes()) == "pdf"
    assert sniff((RENDERED / "budget.xlsx").read_bytes()) == "xlsx"
    assert sniff((RENDERED / "email_VD_nobid.eml").read_bytes()) == "eml"
    assert sniff(b"hello world") == "unknown"


def test_native_pdf_blocks_have_contract_shape_and_in_page_boxes(blobs):
    svc = Service(blobs)
    aid = put(blobs, "quote_VA_northline.pdf")
    rec = load(svc, aid, "pdf").record
    doc = rec["parsed"]
    assert doc["page_count"] == 16 and rec["extraction"] == pdfparse.NATIVE_EXTRACTION
    seen = set()
    for b in doc["blocks"]:
        assert b["block_id"] not in seen
        seen.add(b["block_id"])
        x0, t, x1, bt = b["bbox"]
        assert 0 <= x0 < x1 <= 595.28 and 0 <= t < bt <= 841.89 and b["text"] == b["text"].strip()
        assert b["kind"] in {"heading", "paragraph", "footnote", "list_item", "caption", "header", "footer"}
    assert {b["kind"] for b in doc["blocks"]} >= {"heading", "paragraph", "footnote", "header", "footer"}
    assert sum(1 for b in doc["blocks"] if b["kind"] == "footer") == 16
    # the printed total is its own block with the digits the arithmetic check needs
    assert any(b["text"] == "Total $1,128,400" and b["page"] == 3 for b in doc["blocks"])
    # table words are NOT duplicated as blocks (rows carry them)
    assert not any(b["text"].startswith("1 Main section") for b in doc["blocks"])


def test_stitching_requires_repeated_header_alignment_and_page_bottom(blobs):
    svc = Service(blobs)
    doc = load(svc, put(blobs, "quote_VA_northline.pdf"), "pdf").record["parsed"]
    (t,) = doc["tables"]
    assert t["stitched"] and t["pages"] == [2, 3] and t["columns"] == ["Line", "Description", "Amount"]
    assert [r["row_index"] for r in t["rows"]] == [1, 2, 3, 4, 5, 6]
    assert all(r["bbox"][1] < r["bbox"][3] for r in t["rows"])
    # a one-page table is not stitched
    dwg = load(svc, put(blobs, "drawing_equipment_schedule.pdf"), "pdf").record["parsed"]
    assert dwg["tables"][0]["stitched"] is False and dwg["tables"][0]["pages"] == [1]
    rb = load(svc, put(blobs, "quote_VB_revB.pdf"), "pdf").record["parsed"]
    assert rb["tables"][0]["columns"] == ["Line", "Description", "Amount"]
    assert [r["cells"]["Amount"] for r in rb["tables"][0]["rows"]] == ["$1,165,550", "$0 - included", "$22,400", "$0 - included", "$106,400"]


def test_xlsx_cells_blocks_and_tables(blobs):
    svc = Service(blobs)
    aid = put(blobs, "VB_pricing.xlsx")
    rec = load(svc, aid, "xlsx").record
    doc = rec["parsed"]
    cells = {s["name"]: s["cells"] for s in doc["sheets"]}
    assert cells["Clarifications"]["B4"] == "65kAIC @ 480V frames" and cells["Pricing"]["D8"] == "$0 - included"
    assert None not in [v for s in cells.values() for v in s.values()]
    g = Service.resolve(aid, "xlsx", rec, "Clarifications!B4")
    assert g["anchor_type"] == "XLSX_CELL" and g["sheet_cell"] == "Clarifications!B4" and g["text"] == "65kAIC @ 480V frames"
    row = Service.resolve(aid, "xlsx", rec, "t1.r2")
    assert row["sheet_cell"] == "Pricing!A8:D8" and row["text"] == "2 Freight FOB jobsite $0 - included"
    cell = Service.resolve(aid, "xlsx", rec, "t1.r2.c3")
    assert cell["sheet_cell"] == "Pricing!D8" and cell["text"] == "$0 - included"


def test_budget_numbers_stay_numbers(blobs):
    rec = load(Service(blobs), put(blobs, "budget.xlsx"), "xlsx").record
    s = {x["name"]: x["cells"] for x in rec["parsed"]["sheets"]}
    assert s["Budget"]["C7"] == 1450000 and isinstance(s["Budget"]["C7"], int)
    assert [s["Leveling Allowances"][f"C{i}"] for i in range(3, 8)] == [38500, 24000, 41200, 18600, 15800]


def test_email_attachments_land_in_blobstore_and_message_ids(blobs):
    svc = Service(blobs)
    aid = put(blobs, "email_VB_quote.eml")
    p = load(svc, aid, "eml").record["parsed"]
    assert p["message_id"] == "<vb-quote-a-0001@tarnhollow-power-systems.invalid>"
    (att,) = p["attachments"]
    assert att["filename"] == "VB_pricing.xlsx" and blobs.get(att["artifact_id"]) == (RENDERED / "VB_pricing.xlsx").read_bytes()
    nested = load(svc, att["artifact_id"], "xlsx").record["parsed"]            # attachment is parseable by id
    assert nested["sheets"][0]["name"] == "Pricing"
    assert p["to_addrs"] == ["procurement@amber.invalid"] and p["date"].startswith("2026-12-07")
    nb = load(svc, put(blobs, "email_VD_nobid.eml"), "eml").record["parsed"]
    assert nb["in_reply_to"] is not None and nb["attachments"] == [] and "decline" in nb["body_blocks"][0]["text"]
    ux = load(svc, put(blobs, "email_VX_unsolicited.eml"), "eml").record["parsed"]
    assert ux["in_reply_to"] is None and ux["thread_id"] == ux["message_id"]


def test_cache_hit_by_sha_and_version_and_wrong_kind_is_rejected(blobs):
    svc = Service(blobs)
    aid = put(blobs, "spec_26_23_00.pdf")
    first, second = load(svc, aid, "pdf"), load(Service(blobs), aid, "pdf")
    assert first.cached is False and second.cached is True and first.record == second.record
    ptrs = [p for p in (blobs.root / "_idx" / "doc_parser").rglob("*") if p.is_file() and p.parent.name != "latest"]
    assert len(ptrs) == 1 and ptrs[0].name == aid.removeprefix("sha256:")
    assert blobs.exists(ptrs[0].read_text().strip())                           # the cache entry IS a blob
    with pytest.raises(ToolFailure) as e:
        load(svc, aid, "xlsx")
    assert e.value.code == "INVALID_INPUT"
    with pytest.raises(ToolFailure) as e:
        load(svc, "sha256:" + "0" * 64, "pdf")
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(ToolFailure) as e:
        load(svc, blobs.put_bytes(b"plain text, not a document")[0], None)
    assert e.value.code == "INVALID_INPUT"


def test_scan_without_tesseract_is_loud_not_silent_and_not_cached(blobs, tmp_path, monkeypatch):
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert not pdfparse.tesseract_available()
    svc = Service(blobs)
    aid = put(blobs, "quote_VC_cobalt_scan.pdf")
    ld = load(svc, aid, "pdf")
    rec = ld.record
    assert rec["degraded"] and rec["extraction"] < 0.80
    assert any(w.startswith("OCR_UNAVAILABLE") for w in rec["warnings"]) and rec["parsed"]["extraction"]["warnings"]
    assert rec["parsed"]["blocks"] == [] and rec["missing_text_pages"] == [1, 2, 3]
    status, conf, warns = svc.confidence_and_warnings(rec)
    assert status == "PARTIAL" and conf["components"]["extraction"] < 0.80 and conf["band"] == "LOW"
    assert warns and warns[0]["code"] == "OCR_UNAVAILABLE"
    assert not (blobs.root / "_idx").exists()                                  # degraded parse is never cached
    # hint ocr=off on a scan: also explicit
    off = load(svc, aid, "pdf", "off").record
    assert off["parsed"]["blocks"] == [] and any("OCR disabled" in w or "EMPTY_TEXT" in w for w in off["warnings"])


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_scan_with_tesseract_returns_text_with_per_block_confidence(blobs):
    svc = Service(blobs)
    aid = put(blobs, "quote_VC_cobalt_scan.pdf")
    rec = load(svc, aid, "pdf").record
    doc = rec["parsed"]
    assert doc["extraction"]["method"] == "ocr" and 0.80 <= doc["extraction"]["mean_ocr_conf"] <= 1.0
    assert rec["extraction"] >= 0.80 and not rec["degraded"]
    assert all("ocr_conf" in b for b in doc["blocks"])
    assert any("$1,329,000" in b["text"] for b in doc["blocks"])
    assert load(Service(blobs), aid, "pdf").cached                              # OCR result IS cached


def test_json_roundtrip_of_cached_record_is_lossless(blobs):
    svc = Service(blobs)
    aid = put(blobs, "quote_VB_revB.pdf")
    rec = load(svc, aid, "pdf").record
    assert json.loads(json.dumps(rec)) == rec


def _two_page_table(path: Path, *, x_shift: float, bottom_gap: float, repeat_header: bool, hdr2: str = "Amount") -> bytes:
    """Real PDF bytes: a ruled 3-column table on page 1 and its continuation on page 2."""
    from reportlab.pdfgen.canvas import Canvas
    h = 841.89
    c = Canvas(str(path), pagesize=(595.28, h), invariant=1)

    def grid(x0: float, top: float, rows: list[list[str]]) -> float:
        cols = [x0, x0 + 40, x0 + 300, x0 + 400]
        ys = [top + 22 * i for i in range(len(rows) + 1)]
        for y in ys:
            c.line(cols[0], h - y, cols[-1], h - y)
        for x in cols:
            c.line(x, h - ys[0], x, h - ys[-1])
        c.setFont("Helvetica", 9)
        for ri, r in enumerate(rows):
            for ci, t in enumerate(r):
                c.drawString(cols[ci] + 4, h - (ys[ri] + 14), t)
        return ys[-1]

    rows1 = [["Line", "Description", "Amount"], ["1", "alpha item", "$10"], ["2", "beta item", "$20"]]
    # page-1 table bottom lands `bottom_gap` pt above the footer band (h - 50)
    top1 = (h - 50 - bottom_gap) - 22 * len(rows1)
    grid(54, top1, rows1)
    c.showPage()
    rows2 = ([["Line", "Description", hdr2]] if repeat_header else []) + [["3", "gamma item", "$30"], ["4", "delta item", "$40"]]
    grid(54 + x_shift, 80, rows2)
    c.showPage()
    c.save()
    return path.read_bytes()


@pytest.mark.parametrize("kw,stitched", [
    (dict(x_shift=0, bottom_gap=10, repeat_header=True), True),
    (dict(x_shift=2.5, bottom_gap=39, repeat_header=True), True),            # inside both tolerances
    (dict(x_shift=0, bottom_gap=120, repeat_header=True), False),            # ends >40 pt above the page bottom
    (dict(x_shift=8, bottom_gap=10, repeat_header=True), False),             # x-misaligned by more than 3 pt
    (dict(x_shift=0, bottom_gap=10, repeat_header=True, hdr2="Total"), False),  # header differs
])
def test_stitch_rule_boundaries_with_real_generated_pdfs(blobs, tmp_path, kw, stitched):
    data = _two_page_table(tmp_path / "t.pdf", **kw)
    res = pdfparse.parse_pdf(data)["parsed"]["tables"]
    if stitched:
        (t,) = res
        assert t["stitched"] and t["pages"] == [1, 2] and [r["cells"]["Description"] for r in t["rows"]] == \
            ["alpha item", "beta item", "gamma item", "delta item"]
        assert [r["page"] for r in t["rows"]] == [1, 1, 2, 2]
    else:
        assert len(res) == 2 and not any(t["stitched"] for t in res)


def test_expect_tables_false_keeps_table_words_as_blocks(blobs):
    svc = Service(blobs)
    aid = put(blobs, "drawing_equipment_schedule.pdf")
    off = asyncio.run(svc.load(aid, "pdf", "auto", False)).record["parsed"]
    on = asyncio.run(svc.load(aid, "pdf", "auto", True)).record["parsed"]
    assert off["tables"] == [] and any("distribution switchgear lineup" in b["text"] for b in off["blocks"])
    assert on["tables"] and not any("distribution switchgear lineup" in b["text"] for b in on["blocks"])


def all_ids(kind: str, rec: dict) -> list[tuple[str, str]]:
    p = rec["parsed"]
    if kind == "eml":
        return [(b["block_id"], b["text"]) for b in p["body_blocks"]]
    out = [(b["block_id"], b["text"]) for b in p["blocks"]]
    for t in p["tables"]:
        for r in t["rows"]:
            out.append((f"{t['table_id']}.r{r['row_index']}", " ".join(r["cells"][c] for c in t["columns"] if r["cells"].get(c))))
            out += [(f"{t['table_id']}.r{r['row_index']}.c{i}", r["cells"][c]) for i, c in enumerate(t["columns"], 1) if c in r["cells"]]
    return out


HAVE_TESS = shutil.which("tesseract") is not None
VARIANTS = [("auto", True), ("off", True), ("auto", False), ("off", False)] + \
           ([("force", True), ("force", False)] if HAVE_TESS else [])


@pytest.mark.parametrize("name", ["drawing_equipment_schedule.pdf", "quote_VB_revB.pdf"])
def test_get_block_resolves_ids_of_whatever_hint_variant_was_last_returned(blobs, name):
    aid = put(blobs, name)
    for ocr, tables in VARIANTS:
        ld = asyncio.run(Service(blobs).load(aid, "pdf", ocr, tables))                # parse with hints ...
        ids = all_ids("pdf", ld.record)
        assert ids
        cold = Service(blobs)                                                          # ... then a cold get_block
        latest = asyncio.run(cold.load_latest(aid))
        for bid, text in ids:
            got = Service.resolve(aid, latest.kind, latest.record, bid)
            assert got["text"] == text, (ocr, tables, bid)
    if HAVE_TESS:   # force OCR on native text really ran OCR: per-block confidence and method=ocr
        f = asyncio.run(Service(blobs).load(aid, "pdf", "force", True)).record
        assert f["parsed"]["extraction"]["method"] == "ocr" and all("ocr_conf" in b for b in f["parsed"]["blocks"])
        assert f["ocr_pages"] == list(range(1, f["parsed"]["page_count"] + 1))


@pytest.mark.skipif(not HAVE_TESS, reason="tesseract not installed")
def test_mixed_document_native_page_plus_scanned_page(blobs, tmp_path):
    """Page 1 has a text layer, page 2 is a raster of V-A page 3: only page 2 goes through OCR (skip_text)."""
    import io
    import pypdfium2 as pdfium
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas
    img = pdfium.PdfDocument((RENDERED / "quote_VA_northline.pdf").read_bytes())[2].render(scale=200 / 72).to_pil().convert("L")
    png = io.BytesIO()
    img.save(png, format="PNG")
    c = Canvas(str(tmp_path / "mixed.pdf"), pagesize=(595.28, 841.89), invariant=1)
    c.setFont("Helvetica", 12)
    c.drawString(72, 700, "Native page one. Total native $42")
    c.showPage()
    c.drawImage(ImageReader(io.BytesIO(png.getvalue())), 0, 0, width=595.28, height=841.89)
    c.showPage()
    c.save()
    aid = blobs.put_bytes((tmp_path / "mixed.pdf").read_bytes())[0]
    rec = asyncio.run(Service(blobs).load(aid, "pdf")).record
    assert rec["ocr_pages"] == [2] and rec["missing_text_pages"] == [2] and not rec["degraded"]
    b1 = [b for b in rec["parsed"]["blocks"] if b["page"] == 1 and b["kind"] != "footer"]
    b2 = [b for b in rec["parsed"]["blocks"] if b["page"] == 2]
    assert [b["text"] for b in b1] == ["Native page one. Total native $42"] and "ocr_conf" not in b1[0]
    assert any(b["text"] == "Total $1,128,400" and "ocr_conf" in b for b in b2), [b["text"] for b in b2]
    assert rec["parsed"]["extraction"]["method"] == "ocr" and rec["extraction"] <= pdfparse.NATIVE_EXTRACTION


def test_degraded_mixed_document_keeps_native_pages_and_warns(blobs, tmp_path, monkeypatch):
    from reportlab.pdfgen.canvas import Canvas
    c = Canvas(str(tmp_path / "m.pdf"), pagesize=(595.28, 841.89), invariant=1)
    c.drawString(72, 700, "Native page one with enough text here")
    c.showPage()
    c.showPage()    # blank page without any text layer or image
    c.save()
    monkeypatch.setenv("PATH", str(tmp_path))
    aid = blobs.put_bytes((tmp_path / "m.pdf").read_bytes())[0]
    rec = asyncio.run(Service(blobs).load(aid, "pdf")).record
    assert rec["degraded"] and rec["extraction"] < 0.80 and any(b["page"] == 1 for b in rec["parsed"]["blocks"])
    assert any("OCR_UNAVAILABLE" in w and "2" in w for w in rec["warnings"])
