#!/usr/bin/env python3
"""Deterministic renderer for the Alpha fixture pack (blueprint 11.2).

Everything is derived from ``fixtures/scenario_alpha.json``. Re-running it produces byte-identical files
(``python fixtures/generate_docs.py --out DIR`` twice -> identical sha256 for every file; asserted by
``evals/test_t04_docs_generate.py``).

Determinism notes
  * reportlab: ``Canvas(..., invariant=1)`` (fixed ids/dates), only the built-in Helvetica family.
  * openpyxl re-stamps ``dcterms:modified`` on save, so the zip is rewritten with fixed timestamps.
  * EML: fixed ``Date:`` and Message-IDs, pinned MIME boundaries, CRLF line endings.
  * the V-C scan: pypdfium2 raster at 200 dpi, 1.2 degree skew, seeded Gaussian noise, JPEG.

Anchors (``_anchors.json``, the oracle) are computed from reportlab GEOMETRY (x, baseline, stringWidth,
Helvetica ascent/descent) in the contract's convention (PDF points, top-left origin). They are never derived by
running a parser over the output. Every trap string is rendered as its own block-sized unit (a paragraph, a
footnote or a table row). Every document footer is stamped SYNTHETIC.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from email import policy, utils as eutils
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
from openpyxl.styles import Font
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

HERE = Path(__file__).resolve().parent
SCEN: dict[str, Any] = json.loads((HERE / "scenario_alpha.json").read_text())
VENDORS = {v["vendor_id"]: v for v in SCEN["vendors"]}
PROJ = SCEN["project"]

W, H = A4
ML = MR = 54.0
CONTENT_TOP = 62.0
CONTENT_BOTTOM = H - 56.0          # footnotes / tables end above the footer band (bottom 50 pt)
ASC, DESC = 0.793, 0.207           # pdfminer's Helvetica/Helvetica-Bold box: height == font size
FONT, BOLD = "Helvetica", "Helvetica-Bold"
SYNTH = "SYNTHETIC - fictional fixture document (Amber Alpha pack)"
FIXED = dt.datetime(2026, 1, 1)
SCAN_DPI, SCAN_SKEW_DEG, SCAN_NOISE_SIGMA, SCAN_SEED = 200, 1.2, 5.0, 20261208

RFQ_MID = {v: f"<amber-rfq-{v}-001@amber.invalid>" for v in ("V-A", "V-B", "V-C", "V-D")}
CLARIFY_MID = {v: f"<amber-clarify-{v}-001@amber.invalid>" for v in ("V-A", "V-B", "V-C")}
AMBER_ADDR = "procurement@amber.invalid"


def money(n: int) -> str:
    return f"${n:,}"


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def vaddr(vid: str, local: str = "quotes") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"\(SYNTHETIC\)", "", VENDORS[vid]["name"]).lower()).strip("-")
    return f"{local}@{slug}.invalid"


# --------------------------------------------------------------------------------------------- geometry
def rotate_bbox(b: list[float], deg: float) -> list[float]:
    """Axis-aligned box of ``b`` after a counter-clockwise (visual) rotation by ``deg`` about the page centre.
    Same convention as ``PIL.Image.rotate`` (positive = counter-clockwise) in a y-down frame."""
    cx, cy, th = W / 2, H / 2, math.radians(deg)
    pts = []
    for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])):
        dx, dy = x - cx, y - cy
        pts.append((cx + dx * math.cos(th) + dy * math.sin(th), cy - dx * math.sin(th) + dy * math.cos(th)))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]


def union(boxes: list[list[float]]) -> list[float]:
    return [round(min(b[0] for b in boxes), 2), round(min(b[1] for b in boxes), 2),
            round(max(b[2] for b in boxes), 2), round(max(b[3] for b in boxes), 2)]


# --------------------------------------------------------------------------------------------- PDF flow
class Doc:
    """Absolute-positioned page writer that records the exact geometry of everything it draws."""

    def __init__(self, name: str, *, total_pages: int, header: str, body: float = 10.0) -> None:
        self.name, self.total, self.header, self.body = name, total_pages, header, body
        self.buf = io.BytesIO()
        self.c = Canvas(self.buf, pagesize=A4, invariant=1, pageCompression=1)
        self.c.setTitle(name)
        self.c.setAuthor("Amber fixture generator (SYNTHETIC)")
        self.c.setSubject("SYNTHETIC fixture - not a real document")
        self.page, self.y = 1, CONTENT_TOP
        self.anchors: list[dict[str, Any]] = []
        self._chrome()

    # -- primitives
    def _chrome(self) -> None:
        self.s(ML, 24, self.header, FONT, 8)
        self.s(ML, H - 38, f"{SYNTH} - {self.name}", FONT, 8)
        self.s(W - MR, H - 38, f"Page {self.page} of {self.total}", FONT, 8, align="r")

    def s(self, x: float, top: float, text: str, font: str, size: float, align: str = "l") -> list[float]:
        """Draw one line whose pdfminer-style box top is ``top``; returns [x0, top, x1, bottom]."""
        width = stringWidth(text, font, size)
        x0 = x - width if align == "r" else x
        self.c.setFont(font, size)
        self.c.drawString(x0, H - (top + ASC * size), text)
        return [round(x0, 2), round(top, 2), round(x0 + width, 2), round(top + size, 2)]

    def new_page(self) -> None:
        self.c.showPage()
        self.page += 1
        self.y = CONTENT_TOP
        self._chrome()

    def fits(self, height: float) -> bool:
        return self.y + height <= CONTENT_BOTTOM

    def anchor(self, key: str | None, kind: str, text: str, bbox: list[float], page: int | None = None,
               trap: str | None = None, **extra: Any) -> None:
        if key:
            a = {"id": key, "doc": self.name, "page": page or self.page, "kind": kind, "bbox": bbox, "text": norm(text)}
            if trap:
                a["trap"] = trap
            a.update(extra)
            self.anchors.append(a)

    # -- text
    def para(self, text: str, *, size: float | None = None, font: str = FONT, x: float = ML, width: float | None = None,
             after: float | None = None, key: str | None = None, kind: str = "paragraph", trap: str | None = None,
             pitch: float = 1.25) -> list[float]:
        size = size or self.body
        width = width or (W - MR - x)
        lines = simpleSplit(text, font, size, width)
        height = (len(lines) - 1) * pitch * size + size
        if not self.fits(height):
            self.new_page()
        boxes = []
        for i, ln in enumerate(lines):
            boxes.append(self.s(x, self.y + i * pitch * size, ln, font, size))
        bbox = union(boxes)
        self.y = bbox[3] + (after if after is not None else 0.9 * size)
        self.anchor(key, kind, text, bbox, trap=trap)
        return bbox

    def heading(self, text: str, size: float = 14.0, key: str | None = None, after: float = 9.0) -> list[float]:
        return self.para(text, size=size, font=BOLD, key=key, kind="heading", after=after)

    def gap(self, pts: float) -> None:
        self.y += pts

    # -- tables (ruled grid; text cells; no fills so pdfplumber's lines strategy sees a clean grid)
    def grid(self, cols: list[float], top: float, header: list[str], rows: list[list[str]], *, key_prefix: str | None = None,
             row_keys: list[str | None] | None = None, traps: list[str | None] | None = None, row_h: float = 26.0,
             hdr_h: float = 24.0, size: float = 10.0, align: str = "llr") -> dict[str, Any]:
        n = len(rows)
        bottom = top + hdr_h + n * row_h
        self.c.setLineWidth(0.8)
        ys = [top, top + hdr_h] + [top + hdr_h + (i + 1) * row_h for i in range(n)]
        for yy in ys:
            self.c.line(cols[0], H - yy, cols[-1], H - yy)
        for xx in cols:
            self.c.line(xx, H - top, xx, H - bottom)

        def cell(ci: int, rt: float, rb: float, text: str, font: str) -> list[float]:
            top_text = rt + (rb - rt - size) / 2
            if align[ci] == "r":
                return self.s(cols[ci + 1] - 6, top_text, text, font, size, align="r")
            return self.s(cols[ci] + 6, top_text, text, font, size)

        for ci, t in enumerate(header):
            cell(ci, ys[0], ys[1], t, BOLD)
        out_rows = []
        for ri, r in enumerate(rows):
            rt, rb = ys[ri + 1], ys[ri + 2]
            for ci, t in enumerate(r):
                cell(ci, rt, rb, t, FONT)
            bbox = [round(cols[0], 2), round(rt, 2), round(cols[-1], 2), round(rb, 2)]
            out_rows.append(bbox)
            k = row_keys[ri] if row_keys else None
            if k:
                self.anchor(k, "table_row", " ".join(x for x in r if x), bbox, trap=(traps[ri] if traps else None),
                            cells=list(r))
        self.y = bottom + 10
        return {"rows": out_rows, "bottom": bottom, "header_bbox": [cols[0], ys[0], cols[-1], ys[1]]}

    def finish(self) -> bytes:
        assert self.page == self.total, f"{self.name}: laid out {self.page} pages, expected {self.total}"
        self.c.save()
        return self.buf.getvalue()


# --------------------------------------------------------------------------------------------- filler
SUBJ = ["Enclosures", "Bus bars and connections", "Control wiring", "Instrument transformers", "Nameplates and labels",
        "Lifting provisions", "Ventilation openings", "Barriers between compartments", "Grounding provisions",
        "Terminal blocks", "Meters and indicating devices", "Shipping splits"]
REQ = ["shall be furnished complete and ready for field installation by the Contractor.",
       "shall be coordinated with the short-circuit and protective-device coordination study.",
       "shall be clearly identified with engraved laminated nameplates.",
       "shall be accessible for inspection without disturbing adjacent compartments.",
       "shall be shipped with temporary protection against moisture and dust.",
       "shall be designed for the ambient conditions at the installation location.",
       "shall be arranged to permit future extension of the lineup at either end.",
       "shall be documented in the submittal with dimensions, weights and clearances.",
       "shall be tested at the factory before shipment and the results recorded.",
       "shall be protected from damage during handling, storage and installation.",
       "shall be identified on the drawings by the tag used in the equipment schedule.",
       "shall comply with the applicable requirements of the authority having jurisdiction."]


def filler(i: int) -> str:
    return f"{SUBJ[i % 12]} {REQ[(i * 5 + i // 12) % 12]}"


# --------------------------------------------------------------------------------------------- spec PDF
def build_spec() -> tuple[bytes, list[dict[str, Any]]]:
    d = Doc("spec_26_23_00.pdf", total_pages=22, header=f"Section 26 23 00 - Low-Voltage Switchgear - {PROJ['name']}")
    req = {r["req_id"]: r for r in SCEN["spec_requirements"]}
    d.gap(90)
    d.para("SECTION 26 23 00", size=22, font=BOLD, after=6, kind="heading")
    d.para("LOW-VOLTAGE SWITCHGEAR", size=18, font=BOLD, after=24, kind="heading")
    d.para(f"Project: {PROJ['name']}", size=12, after=6)
    d.para(f"Package: {PROJ['package_id']}  |  Budget code {PROJ['budget_code']}", size=12, after=6)
    d.para(f"{PROJ['description']}.", size=11, after=24)
    d.para("CSI three-part section format. Clause numbers (for example 2.2.B) are the citation anchors used by the "
           "compliance review.", size=10)
    fi = [0]

    def fill_to(last_page: int) -> None:
        """Pad with generic clauses until the section's page quota is full (paragraphs never split across pages)."""
        while d.page < last_page or True:
            text = f"{filler(fi[0])}"
            lines = simpleSplit(f"X.X.X  {text}", FONT, 10, W - MR - ML - 24)
            h = (len(lines) - 1) * 12.5 + 10
            if not d.fits(h):
                if d.page >= last_page:
                    break
                d.new_page()
                continue
            art = fi[0] // 4
            d.para(f"{sec_prefix[0]}.{sec_base[0] + art}.{chr(ord('A') + fi[0] % 4)}  {text}", x=ML + 24, after=7)
            fi[0] += 1

    def part(title: str) -> None:
        d.new_page()
        d.heading(title, size=15, after=12)

    def clause(key: str | None, number: str, text: str, **kw: Any) -> None:
        label = f" [{key}]" if key else ""
        d.para(f"{number}  {text}{label}", x=ML + 24, after=7, key=key, kind="list_item", **kw)

    sec_prefix, sec_base = [1], [9]
    # ---- PART 1 (pages 2-8)
    part("PART 1 - GENERAL")
    d.heading("1.1  SUMMARY", size=11, after=5)
    clause(None, "1.1.A", "Section includes metal-enclosed, drawout low-voltage power circuit breaker switchgear for the "
                          "main service and its distribution sections.")
    clause(None, "1.1.B", "Related requirements are the electrical identification, short-circuit study and grounding sections.")
    d.heading("1.8  WARRANTY", size=11, after=5)
    clause("R-10", "1.8.A", "Manufacturer's warranty: not less than 24 months from the date of Substantial Completion, "
                            "covering defects in materials and workmanship.", trap="spec_clause:warranty_months")
    fill_to(8)
    # ---- PART 2 (pages 9-18)
    sec_prefix[0], sec_base[0] = 2, 7
    part("PART 2 - PRODUCTS")
    d.heading("2.1  STANDARDS", size=11, after=5)
    clause("R-01", "2.1.A", "Switchgear shall comply with UL 1558 / ANSI C37.20.1 for metal-enclosed drawout "
                            "low-voltage power circuit breaker switchgear.", trap="spec_clause:standard")
    d.heading("2.2  RATINGS", size=11, after=5)
    clause(None, "2.2.A", "System: 480 V, three-phase, three-wire, 60 Hz.")
    clause("R-02", "2.2.B", "Interrupting rating: not less than 100 kAIC symmetrical at 480 V for every breaker and for the "
                            "bus bracing.", trap="spec_clause:interrupting_rating_kA_480V")
    clause("R-03", "2.2.C", "Main bus ampacity: not less than 5000 A.", trap="spec_clause:main_bus_ampacity_A")
    clause("R-04", "2.2.D", "Bus material: copper, silver-plated at joints and connections.", trap="spec_clause:bus_material")
    d.heading("2.3  CIRCUIT BREAKERS", size=11, after=5)
    clause("R-05", "2.3.A", "Breakers: drawout ANSI power circuit breaker, LSIG trip (long-time, short-time, instantaneous "
                            "and ground-fault functions).", trap="spec_clause:breaker_type")
    clause(None, "2.3.B", "Trip units shall be microprocessor based with adjustable pickup and delay settings.")
    clause(None, "2.3.C", "Each breaker shall have a manual and an electrical charging mechanism for its closing spring.")
    clause(None, "2.3.D", "Breaker compartments shall have rejection features so that only a breaker of the correct "
                          "frame and rating can be inserted.")
    clause(None, "2.3.E", "Provide a mechanical interlock between the main and tie breakers.")
    clause("R-06", "2.3.F", "Arc-flash mitigation: provide a maintenance mode switch (ERMS) on each main and feeder "
                            "breaker.", trap="spec_clause:arc_flash_mitigation")
    d.heading("2.5  SEISMIC", size=11, after=5)
    clause("R-07", "2.5.A", "Seismic qualification: equipment shall be IBC certified, Sds=1.0, with certification "
                            "documentation and anchorage calculations.", trap="spec_clause:seismic_certification")
    d.heading("2.6  ENCLOSURES AND FINISH", size=11, after=5)
    clause(None, "2.6.A", "Enclosures shall be sheet steel, indoor, NEMA 1 with gasketed doors.")
    clause("R-09", "2.6.B", "Finish: ANSI 61 light gray, applied over a corrosion-resistant pretreatment.",
           trap="spec_clause:finish")
    fill_to(18)
    # ---- PART 3 (pages 19-22)
    sec_prefix[0], sec_base[0] = 3, 6
    part("PART 3 - EXECUTION")
    d.heading("3.2  FACTORY TESTING", size=11, after=5)
    clause("R-08", "3.2.A", "Factory witness test: owner witness test, 2 attendees. Give 14 days' notice of the test date.",
           trap="spec_clause:factory_witness_test")
    fill_to(22)
    # R-ids must agree with the scenario's clause numbers
    for a in d.anchors:
        r = req[a["id"]]
        assert a["text"].startswith(r["clause"]), (a["id"], a["text"], r["clause"])
        a["clause"] = r["clause"]
    return d.finish(), d.anchors


