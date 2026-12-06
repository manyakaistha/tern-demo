"""PDF -> ``ParsedDocument`` (blocks, tables, OCR). Pure functions over bytes; no I/O besides temp files for OCR.

Coordinates are PDF points with a TOP-LEFT origin (pdfplumber's native frame), so a block's ``bbox`` is exactly
what the contract and the citation highlighter use.

Pipeline
  1. text pages: pdfplumber words -> lines -> paragraphs (``blocks``); ruled tables via ``find_tables`` (table
     words are removed from ``blocks`` and live in ``tables[].rows``); tables repeated across pages with the
     same header, x-aligned within 3 pt and ending within 40 pt of the page bottom are stitched (E-22).
  2. image-only pages (no text layer): ``ocrmypdf`` (only when ``tesseract`` is on PATH) writes an invisible
     text layer in the ORIGINAL (skewed) page frame; words are regrouped into lines along the skew angle that
     the OCR text matrix carries, and per-word confidence comes from one tesseract TSV pass. Without
     tesseract the page yields NO text and an explicit warning with ``extraction < 0.80``; never silent.
  3. Docling is optional (import check only); pdfplumber alone passes every test.
"""
from __future__ import annotations

import io
import math
import re
import shutil
import statistics
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pdfplumber

PARSER_VERSION = "mcp-doc-parser/0.1.0 pdfplumber-0.11.11"
NATIVE_EXTRACTION = 0.98
DEGRADED_EXTRACTION = 0.30
OCR_VISION_THRESHOLD = 0.80          # E-23: below this the (Wave 3) Claude vision fallback is required
FOOTER_BAND, HEADER_BAND = 50.0, 46.0  # pt from the page bottom / top
STITCH_X_TOL, STITCH_BOTTOM_TOL = 3.0, 40.0
OCR_DPI = 200


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def docling_available() -> bool:
    """Docling 2.152.0 is optional. It is only probed, never required: pdfplumber passes every test alone."""
    try:
        import importlib.util
        return importlib.util.find_spec("docling") is not None
    except (ImportError, ValueError):
        return False


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def r2(x: float) -> float:
    return round(float(x), 2)


# ----------------------------------------------------------------------------------------------- data
@dataclass
class W:
    text: str
    x0: float
    top: float
    x1: float
    bottom: float
    size: float
    font: str
    conf: float | None = None

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def h(self) -> float:
        return self.bottom - self.top


@dataclass
class Line:
    words: list[W]
    v: float                     # perpendicular offset (rotation-invariant baseline coordinate)
    h: float
    bold: bool = False

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def bbox(self) -> list[float]:
        return [min(w.x0 for w in self.words), min(w.top for w in self.words),
                max(w.x1 for w in self.words), max(w.bottom for w in self.words)]


@dataclass
class PageResult:
    blocks: list[dict[str, Any]] = field(default_factory=list)
    tables: list[dict[str, Any]] = field(default_factory=list)   # raw per-page tables (pre-stitch)


# ----------------------------------------------------------------------------------------------- lines
def _page_angle(page: Any) -> float:
    """Median text-matrix angle in degrees (0 for native text; ~skew for OCR text laid along a slanted baseline)."""
    angs = []
    for c in page.chars:
        m = c.get("matrix")
        if m:
            angs.append(math.degrees(math.atan2(m[1], m[0])))
    return statistics.median(angs) if angs else 0.0


def group_lines(words: list[W], theta_deg: float, ocr: bool) -> list[Line]:
    th = math.radians(theta_deg)
    s, c = math.sin(th), math.cos(th)
    if not words:
        return []
    ref_h = statistics.median(w.h for w in words) if ocr else None
    keyed = sorted(((w.cy * c + w.cx * s, w) for w in words), key=lambda t: t[0])
    lines: list[list[tuple[float, W]]] = []
    for v, w in keyed:
        h = ref_h or w.h
        if lines:
            lv = statistics.fmean(t[0] for t in lines[-1])
            if abs(v - lv) <= 0.5 * h:
                lines[-1].append((v, w))
                continue
        lines.append([(v, w)])
    out = []
    for ln in lines:
        ws = sorted((t[1] for t in ln), key=lambda w: w.cx * c - w.cy * s)
        h = ref_h or statistics.median(w.h for w in ws)
        bold = all("bold" in w.font.lower() for w in ws)
        out.append(Line(ws, statistics.fmean(t[0] for t in ln), h, bold))
    return out