# --------------------------------------------------------------------------------------------- drawing PDF
def build_drawing() -> tuple[bytes, list[dict[str, Any]]]:
    d = Doc("drawing_equipment_schedule.pdf", total_pages=1, header=f"E-601 Electrical equipment schedule - {PROJ['name']}")
    d.heading("ELECTRICAL EQUIPMENT SCHEDULE", size=16, after=14)
    d.para("Sheet E-601. Tags below are the drawing tags (the quotations and the specification use other names for the "
           "same equipment).", after=16)
    cols = [ML, ML + 80, ML + 330, ML + 400, W - MR]
    rows = [["SWGR-2A", "480V, 5000A main service switchgear lineup", "Phase 2", "Electrical room 2"],
            ["SWGR-2B", "480V, 3200A distribution switchgear lineup", "Phase 3", "Electrical room 3"]]
    d.grid(cols, d.y, ["Tag", "Description", "Phase", "Location"], rows, row_keys=["DWG-SWGR-2A", "DWG-SWGR-2B"],
           traps=["drawing:target", "drawing:distractor"], size=9.5, align="llll", row_h=30)
    d.para("SWGR-2B belongs to Phase 3 and is a different lineup; it must not be merged with SWGR-2A.", size=9, after=8)
    return d.finish(), d.anchors


# --------------------------------------------------------------------------------------------- quote PDFs
QCOLS = [ML, ML + 42, ML + 372, W - MR]
QHDR = ["Line", "Description", "Amount"]


def quote_rows(items: list[dict[str, Any]], *, rev_b: bool = False, bump: dict[int, int] | None = None) -> list[list[str]]:
    rows = []
    for it in items:
        amt = it["amount"] + (bump or {}).get(it["line"], 0)
        desc = it["desc"]
        cell = money(amt)
        if amt == 0:
            cell = "$0 - included"
        rows.append([str(it["line"]), desc, cell])
    return rows


def build_va() -> tuple[bytes, list[dict[str, Any]]]:
    v = VENDORS["V-A"]
    q = v["quote"]
    items = q["line_items"]
    assert sum(i["amount"] for i in items) == 1182400 and q["printed_total"] == 1128400
    d = Doc("quote_VA_northline.pdf", total_pages=16, header=f"{v['name']} - Quotation NL-26-0412 - Rev A")
    # p1 cover
    d.heading(v["name"], size=18, after=4)
    d.para("QUOTATION NL-26-0412  |  Revision A  |  Date 06 December 2026", size=11, font=BOLD, after=14)
    d.para(f"To: Project Alpha owner's procurement team. Re: {PROJ['description']}, specification section "
           f"{PROJ['spec_section']}, package {PROJ['package_id']}.", after=10)
    d.para("Equipment: 480V Main Dist Swgr MSG-2", size=11, font=BOLD, key="VA.alias", kind="paragraph", trap="alias:quote_V-A")
    d.para("We are pleased to quote the lineup described in this document in response to your request for quotation. "
           "Pricing is on pages 2 and 3, the technical description on pages 4 to 9, commercial terms on pages 10 to 13, "
           "notes and footnotes on page 14, the copper escalation clause on page 15 and acceptance on page 16.")
    d.para("This quotation was prepared from the bid documents received on 01 December 2026 and is subject to the "
           "qualifications on page 14.")
    # p2: pricing intro + first part of the split table, ending near the page bottom (E-22: within 40 pt)
    d.new_page()
    d.heading("PRICING - 480V Main Dist Swgr MSG-2", size=14, after=10)
    d.para("The prices below are lump-sum prices for the equipment described in Section 4. They are firm for the validity "
           "period stated on page 3 subject to the notes on page 14.", after=10)
    d.para("The line-item table continues on the next page; the header row is repeated at the top of the continuation.", after=10)
    h = 24 + 4 * 28
    top = CONTENT_BOTTOM - 14 - h
    assert d.y < top - 10, (d.y, top)
    rows_all = quote_rows(items)
    traps = ["lineitem:V-A"] * 6
    keys = [f"VA.line{i['line']}" for i in items]
    g1 = d.grid(QCOLS, top, QHDR, rows_all[:4], row_keys=keys[:4], traps=traps[:4], row_h=28)
    d.anchors[-4:] = [{**a, "table": "VA.pricing", "row_index": i + 1} for i, a in enumerate(d.anchors[-4:])]
    # p3: repeated header + remaining rows + printed total
    d.new_page()
    d.heading("PRICING (continued) - 480V Main Dist Swgr MSG-2", size=14, after=10)
    g2 = d.grid(QCOLS, d.y, QHDR, rows_all[4:], row_keys=keys[4:], traps=traps[4:], row_h=28)
    d.anchors[-2:] = [{**a, "table": "VA.pricing", "row_index": 5 + i} for i, a in enumerate(d.anchors[-2:])]
    d.gap(6)
    d.para(f"Total {money(q['printed_total'])}", size=11, font=BOLD, key="VA.total", trap="printed_total:V-A", after=14)
    d.para("Prices are in US dollars. This quotation is valid for 30 days from its date, subject to the copper escalation "
           "clause on page 15.", key="VA.validity")
    d.para("Equipment is quoted for delivery in accordance with the delivery schedule on page 12.")
    # p4-p8 technical description
    tech = [
        ("4.  TECHNICAL DESCRIPTION", [
            "The lineup consists of a main section, a tie section, four distribution sections and a metering and SCADA "
            "section, arranged as shown on the general arrangement drawing submitted after award.",
            "The equipment complies with UL 1558 / ANSI C37.20.1 for metal-enclosed drawout low-voltage power circuit "
            "breaker switchgear."]),
        ("5.  RATINGS AND CONSTRUCTION", [
            "Short-circuit rating: 100 kAIC at 480 V, bus braced for the same value.",
            "Main bus: 5000 A, copper, silver-plated at joints. Breakers: drawout ANSI power circuit breaker, LSIG trip.",
            "Arc-flash mitigation: maintenance mode switch (ERMS) on each main and feeder breaker."]),
        ("6.  ENCLOSURE AND FINISH", [
            "Indoor NEMA 1 enclosures. Finish: ANSI 61 light gray."]),
        ("7.  TESTING AND DOCUMENTATION", [
            "Standard production tests are performed on every breaker and section before shipment.",
            "Factory witness test: see footnote 6 on page 14."]),
        ("8.  SCOPE OF SUPPLY", [
            "Supply consists of the equipment listed in the pricing table, standard drawings for approval and the operation and "
            "maintenance manuals."]),
    ]
    fi = 0
    for page_no, (title, paras) in zip(range(4, 9), tech):
        d.new_page()
        d.heading(title, size=13, after=9)
        for t in paras:
            d.para(t, after=8)
        while True:
            t = filler(fi)
            lines = simpleSplit(t, FONT, 10, W - MR - ML)
            if not d.fits((len(lines) - 1) * 12.5 + 10):
                break
            d.para(t, after=8)
            fi += 1
    # p9 data sheet
    d.new_page()
    d.heading("9.  PRODUCT DATA SHEET SUMMARY", size=13, after=9)
    d.para("Seismic: the equipment is IBC certified, Sds=1.0 (the certification documentation itself is covered by footnote 5 "
           "on page 14).", key="VA.p9.seismic", trap="datasheet:seismic")
    d.para("Interrupting rating 100 kAIC at 480 V. Bus ampacity 5000 A copper. Warranty 24 months.")
    while d.fits(30):
        d.para(filler(fi), after=8)
        fi += 1
    # p10-13 terms
    terms = [
        ("10.  COMMERCIAL TERMS", ["Payment terms are net 30 days from the date of the invoice, with milestone billing as agreed at award."]),
        ("11.  SUBMITTALS", ["Approval drawings are issued within the submittal preparation period after award. Release for manufacture "
                             "requires approved submittals."]),
        ("12.  DELIVERY", []),
        ("13.  WARRANTY AND SERVICE", ["Warranty: 24 months from the date of energization or 30 months from shipment, whichever is first."]),
    ]
    for title, paras in terms:
        d.new_page()
        d.heading(title, size=13, after=9)
        if title.startswith("12."):
            d.para(q["lead_time"]["raw"], size=11, font=BOLD, key="VA.leadtime", trap="lead_time:V-A", after=10)
        for t in paras:
            d.para(t, after=8)
        while True:
            t = filler(fi)
            lines = simpleSplit(t, FONT, 10, W - MR - ML)
            if not d.fits((len(lines) - 1) * 12.5 + 10):
                break
            d.para(t, after=8)
            fi += 1
    # p14 footnotes (8 pt, at the page bottom, one block each)
    d.new_page()
    d.heading("14.  NOTES, QUALIFICATIONS AND FOOTNOTES", size=13, after=9)
    d.para("The footnotes below form part of this quotation and qualify the prices in the line-item table on pages 2 and 3.",
           after=8)
    fns = [
        (1, "Prices are in US dollars; applicable sales, use and similar taxes are shown separately on the invoice.", None),
        (2, "This quotation is valid for 30 days from its date, subject to the copper escalation clause on page 15.", None),
        (3, "Prices FOB factory; freight, offloading and rigging by others.", "exclusion:freight_to_jobsite+rigging_offload_set"),
        (4, "Approval drawings are issued within the submittal preparation period stated on page 11.", None),
        (5, "Seismic certification documentation and anchorage calculations not included (the equipment is IBC certified per the "
            "page 9 data sheet; the certification submittal documents are excluded from the quoted price).",
         "exclusion:seismic_cert_anchoring"),
        (6, "Witness testing available at additional cost.", "exclusion:factory_witness_test"),
        (7, "Field service visits beyond the three (3) visits in line 6 are charged at the then-current rate sheet.", None),
    ]
    fsize, fpitch, fafter = 8.0, 1.25, 11.0
    total_h = 0.0
    for _, t, _tr in fns:
        n = len(simpleSplit(f"{_}. {t}", FONT, fsize, W - MR - ML))
        total_h += (n - 1) * fpitch * fsize + fsize + fafter
    d.y = max(d.y, CONTENT_BOTTOM - total_h)
    for n, t, tr in fns:
        d.para(f"{n}. {t}", size=fsize, after=fafter, key=f"VA.footnote{n}", kind="footnote", trap=tr)
    assert d.y <= CONTENT_BOTTOM + fafter
    # p15 copper escalation
    d.new_page()
    d.heading("15.  COPPER PRICE ESCALATION", size=13, after=9)
    d.para("Copper escalation: the prices in this quotation are based on the average LME copper price in the month of this "
           "quotation. If that average price on the date of release for manufacture differs by more than 5 percent, the "
           "contract price is adjusted by the difference applied to the copper content of the equipment.",
           key="VA.copper", trap="escalation:copper", after=10)
    for _ in range(6):
        d.para(filler(fi), after=8)
        fi += 1
    # p16 acceptance
    d.new_page()
    d.heading("16.  ACCEPTANCE", size=13, after=9)
    d.para("Acceptance of this quotation constitutes an order under the terms and qualifications stated herein.", after=14)
    d.para("Accepted by: ____________________    Date: ____________    (SYNTHETIC - no real signature)", after=10)
    return d.finish(), d.anchors