_LIST = re.compile(r"^(\d+(\.\d+)+(\.[A-Z])?|[A-Z]\.|\d+[.)]|[-•*])\s")
_FOOTNOTE = re.compile(r"^(\d+[.)]|[*†‡])\s")


def _merge_lines(lines: list[Line], ocr: bool) -> list[list[Line]]:
    k = 1.8 if ocr else 1.4
    paras: list[list[Line]] = []
    for ln in lines:
        if paras:
            prev = paras[-1][-1]
            same_size = abs(prev.h - ln.h) <= 0.15 * max(prev.h, ln.h) or ocr
            close = (ln.v - prev.v) <= k * max(prev.h, ln.h)
            # a new numbered item (clause / footnote) always starts its own block
            new_item = bool(_LIST.match(ln.text)) and not ocr
            if same_size and close and not new_item and not (prev.bold != ln.bold):
                paras[-1].append(ln)
                continue
        paras.append([ln])
    return paras


def _kind(first: Line, text: str, page_h: float, bbox: list[float], ocr: bool, med_h: float, nlines: int) -> str:
    if bbox[1] < HEADER_BAND:
        return "header"
    if bbox[3] > page_h - FOOTER_BAND:
        return "footer"
    if not ocr:
        if first.h <= 8.6 and _FOOTNOTE.match(text):
            return "footnote"
        if nlines == 1 and (first.h >= 12 or (first.bold and first.h >= 10 and "$" not in text)):
            return "heading"
        if _LIST.match(text):
            return "list_item"
        if re.match(r"^(Table|Figure|Fig\.)\s*\d", text):
            return "caption"
        return "paragraph"
    if nlines == 1 and first.h > 1.15 * med_h and len(text) < 60:
        return "heading"
    return "paragraph"


# ----------------------------------------------------------------------------------------------- tables
def _cell_text(s: str | None) -> str:
    return norm(s or "")