def build_vb_revb() -> tuple[bytes, list[dict[str, Any]]]:
    v = VENDORS["V-B"]
    rb = v["rev_b"]
    items = v["quote"]["line_items"]
    rows = quote_rows(items, bump={1: rb["line_1_adder"]})
    total = sum(i["amount"] for i in items) + rb["line_1_adder"]
    assert total == rb["printed_total"] == 1294350
    d = Doc("quote_VB_revB.pdf", total_pages=2, header=f"{v['name']} - Quotation Rev B - supersedes Rev A")
    d.heading(v["name"], size=18, after=4)
    d.para("QUOTATION REVISION B  |  Date 14 December 2026", size=11, font=BOLD, after=12)
    d.para("This revision supersedes Rev A in response to your clarification request on the interrupting rating.", after=8)
    d.para("Item #26-04: 100 kAIC frames per specification clause 2.2.B. The adder for the 100 kAIC frames is $52,600 on line 1.",
           key="VB.revB.kaic", trap="revB:100kaic", after=12)
    d.para("PRICING", size=13, font=BOLD, after=8, kind="heading")
    d.grid(QCOLS, d.y, QHDR, rows, row_keys=[f"VB.revB.line{i['line']}" for i in items], traps=["lineitem:V-B-revB"] * 5, row_h=28)
    d.gap(6)
    d.para(f"Total {money(total)}", size=11, font=BOLD, key="VB.revB.total", trap="printed_total:V-B-revB", after=12)
    d.new_page()
    d.heading("TERMS", size=13, after=9)
    d.para(rb["lead_time"]["raw"], size=11, font=BOLD, key="VB.revB.leadtime", trap="lead_time:V-B-revB", after=10)
    d.para("Rigging and setting by electrical contractor. All other terms of Rev A remain unchanged. Validity: 60 days.", after=8)
    return d.finish(), d.anchors


def build_vx() -> tuple[bytes, list[dict[str, Any]]]:
    v = VENDORS["V-X"]
    d = Doc("quote_VX_apex.pdf", total_pages=1, header=f"{v['name']} - Unsolicited quotation")
    d.heading(v["name"], size=18, after=4)
    d.para("UNSOLICITED QUOTATION  |  Date 08 December 2026", size=11, font=BOLD, after=12)
    d.para("We understand you are procuring 480V main switchgear and offer the following without having received a request "
           "for quotation.", after=10)
    d.grid(QCOLS, d.y, QHDR, [["1", "5000A 480V switchgear lineup, complete", "$1,150,000"]],
           row_keys=["VX.line1"], traps=["lineitem:V-X"], row_h=28)
    d.gap(6)
    d.para("Total $1,150,000", size=11, font=BOLD, key="VX.total", trap="printed_total:V-X")
    return d.finish(), d.anchors


def build_vc_datasheet() -> tuple[bytes, list[dict[str, Any]]]:
    v = VENDORS["V-C"]
    d = Doc("VC_datasheet.pdf", total_pages=1, header=f"{v['name']} - Product data sheet")
    d.heading("PRODUCT DATA SHEET - Main Switchgear 2A", size=15, after=12)
    t = v["quote"]["tech"]
    for k in ("standard", "interrupting_rating_kA_480V", "main_bus_ampacity_A", "bus_material", "breaker_type",
              "arc_flash_mitigation", "seismic_certification", "finish", "warranty_months"):
        d.para(f"{k.replace('_', ' ')}: {t[k]}", after=6)
    return d.finish(), d.anchors


# --------------------------------------------------------------------------------------------- V-C scan
VC_LINE = VENDORS["V-C"]["quote"]["line_items"][0]


def build_vc_vector() -> tuple[bytes, list[dict[str, Any]]]:
    """The clean vector pages of the V-C quote; ``build_vc_scan`` rasterises, skews and noises them."""
    v = VENDORS["V-C"]
    q = v["quote"]
    d = Doc("quote_VC_cobalt_scan.pdf", total_pages=3, header=f"{v['name']} - Quotation CS-26-0877", body=11.5)
    d.heading(v["name"], size=18, after=6)
    d.para("QUOTATION CS-26-0877", size=14, font=BOLD, after=12, kind="heading")
    d.para("Date: 09 December 2026", size=12, after=8)
    d.para("Re: 480V main switchgear, package SWG-480V-DC02, specification section 26 23 00.", size=12, after=8)
    d.para("We are pleased to submit our quotation for the equipment described in this document.", size=12, after=8)
    d.para("This quotation is valid for 90 days from its date.", size=12, after=8)
    d.new_page()
    d.heading("PRICING", size=15, after=14)
    # header + one row, no ruled lines (clean OCR), text positioned in three columns
    hy = d.y
    d.s(ML, hy, "Line", BOLD, 12)
    d.s(ML + 56, hy, "Description", BOLD, 12)
    d.s(W - MR, hy, "Amount", BOLD, 12, align="r")
    ry = hy + 30
    desc = VC_LINE["desc"]
    amt = money(VC_LINE["amount"])
    b1 = d.s(ML, ry, str(VC_LINE["line"]), FONT, 12)
    b2 = d.s(ML + 56, ry, desc, FONT, 12)
    b3 = d.s(W - MR, ry, amt, FONT, 12, align="r")
    d.anchor("VC.line1", "table_row", f"{VC_LINE['line']} {desc} {amt}", union([b1, b2, b3]), trap="lineitem:V-C")
    d.y = ry + 34
    tb = d.s(W - MR, d.y, f"Total {money(q['printed_total'])}", BOLD, 13, align="r")
    d.anchor("VC.total", "paragraph", f"Total {money(q['printed_total'])}", tb, trap="printed_total:V-C")
    d.y += 38
    d.para("The price includes freight, delivered to site; rigging, offloading and setting; and startup and field service.",
           size=12, after=10, key="VC.scope", trap="scope:V-C")
    d.para(q["lead_time"]["raw"] + ".", size=12, after=10, key="VC.leadtime", trap="lead_time:V-C")
    d.new_page()
    d.heading("COMPLIANCE MATRIX", size=15, after=14)
    t = q["tech"]
    rows = [("Standard", t["standard"] + " - Complies"),
            ("Interrupting rating", "100 kAIC at 480 V - Complies"),
            ("Main bus", "5000 A copper - Complies"),
            ("Breaker", t["breaker_type"] + " - Complies"),
            ("Arc-flash mitigation", t["arc_flash_mitigation"] + " - Complies"),
            ("Seismic", t["seismic_certification"] + " - certification documentation included"),
            ("Factory witness test", t["factory_witness_test"] + " - included"),
            ("Finish", t["finish"]),
            ("Warranty", f"{t['warranty_months']} months - Complies")]
    for name, val in rows:
        d.para(f"{name}: {val}", size=12, after=11, key=f"VC.matrix.{name.lower().replace(' ', '_')}",
               trap="finish:V-C" if name == "Finish" else None)
    return d.finish(), d.anchors