def _dedupe_cols(cols: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, c in enumerate(cols):
        c = c or f"col{i + 1}"
        seen[c] = seen.get(c, 0) + 1
        out.append(c if seen[c] == 1 else f"{c}_{seen[c]}")
    return out


def _page_tables(page: Any) -> list[dict[str, Any]]:
    out = []
    for t in page.find_tables():
        rows = t.rows
        if len(rows) < 2:
            continue
        text = t.extract()
        grid = []
        for row, texts in zip(rows, text, strict=True):
            cells = [c for c in row.cells]
            grid.append({"bbox": [r2(row.bbox[0]), r2(row.bbox[1]), r2(row.bbox[2]), r2(row.bbox[3])],
                         "cells": [None if c is None else [r2(v) for v in c] for c in cells],
                         "texts": [_cell_text(x) for x in texts]})
        out.append({"page": page.page_number, "bbox": [r2(v) for v in t.bbox], "grid": grid})
    return out


def _col_edges(grid_row: dict[str, Any]) -> list[float]:
    return [c[0] for c in grid_row["cells"] if c is not None]


def _build_tables(raw: list[dict[str, Any]], page_h: float) -> list[dict[str, Any]]:
    """Header detection, E-22 stitching, ids. ``raw`` is every page's tables in reading order."""
    tables: list[dict[str, Any]] = []
    last_by_page: dict[int, dict[str, Any]] = {}
    for rt in raw:
        header = rt["grid"][0]
        cols = _dedupe_cols(header["texts"])
        data = rt["grid"][1:]
        prev = last_by_page.get(rt["page"] - 1)
        stitched = False
        if prev is not None and cols == prev["columns"] and len(cols) > 0:
            edges_prev, edges_now = prev["_edges"], _col_edges(header)
            aligned = (len(edges_prev) == len(edges_now)
                       and all(abs(a - b) <= STITCH_X_TOL for a, b in zip(edges_prev, edges_now, strict=True))
                       and abs(prev["_x1"] - rt["bbox"][2]) <= STITCH_X_TOL)
            near_bottom = (page_h - FOOTER_BAND) - prev["_bottom"] <= STITCH_BOTTOM_TOL
            stitched = aligned and near_bottom
        target = prev if stitched else {"table_id": f"t{len(tables) + 1}", "pages": [], "columns": cols, "rows": [],
                                        "_edges": _col_edges(header), "_x1": rt["bbox"][2]}
        if stitched:
            target["stitched"] = True
        else:
            tables.append(target)
        if rt["page"] not in target["pages"]:
            target["pages"].append(rt["page"])
        target["_bottom"] = rt["bbox"][3]
        for g in data:
            idx = len(target["rows"]) + 1
            cells = {c: t for c, t in zip(target["columns"], g["texts"], strict=False)}
            cboxes = {c: b for c, b in zip(target["columns"], g["cells"], strict=False) if b is not None}
            target["rows"].append({"row_index": idx, "page": rt["page"], "bbox": g["bbox"], "cells": cells,
                                   "cell_bboxes": cboxes})
        last_by_page[rt["page"]] = target
    for t in tables:
        t.setdefault("stitched", False)
        for k in ("_edges", "_x1", "_bottom"):
            t.pop(k, None)
    return tables


# ----------------------------------------------------------------------------------------------- OCR
def _tesseract_tsv(png: Path) -> list[tuple[float, float, float, float, float, str]]:
    """(x0, top, x1, bottom, conf0..1, text) in PDF points for every word tesseract finds."""
    r = subprocess.run(["tesseract", str(png), "stdout", "--dpi", str(OCR_DPI), "tsv"], capture_output=True, text=True,
                       check=False, timeout=300)
    words = []
    sc = 72.0 / OCR_DPI
    for ln in r.stdout.splitlines()[1:]:
        p = ln.split("\t")
        if len(p) < 12 or p[0] != "5" or not p[11].strip():
            continue
        conf = float(p[10])
        if conf < 0:
            continue
        x, y, w, h = (float(p[i]) for i in (6, 7, 8, 9))
        words.append((x * sc, y * sc, (x + w) * sc, (y + h) * sc, conf / 100.0, p[11].strip()))
    return words


def _render_png(data: bytes, page_index: int, out: Path) -> None:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    pdf[page_index].render(scale=OCR_DPI / 72).to_pil().convert("L").save(out)


def _run_ocrmypdf(data: bytes, force: bool) -> bytes:
    import ocrmypdf
    with tempfile.TemporaryDirectory(prefix="mcp-doc-parser-ocr-") as td:
        src, dst = Path(td) / "in.pdf", Path(td) / "out.pdf"
        src.write_bytes(data)
        kw: dict[str, Any] = {"force_ocr": True} if force else {"skip_text": True}
        # deskew stays OFF: the text layer must live in the ORIGINAL page frame so bboxes are citable as-is.
        ocrmypdf.ocr(src, dst, deskew=False, progress_bar=False, output_type="pdf", jobs=1, **kw)
        return dst.read_bytes()


def _match_conf(w: W, tsv: list[tuple[float, float, float, float, float, str]]) -> float | None:
    best, best_a = None, 0.0
    for x0, t, x1, b, conf, _ in tsv:
        ix = min(w.x1, x1) - max(w.x0, x0)
        iy = min(w.bottom, b) - max(w.top, t)
        if ix > 0 and iy > 0 and ix * iy > best_a:
            best, best_a = conf, ix * iy
    return best


# ----------------------------------------------------------------------------------------------- main
def _words_of(page: Any) -> list[W]:
    out = []
    for w in page.extract_words(extra_attrs=["fontname"], keep_blank_chars=False):
        if not w["text"].strip():
            continue
        out.append(W(w["text"], r2(w["x0"]), r2(w["top"]), r2(w["x1"]), r2(w["bottom"]), r2(w["bottom"] - w["top"]), w["fontname"]))
    return out


def _in_any(w: W, boxes: list[list[float]]) -> bool:
    return any(b[0] - 1 <= w.cx <= b[2] + 1 and b[1] - 1 <= w.cy <= b[3] + 1 for b in boxes)


def parse_pdf(data: bytes, *, ocr_mode: str = "auto", detect_tables: bool = True) -> dict[str, Any]:
    """Return ``{"parsed": ParsedDocument, "degraded": bool, "warnings": [...], "extraction": float}``."""
    warnings: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as probe:
        n_pages = len(probe.pages)
        has_text = [len(p.chars) >= 5 for p in probe.pages]
    need_ocr_pages = [i for i, t in enumerate(has_text) if not t] if ocr_mode != "off" else []
    if ocr_mode == "force":
        need_ocr_pages = list(range(n_pages))
    elif ocr_mode == "off" and not all(has_text):
        warnings.append("OCR disabled by hint but pages without a text layer exist: " +
                        ",".join(str(i + 1) for i, t in enumerate(has_text) if not t))
    missing = [i for i, t in enumerate(has_text) if not t]
    ocr_ran, degraded = False, False
    ocr_pdf = data
    if need_ocr_pages:
        if tesseract_available():
            ocr_pdf = _run_ocrmypdf(data, force=ocr_mode == "force")
            ocr_ran = True
        else:
            degraded = True
            warnings.append(
                "OCR_UNAVAILABLE: tesseract is not on PATH; pages "
                + ",".join(str(i + 1) for i in need_ocr_pages)
                + " have no text layer and returned NO text (extraction confidence below 0.80; "
                  "install tesseract or use the vision fallback)")
    ocr_idx = set(need_ocr_pages) if ocr_ran else set()

    blocks: list[dict[str, Any]] = []
    raw_tables: list[dict[str, Any]] = []
    confs: list[float] = []
    page_h = 841.89
    bcount = 0
    with pdfplumber.open(io.BytesIO(ocr_pdf)) as pdf, tempfile.TemporaryDirectory(prefix="mcp-doc-parser-conf-") as td:
        for i, page in enumerate(pdf.pages):
            page_h = float(page.height)
            is_ocr = i in ocr_idx
            words = _words_of(page)
            if not is_ocr and detect_tables:
                pt = _page_tables(page)
                raw_tables += pt
                words = [w for w in words if not _in_any(w, [t["bbox"] for t in pt])]
            tsv: list[Any] = []
            if is_ocr:
                png = Path(td) / f"p{i + 1}.png"
                _render_png(data, i, png)
                tsv = _tesseract_tsv(png)
                confs += [t[4] for t in tsv]
                for w in words:
                    w.conf = _match_conf(w, tsv)
            theta = _page_angle(page) if is_ocr else 0.0
            lines = group_lines(words, theta, is_ocr)
            med_h = statistics.median([ln.h for ln in lines]) if lines else 0.0
            page_conf = statistics.fmean([t[4] for t in tsv]) if tsv else None
            for para in _merge_lines(lines, is_ocr):
                text = norm(" ".join(ln.text for ln in para))
                if not text:
                    continue
                ws = [w for ln in para for w in ln.words]
                bbox = [r2(min(w.x0 for w in ws)), r2(min(w.top for w in ws)), r2(max(w.x1 for w in ws)),
                        r2(max(w.bottom for w in ws))]
                bcount += 1
                b: dict[str, Any] = {"block_id": f"b{bcount}", "page": i + 1, "bbox": bbox,
                                     "kind": _kind(para[0], text, page_h, bbox, is_ocr, med_h, len(para)), "text": text}
                if is_ocr:
                    cs = [w.conf for w in ws if w.conf is not None]
                    c = statistics.fmean(cs) if cs else page_conf
                    if c is not None:
                        b["ocr_conf"] = round(max(0.0, min(1.0, c)), 4)
                blocks.append(b)
    tables = _build_tables(raw_tables, page_h)
    if degraded:
        method, extraction, mean_conf = "ocr", DEGRADED_EXTRACTION, None
    elif ocr_ran:
        method = "ocr"
        mean_conf = round(statistics.fmean(confs), 4) if confs else 0.0
        extraction = mean_conf if len(ocr_idx) == n_pages else round(min(NATIVE_EXTRACTION, mean_conf), 4)
        if mean_conf < OCR_VISION_THRESHOLD:
            warnings.append(f"LOW_OCR_CONFIDENCE: mean word confidence {mean_conf:.2f} < {OCR_VISION_THRESHOLD:.2f}; "
                            "vision fallback recommended (Wave 3)")
    else:
        method, extraction, mean_conf = "native_text", NATIVE_EXTRACTION, None
    if not blocks and not tables and not degraded:
        warnings.append("EMPTY_TEXT: no text could be extracted from this document")
        extraction = min(extraction, DEGRADED_EXTRACTION)
        degraded = True
    ext: dict[str, Any] = {"method": method}
    if mean_conf is not None:
        ext["mean_ocr_conf"] = mean_conf
    if warnings:
        ext["warnings"] = warnings
    parsed = {"page_count": n_pages, "blocks": blocks, "tables": tables, "extraction": ext}
    return {"parsed": parsed, "degraded": degraded, "warnings": warnings, "extraction": extraction,
            "ocr_pages": sorted(i + 1 for i in ocr_idx), "missing_text_pages": [i + 1 for i in missing]}