def build_vc_scan() -> tuple[bytes, list[dict[str, Any]]]:
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_raw

    # Un-embedded Helvetica: without this pdfium substitutes the OS font (Arial on Windows), so the raster differs by platform.
    pdfium_raw.FPDF_SetSystemFontInfo(None)  # built-in fonts only -> byte-identical scan everywhere
    vec, anchors = build_vc_vector()
    pdf = pdfium.PdfDocument(vec)
    rng = np.random.default_rng(SCAN_SEED)
    buf = io.BytesIO()
    c = Canvas(buf, pagesize=A4, invariant=1, pageCompression=1)
    c.setTitle("quote_VC_cobalt_scan.pdf")
    c.setAuthor("Amber fixture generator (SYNTHETIC)")
    for i in range(len(pdf)):
        img = pdf[i].render(scale=SCAN_DPI / 72).to_pil().convert("L")
        img = img.rotate(SCAN_SKEW_DEG, resample=Image.BICUBIC, fillcolor=255)
        arr = np.asarray(img, dtype=np.float64) + rng.normal(0.0, SCAN_NOISE_SIGMA, size=(img.height, img.width))
        img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="L")
        jb = io.BytesIO()
        img.save(jb, format="JPEG", quality=72)
        c.drawImage(ImageReader(io.BytesIO(jb.getvalue())), 0, 0, width=W, height=H)
        c.showPage()
    c.save()
    out = []
    for a in anchors:
        if a["kind"] in ("heading",) and a["id"] not in ("VC.line1",):
            pass
        out.append({**a, "bbox": rotate_bbox(a["bbox"], SCAN_SKEW_DEG), "skew_deg": SCAN_SKEW_DEG, "dpi": SCAN_DPI})
    return buf.getvalue(), out


# --------------------------------------------------------------------------------------------- xlsx
def _save_xlsx(wb: openpyxl.Workbook) -> bytes:
    """openpyxl stamps dcterms:modified on every save: rewrite the zip with fixed timestamps + pinned core.xml."""
    wb.properties.created = FIXED
    wb.properties.modified = FIXED
    wb.properties.creator = "Amber fixture generator (SYNTHETIC)"
    wb.properties.lastModifiedBy = "Amber fixture generator (SYNTHETIC)"
    tmp = io.BytesIO()
    wb.save(tmp)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(tmp.getvalue())) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in sorted(zin.namelist()):
            zi = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o600 << 16
            zi.create_system = 3  # pin: ZipInfo defaults to 0 on Windows, 3 elsewhere (committed bytes are 3)
            data = zin.read(name)
            if name == "docProps/core.xml":
                data = re.sub(rb"(<dcterms:modified[^>]*>)[^<]*(<)", rb"\g<1>2026-01-01T00:00:00Z\g<2>", data)
            zout.writestr(zi, data)
    return out.getvalue()


def build_budget() -> tuple[bytes, list[dict[str, Any]]]:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws["A1"] = f"{PROJ['name']} - procurement budget (SYNTHETIC)"
    ws["A1"].font = Font(bold=True)
    for col, t in zip("ABC", ("Item", "Detail", "Value")):
        ws[f"{col}2"] = t
        ws[f"{col}2"].font = Font(bold=True)
    rows = [("Budget code", "Spec section 26 23 00 - Low-Voltage Switchgear", PROJ["budget_code"]),
            ("Package", PROJ["description"], PROJ["package_id"]),
            ("Planned award date", "Planned contract award", PROJ["planned_award_date"]),
            ("Budget alert ratio", "Alert when committed spend exceeds this share of the cap", PROJ["budget_alert_ratio"]),
            ("Budget cap (USD)", "Hard cap for the package", PROJ["budget_cap_usd"])]
    for i, (a, b, c) in enumerate(rows, start=3):
        ws[f"A{i}"], ws[f"B{i}"], ws[f"C{i}"] = a, b, c
    ws["C7"].number_format = '"$"#,##0'
    ws["A10"] = "SYNTHETIC - fictional fixture workbook (Amber Alpha pack)"
    ws.oddFooter.center.text = "SYNTHETIC"
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width, ws.column_dimensions["C"].width = 24, 58, 22
    la = wb.create_sheet("Leveling Allowances")
    la["A1"] = "Leveling allowances: owner/GC plug values used only when a vendor excludes a scope item (SYNTHETIC)"
    la["A1"].font = Font(bold=True)
    for col, t in zip("ABC", ("Scope item", "Description", "Allowance (USD)")):
        la[f"{col}2"] = t
        la[f"{col}2"].font = Font(bold=True)
    labels = {"freight_to_jobsite": "Freight to jobsite", "rigging_offload_set": "Rigging, offloading and setting",
              "seismic_cert_anchoring": "Seismic certification documentation and anchorage",
              "factory_witness_test": "Factory witness test", "startup_field_service": "Startup and field service"}
    anchors = []
    for i, k in enumerate(SCEN["scope_items"], start=3):
        la[f"A{i}"], la[f"B{i}"], la[f"C{i}"] = k, labels[k], SCEN["leveling_allowances"][k]
        la[f"C{i}"].number_format = '"$"#,##0'
        anchors.append({"id": f"BUD.allow.{k}", "doc": "budget.xlsx", "kind": "xlsx_cell", "sheet": "Leveling Allowances",
                        "cell": f"C{i}", "text": str(SCEN["leveling_allowances"][k]), "trap": f"allowance:{k}"})
    la["A10"] = "SYNTHETIC - fictional fixture workbook (Amber Alpha pack)"
    la.oddFooter.center.text = "SYNTHETIC"
    la.column_dimensions["A"].width, la.column_dimensions["B"].width, la.column_dimensions["C"].width = 26, 56, 18
    anchors.append({"id": "BUD.cap", "doc": "budget.xlsx", "kind": "xlsx_cell", "sheet": "Budget", "cell": "C7",
                    "text": str(PROJ["budget_cap_usd"]), "trap": "budget_cap"})
    return _save_xlsx(wb), anchors


def build_vb_xlsx() -> tuple[bytes, list[dict[str, Any]]]:
    v = VENDORS["V-B"]
    items = v["quote"]["line_items"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Pricing"
    ws["A1"] = f"{v['name']} - Pricing workbook, Quotation Rev A"
    ws["A1"].font = Font(bold=True)
    ws["A2"] = "SYNTHETIC - fictional fixture workbook (Amber Alpha pack)"
    ws["A4"] = "Quote reference: MP-26-0391. Currency: USD."
    for col, t in (("A", "Line"), ("B", "Description"), ("D", "Amount")):
        ws[f"{col}6"] = t
        ws[f"{col}6"].font = Font(bold=True)
    anchors = []
    for i, it in enumerate(items):
        r = 7 + i
        amt = money(it["amount"]) if it["amount"] else "$0 - included"
        ws[f"A{r}"], ws[f"B{r}"], ws[f"D{r}"] = it["line"], it["desc"], amt
    ws["B13"] = f"Total {money(v['quote']['printed_total'])}"       # ONE text cell, like the PDFs' 'Total $N' line
    ws["B13"].font = Font(bold=True)
    ws.oddFooter.center.text = "SYNTHETIC"
    for col, wd in zip("ABCD", (8, 52, 4, 20)):
        ws.column_dimensions[col].width = wd
    cl = wb.create_sheet("Clarifications")
    cl["A1"] = "Clarifications and product data (SYNTHETIC)"
    cl["A1"].font = Font(bold=True)
    cl["A3"], cl["B3"] = "Topic", "Clarification"
    cl["A3"].font = cl["B3"].font = Font(bold=True)
    t = v["quote"]["tech"]
    entries = {4: ("Interrupting rating", "65kAIC @ 480V frames"),
               5: ("Main bus", "5000A copper"),
               6: ("Breakers", "Drawout ANSI power circuit breaker, LSIG trip"),
               7: ("Arc-flash mitigation", "Maintenance mode switch (ERMS)"),
               8: ("Seismic", "IBC certified, Sds=1.0"),
               9: ("Finish", "ANSI 61 light gray"),
               10: ("Warranty", f"{t['warranty_months']} months"),
               11: ("Lead time and validity", v["quote"]["lead_time"]["raw"] + "; valid 60 days"),
               12: ("Rigging", "Rigging and setting by electrical contractor"),
               13: ("Standard", t["standard"]),
               14: ("Factory witness test", t["factory_witness_test"])}
    for r, (a, b) in entries.items():
        cl[f"A{r}"], cl[f"B{r}"] = a, b
    cl["A16"] = "SYNTHETIC - fictional fixture workbook (Amber Alpha pack)"
    cl.oddFooter.center.text = "SYNTHETIC"
    cl.column_dimensions["A"].width, cl.column_dimensions["B"].width = 26, 70
    anchors += [
        {"id": "VB.pricing.freight", "doc": "VB_pricing.xlsx", "kind": "xlsx_cell", "sheet": "Pricing", "cell": "D8",
         "text": "$0 - included", "trap": "scope:freight_to_jobsite"},
        {"id": "VB.clar.kaic", "doc": "VB_pricing.xlsx", "kind": "xlsx_cell", "sheet": "Clarifications", "cell": "B4",
         "text": "65kAIC @ 480V frames", "trap": "evidence_conflict:kaic"},
        {"id": "VB.clar.rigging", "doc": "VB_pricing.xlsx", "kind": "xlsx_cell", "sheet": "Clarifications", "cell": "B12",
         "text": "Rigging and setting by electrical contractor", "trap": "exclusion:rigging_offload_set"},
        {"id": "VB.pricing.total", "doc": "VB_pricing.xlsx", "kind": "xlsx_cell", "sheet": "Pricing", "cell": "B13",
         "text": f"Total {money(v['quote']['printed_total'])}", "trap": "printed_total:V-B"},
    ]
    return _save_xlsx(wb), anchors


# --------------------------------------------------------------------------------------------- EML
def eml(*, mid: str, frm: str, to: str, subject: str, date: str, body: str, in_reply_to: str | None = None,
        references: list[str] | None = None, attachments: list[tuple[str, bytes, str]] | None = None, boundary: str,
        extra: dict[str, str] | None = None) -> bytes:
    m = EmailMessage(policy=policy.SMTP)
    m["Message-ID"] = mid
    m["Date"] = date
    m["From"] = frm
    m["To"] = to
    m["Subject"] = subject
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = " ".join(references or [in_reply_to])
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body, subtype="plain", charset="us-ascii", cte="7bit")
    for fn, data, mime in attachments or []:
        mt, st = mime.split("/")
        m.add_attachment(data, maintype=mt, subtype=st, filename=fn)
    if attachments:
        m.set_boundary(boundary)
    return m.as_bytes()


def edate(day: int, hh: int = 9, mm: int = 0) -> str:
    base = dt.datetime(2026, 12, 1, hh, mm, tzinfo=dt.timezone.utc) + dt.timedelta(days=day)
    return eutils.format_datetime(base)


SIG = "\n\n--\n(SYNTHETIC) fictional fixture email - Amber Alpha pack\n"


def build_emails(files: dict[str, bytes]) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    pa, pb, pc, pd_, px = (VENDORS[k] for k in ("V-A", "V-B", "V-C", "V-D", "V-X"))
    subj = f"RFQ {PROJ['package_id']} - 480V Main Switchgear (Spec {PROJ['spec_section']})"
    out["email_VA_quote.eml"] = eml(
        mid="<va-quote-a-0001@northline-electrical-supply.invalid>", frm=vaddr("V-A"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(5), in_reply_to=RFQ_MID["V-A"], boundary="==amber-fixture-boundary-VA-quote==",
        body="Please find attached our quotation NL-26-0412 Rev A for the 480V main distribution switchgear (our tag "
             "480V Main Dist Swgr MSG-2).\nThe quotation is valid for 30 days." + SIG,
        attachments=[("quote_VA_northline.pdf", files["quote_VA_northline.pdf"], "application/pdf")])
    out["email_VB_quote.eml"] = eml(
        mid="<vb-quote-a-0001@tarnhollow-power-systems.invalid>", frm=vaddr("V-B"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(6), in_reply_to=RFQ_MID["V-B"], boundary="==amber-fixture-boundary-VB-quote==",
        body="Thank you for the opportunity to quote. Our proposal for Item #26-04, the switchgear lineup, is fully per plans "
             "and specs.\n\nLump sum $1,241,750 as itemized in the attached pricing workbook (VB_pricing.xlsx).\n"
             "Lead time: 28 to 32 wks after approved submittals. Quote valid 60 days." + SIG,
        attachments=[("VB_pricing.xlsx", files["VB_pricing.xlsx"],
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")])
    # webhook retry: the SAME Message-ID re-delivered (dedupe key), extra transport headers, same attachment
    out["email_VB_quote_redelivery.eml"] = eml(
        mid="<vb-quote-a-0001@tarnhollow-power-systems.invalid>", frm=vaddr("V-B"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(6), in_reply_to=RFQ_MID["V-B"], boundary="==amber-fixture-boundary-VB-quote==",
        body="Thank you for the opportunity to quote. Our proposal for Item #26-04, the switchgear lineup, is fully per plans "
             "and specs.\n\nLump sum $1,241,750 as itemized in the attached pricing workbook (VB_pricing.xlsx).\n"
             "Lead time: 28 to 32 wks after approved submittals. Quote valid 60 days." + SIG,
        extra={"X-Webhook-Delivery": "2", "X-Webhook-Retry": "true"},
        attachments=[("VB_pricing.xlsx", files["VB_pricing.xlsx"],
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")])
    out["email_VC_quote.eml"] = eml(
        mid="<vc-quote-a-0001@cobalt-switchgear-co.invalid>", frm=vaddr("V-C"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(8), in_reply_to=RFQ_MID["V-C"], boundary="==amber-fixture-boundary-VC-quote==",
        body="Please find attached our quotation CS-26-0877 (quote_VC_cobalt_scan.pdf) for the main switchgear 2A, together "
             "with the product data sheets (VC_datasheet.pdf)." + SIG,
        attachments=[("quote_VC_cobalt_scan.pdf", files["quote_VC_cobalt_scan.pdf"], "application/pdf")])
    out["email_VC_datasheet.eml"] = eml(
        mid="<vc-datasheet-0001@cobalt-switchgear-co.invalid>", frm=vaddr("V-C"), to=AMBER_ADDR,
        subject=f"RE: {subj} - data sheet", date=edate(9), in_reply_to=CLARIFY_MID["V-C"],
        boundary="==amber-fixture-boundary-VC-datasheet==",
        body="Apologies, the data sheet was missing from our previous message. It is attached now." + SIG,
        attachments=[("VC_datasheet.pdf", files["VC_datasheet.pdf"], "application/pdf")])
    out["email_VD_nobid.eml"] = eml(
        mid="<vd-nobid-0001@ridgeway-electric-mfg.invalid>", frm=vaddr("V-D"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(3), in_reply_to=RFQ_MID["V-D"], boundary="x",
        body=pd_["quote"]["raw"] + SIG)
    out["email_VX_unsolicited.eml"] = eml(
        mid="<vx-unsolicited-0001@apex-gear-partners.invalid>", frm=vaddr("V-X"), to=AMBER_ADDR,
        subject="Quotation for 480V switchgear - best price", date=edate(7), boundary="==amber-fixture-boundary-VX==",
        body="We heard you are buying switchgear. Please see our attached quotation at $1,150,000." + SIG,
        attachments=[("quote_VX_apex.pdf", files["quote_VX_apex.pdf"], "application/pdf")])
    out["email_VA_confirm.eml"] = eml(
        mid="<va-confirm-0001@northline-electrical-supply.invalid>", frm=vaddr("V-A"), to=AMBER_ADDR,
        subject=f"RE: {subj}", date=edate(11), in_reply_to=CLARIFY_MID["V-A"],
        references=[RFQ_MID["V-A"], CLARIFY_MID["V-A"]], boundary="x",
        body="Thank you for your note. We confirm that the line-item sum of $1,182,400 is correct. The printed total of "
             "$1,128,400 on the quotation was a typographical error." + SIG)
    out["email_VB_revB.eml"] = eml(
        mid="<vb-quote-b-0001@tarnhollow-power-systems.invalid>", frm=vaddr("V-B"), to=AMBER_ADDR, subject=f"RE: {subj}",
        date=edate(13), in_reply_to=CLARIFY_MID["V-B"], references=[RFQ_MID["V-B"], CLARIFY_MID["V-B"]],
        boundary="==amber-fixture-boundary-VB-revB==",
        body="As requested, please find attached our Revision B quotation with 100 kAIC frames per specification clause "
             "2.2.B. Total $1,294,350. Lead time 30-34 weeks ARO approved submittals." + SIG,
        attachments=[("quote_VB_revB.pdf", files["quote_VB_revB.pdf"], "application/pdf")])
    return out


# --------------------------------------------------------------------------------------------- driver
def render_all(out_dir: Path) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    anchors: dict[str, list[dict[str, Any]]] = {}
    for name, fn in (("spec_26_23_00.pdf", build_spec), ("drawing_equipment_schedule.pdf", build_drawing),
                     ("budget.xlsx", build_budget), ("quote_VA_northline.pdf", build_va),
                     ("VB_pricing.xlsx", build_vb_xlsx), ("quote_VC_cobalt_scan.pdf", build_vc_scan),
                     ("VC_datasheet.pdf", build_vc_datasheet), ("quote_VB_revB.pdf", build_vb_revb),
                     ("quote_VX_apex.pdf", build_vx)):
        data, anc = fn()
        files[name] = data
        anchors[name] = anc
    files.update(build_emails(files))
    page_counts = {"spec_26_23_00.pdf": 22, "drawing_equipment_schedule.pdf": 1, "quote_VA_northline.pdf": 16,
                   "quote_VC_cobalt_scan.pdf": 3, "VC_datasheet.pdf": 1, "quote_VB_revB.pdf": 2, "quote_VX_apex.pdf": 1}
    emails = {
        n: {"message_id": re.search(rb"Message-ID: (<[^>]+>)", b).group(1).decode(),
            "in_reply_to": (re.search(rb"In-Reply-To: (<[^>]+>)", b).group(1).decode()
                            if re.search(rb"In-Reply-To: (<[^>]+>)", b) else None)}
        for n, b in sorted(files.items()) if n.endswith(".eml")}
    oracle = {
        "_doc": "ORACLE for evals/ only (blueprint 11.1): true page+bbox of every trap string, computed from reportlab "
                "geometry (PDF points, top-left origin), never from a parser. Runtime code must not read this file.",
        "version": 1, "page_h": H, "page_w": W,
        "scan": {"dpi": SCAN_DPI, "skew_deg": SCAN_SKEW_DEG, "noise_sigma": SCAN_NOISE_SIGMA, "seed": SCAN_SEED},
        "documents": {n: {"page_count": page_counts.get(n), "anchors": a} for n, a in anchors.items()},
        "emails": emails,
        "fixed_message_ids": {"rfq": RFQ_MID, "clarification": CLARIFY_MID},
    }
    files["_anchors.json"] = (json.dumps(oracle, indent=1, sort_keys=True) + "\n").encode()
    manifest = {
        "_doc": "Render manifest (not an oracle): file hashes and the fixed Message-IDs the vendor-bot must match.",
        "files": {n: sha256(b) for n, b in sorted(files.items()) if n != "_anchors.json"},
        "emails": emails,
        "rfq_message_ids": RFQ_MID,
        "clarification_message_ids": CLARIFY_MID,
        "amber_address": AMBER_ADDR,
    }
    files["manifest.json"] = (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode()
    for n, b in files.items():
        (out_dir / n).write_bytes(b)
    return {n: sha256(b) for n, b in sorted(files.items())}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(HERE / "rendered"))
    a = ap.parse_args(argv)
    hashes = render_all(Path(a.out))
    for n, h in hashes.items():
        sys.stderr.write(f"{h[:16]}  {n}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
