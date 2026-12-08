"""Hand-made ``ParsedDocument`` fixtures rendered from ``fixtures/scenario_alpha.json`` (test support, like
``amber_schemas.testing``; no runtime code imports this).

The scenario's *answers* (``scope.status``, ``tech`` dicts, leveled totals) are never copied through: every fixture
is TEXT, table rows and spreadsheet cells only, in three shapes the real parser can produce:

* ``table``  - a stitched ``Line | Description | Amount`` table (V-A, two pages, header NOT repeated in rows);
* ``text``   - one ``<n> <description> $<amount>`` text line per item (V-C scan, with ``ocr_conf``);
* ``xlsx``   - ``Sheet!A1`` cells (V-B pricing workbook);
* ``both``   - table AND text lines (what the real documents contain), to prove nothing is double counted.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.proc import kill_tree, terminate_tree

from amber_specialist_common.blobio import put_json


def repo_root() -> Path:
    env = os.environ.get("AMBER_REPO_ROOT")
    for base in ([Path(env)] if env else []) + list(Path(__file__).resolve().parents) + [Path.cwd()]:
        if (base / "fixtures" / "scenario_alpha.json").is_file():
            return base
    raise FileNotFoundError("fixtures/scenario_alpha.json not found (set AMBER_REPO_ROOT)")


def scenario() -> dict[str, Any]:
    return json.loads((repo_root() / "fixtures" / "scenario_alpha.json").read_text())


def fake_artifact_id(name: str) -> str:
    return "sha256:" + hashlib.sha256(f"handmade-source:{name}".encode()).hexdigest()


def usd(n: int) -> str:
    return f"${n:,}"


class Doc:
    """Tiny ParsedDocument builder with stable block ids and bboxes."""

    def __init__(self, name: str, method: str = "native_text", pages: int = 1, ocr: float | None = None) -> None:
        self.name, self.method, self.pages, self.ocr = name, method, pages, ocr
        self.blocks: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []
        self.sheets: list[dict[str, Any]] = []
        self._y: dict[int, float] = {}

    def block(self, page: int, text: str, kind: str = "paragraph") -> Doc:
        y = self._y.get(page, 72.0)
        self._y[page] = y + 18.0
        b: dict[str, Any] = {"block_id": f"b{len(self.blocks)}", "page": page, "bbox": [72.0, y, 540.0, y + 14.0],
                             "kind": kind, "text": text}
        if self.ocr is not None:
            b["ocr_conf"] = self.ocr
        self.blocks.append(b)
        return self

    def table(self, table_id: str, columns: list[str], rows: list[tuple[int, dict[str, str]]], stitched: bool = False) -> Doc:
        out = []
        for i, (page, cells) in enumerate(rows, start=1):
            y = self._y.get(page, 72.0)
            self._y[page] = y + 18.0
            out.append({"row_index": i, "page": page, "bbox": [72.0, y, 540.0, y + 14.0], "cells": cells})
        t: dict[str, Any] = {"table_id": table_id, "pages": sorted({p for p, _ in rows}), "columns": columns, "rows": out}
        if stitched:
            t["stitched"] = True
        self.tables.append(t)
        return self

    def sheet(self, name: str, cells: dict[str, Any]) -> Doc:
        self.sheets.append({"name": name, "cells": cells})
        return self

    def build(self) -> dict[str, Any]:
        ex: dict[str, Any] = {"method": self.method}
        if self.ocr is not None:
            ex["mean_ocr_conf"] = self.ocr
        d: dict[str, Any] = {"artifact_id": fake_artifact_id(self.name), "page_count": self.pages, "blocks": self.blocks,
                             "tables": self.tables, "extraction": ex}
        if self.sheets:
            d["sheets"] = self.sheets
        return d


def put_doc(store: BlobStore, doc: dict[str, Any]) -> str:
    return put_json(store, doc)


def _tech_lines(tech: dict[str, Any], skip: set[str] = frozenset()) -> list[str]:
    """Render typed answers as the sentences a data sheet prints (never the typed dict itself)."""
    out = []
    for p, v in tech.items():
        if p in skip:
            continue
        if p == "standard":
            out.append(f"Standard: {v}")
        elif p == "interrupting_rating_kA_480V":
            out.append(f"Interrupting rating: {v} kAIC @ 480V")
        elif p == "main_bus_ampacity_A":
            out.append(f"Main bus: {v} A")
        elif p == "bus_material":
            out.append(f"Bus material: {v}")
        elif p == "breaker_type":
            out.append(f"Breaker type: {v}")
        elif p == "arc_flash_mitigation":
            out.append(f"Arc flash mitigation: {v}")
        elif p == "seismic_certification":
            out.append(f"Seismic certification: {v}")
        elif p == "factory_witness_test":
            out.append(f"Factory witness test: {v}")
        elif p == "finish":
            out.append(f"Finish: {v}")
        elif p == "warranty_months":
            out.append(f"Warranty: {v} months")
    return out


def _line_blocks(d: Doc, page: int, items: list[dict[str, Any]], shape: str, total: int, page2: int | None = None) -> None:
    rows = [(page if (page2 is None or i < 4) else page2,
             {"Line": str(li["line"]), "Description": li["desc"], "Amount": usd(li["amount"])})
            for i, li in enumerate(items)]
    if shape in ("table", "both"):
        d.table("t1", ["Line", "Description", "Amount"], rows, stitched=page2 is not None)
    if shape in ("text", "both"):
        for (pg, c) in rows:
            d.block(pg, f"{c['Line']} {c['Description']} {c['Amount']}")
    d.block(page2 or page, f"Total {usd(total)}")


# ----------------------------------------------------------------------------------------------------- vendors
def va_quote(sc: dict[str, Any] | None = None, shape: str = "table") -> dict[str, Any]:
    sc = sc or scenario()
    v = next(x for x in sc["vendors"] if x["vendor_id"] == "V-A")
    q = v["quote"]
    d = Doc("quote_VA_northline", pages=16)
    d.block(1, "Northline Electrical Supply (SYNTHETIC) - Quotation Rev A", "heading")
    d.block(1, f"Equipment: {next(a['alias'] for a in sc['entity_aliases']['EQ:SWG-480V-DC02'] if a['source_system'] == 'quote:V-A')}")
    _line_blocks(d, 2, q["line_items"], shape, q["printed_total"], page2=3)
    d.block(4, f"Lead time: {q['lead_time']['raw']}")
    d.block(9, "Product data sheet", "heading")
    for line in _tech_lines(q["tech"], skip={"factory_witness_test"}):
        d.block(9, line)
    d.block(14, "Prices FOB factory; freight, offloading and rigging by others", "footnote")
    d.block(14, "Seismic certification documentation and anchorage calculations not included", "footnote")
    d.block(14, "Witness testing available at additional cost", "footnote")
    d.block(15, f"Validity: {q['validity']}")
    return d.build()


def vb_email(sc: dict[str, Any] | None = None, rev: str = "A") -> dict[str, Any]:
    sc = sc or scenario()
    v = next(x for x in sc["vendors"] if x["vendor_id"] == "V-B")
    lt = v["quote"]["lead_time"] if rev == "A" else v["rev_b"]["lead_time"]
    d = Doc(f"email_VB_quote_rev{rev}", method="email_mime")
    d.block(1, f"Subject: RE: RFQ SWG-480V-DC02 - Tarnhollow quotation Rev {rev}", "header")
    d.block(1, "Equipment: Item #26-04")
    d.block(1, "Please find our quotation attached. The offered switchgear is fully per plans and specs.")
    d.block(1, f"Delivery: {lt['raw']}")
    return d.build()


def vb_email_parsed(sc: dict[str, Any] | None = None, rev: str = "A") -> dict[str, Any]:
    """The same cover email as ``vb_email`` but in the ``ParsedEmail`` contract (what ``parse_email`` returns)."""
    doc = vb_email(sc, rev)
    off, blocks = 0, []
    for i, b in enumerate(doc["blocks"]):
        blocks.append({"block_id": f"e{i}", "char_start": off, "char_end": off + len(b["text"]), "text": b["text"]})
        off += len(b["text"]) + 1
    return {"message_id": f"<vb-quote-rev{rev}@tarnhollow.example.invalid>", "in_reply_to": None, "thread_id": "thr-vb-rfq",
            "from_addr": "quotes@tarnhollow.example.invalid", "to_addrs": ["procurement@owner.example.invalid"],
            "subject": f"RE: RFQ SWG-480V-DC02 - Tarnhollow quotation Rev {rev}", "date": "2026-12-07T09:00:00Z", "body_blocks": blocks,
            "attachments": [], "referenced_but_missing_attachments": []}


def vb_pricing(sc: dict[str, Any] | None = None, rev: str = "A", shape: str = "xlsx") -> dict[str, Any]:
    sc = sc or scenario()
    v = next(x for x in sc["vendors"] if x["vendor_id"] == "V-B")
    q = v["quote"]
    items = [dict(li) for li in q["line_items"]]
    total = q["printed_total"]
    tech = dict(q["tech"])
    lt = q["lead_time"]
    if rev == "B":
        items[0]["amount"] += v["rev_b"]["line_1_adder"]
        total = v["rev_b"]["printed_total"]
        tech.update(v["rev_b"]["tech_overrides"])
        lt = v["rev_b"]["lead_time"]
    d = Doc(f"VB_pricing_rev{rev}", method="xlsx" if shape == "xlsx" else "native_text", pages=2)
    if shape == "xlsx":
        # Pricing!A6:D6 header, rows 7.., amounts in column D (numbers or "$0 - included" strings)
        cells: dict[str, Any] = {"A1": f"Tarnhollow Power Systems (SYNTHETIC) - Pricing Rev {rev}",
                                 "A6": "Line", "B6": "Description", "C6": "Notes", "D6": "Amount (USD)"}
        for i, li in enumerate(items):
            r = 7 + i
            cells[f"A{r}"] = li["line"]
            cells[f"B{r}"] = li["desc"]
            cells[f"D{r}"] = li["amount"] if li["amount"] else "$0 - included"
            if li.get("note"):
                cells[f"C{r}"] = li["note"]
        cells[f"B{7 + len(items)}"] = "Total"
        cells[f"D{7 + len(items)}"] = total
        d.sheet("Pricing", cells)
        # Clarifications: label in column A, value in column B; the 65 kA lives ONLY here (B4)
        cl: dict[str, Any] = {"A1": "Clarifications and product data", "A4": "Interrupting rating",
                              "B4": f"{tech['interrupting_rating_kA_480V']}kAIC @ 480V frames",
                              "A12": "Rigging", "B12": "Rigging and setting by electrical contractor"}
        row = 20
        for p, label, txt in [("standard", "Standard", tech["standard"]), ("main_bus_ampacity_A", "Main bus", f"{tech['main_bus_ampacity_A']} A"),
                              ("bus_material", "Bus material", tech["bus_material"]), ("breaker_type", "Breaker type", tech["breaker_type"]),
                              ("arc_flash_mitigation", "Arc flash mitigation", tech["arc_flash_mitigation"]),
                              ("seismic_certification", "Seismic certification", tech["seismic_certification"]),
                              ("factory_witness_test", "Factory witness test", tech["factory_witness_test"]),
                              ("finish", "Finish", tech["finish"]), ("warranty_months", "Warranty", f"{tech['warranty_months']} months")]:
            cl[f"A{row}"], cl[f"B{row}"] = label, txt
            row += 1
        d.sheet("Clarifications", cl)
    else:  # Rev B arrives as a PDF: text-line shape
        d.block(1, f"Tarnhollow Power Systems (SYNTHETIC) - Quotation Rev {rev}", "heading")
        d.block(1, "Equipment: Item #26-04")
        _line_blocks(d, 1, items, shape, total)
        d.block(1, f"Lead time: {lt['raw']}")
        d.block(2, "Clarifications: Rigging and setting by electrical contractor")
        d.block(2, f"Interrupting rating: {tech['interrupting_rating_kA_480V']} kAIC @ 480V frames")
        for line in _tech_lines(tech, skip={"interrupting_rating_kA_480V"}):
            d.block(2, line)
    return d.build()


def vc_scan(sc: dict[str, Any] | None = None, shape: str = "text") -> dict[str, Any]:
    sc = sc or scenario()
    v = next(x for x in sc["vendors"] if x["vendor_id"] == "V-C")
    q = v["quote"]
    d = Doc("quote_VC_cobalt_scan", method="ocr", pages=3, ocr=0.93)
    d.block(1, "Cobalt Switchgear Co. (SYNTHETIC) - Quotation", "heading")
    d.block(1, f"Equipment: {next(a['alias'] for a in sc['entity_aliases']['EQ:SWG-480V-DC02'] if a['source_system'] == 'quote:V-C')}")
    _line_blocks(d, 2, q["line_items"], shape, q["printed_total"])
    d.block(2, "Price is delivered to site and set in place, with startup and field service included.")
    d.block(2, f"Lead time: {q['lead_time']['raw']}")
    d.block(3, "Compliance matrix", "heading")
    for line in _tech_lines(q["tech"]):
        d.block(3, line)
    d.block(3, "Seismic certification and factory witness testing are included in the quoted price.")
    return d.build()


def vx_quote(sc: dict[str, Any] | None = None) -> dict[str, Any]:
    d = Doc("quote_VX_apex_unsolicited", pages=2)
    d.block(1, "Apex Gear Partners (SYNTHETIC) - Unsolicited quotation", "heading")
    d.block(1, "Equipment: Switchgear lineup")
    d.block(1, "1 Switchgear lineup, complete $1,150,000")
    d.block(1, "Total $1,150,000")
    d.block(1, "Lead time: 30-34 weeks ARO")
    return d.build()


def vd_nobid(sc: dict[str, Any] | None = None) -> dict[str, Any]:
    sc = sc or scenario()
    v = next(x for x in sc["vendors"] if x["vendor_id"] == "V-D")
    d = Doc("email_VD_nobid", method="email_mime")
    d.block(1, v["quote"]["raw"])
    return d.build()


def budget_workbook(sc: dict[str, Any] | None = None, labels: str = "keys") -> dict[str, Any]:
    """``Leveling Allowances!C3:C7`` (amount in column C). ``labels='keys'`` puts the scope-item key in A;
    ``labels='words'`` only a human description in B (the resolver must still match)."""
    sc = sc or scenario()
    d = Doc("budget_xlsx", method="xlsx", pages=1)
    d.sheet("Budget", {"B7": "Package budget cap", "C7": sc["project"]["budget_cap_usd"]})
    cells: dict[str, Any] = {"A1": "Leveling Allowances (owner/GC estimating plug values)", "A2": "Scope item",
                             "B2": "Description", "C2": "Allowance (USD)"}
    for i, (k, amt) in enumerate((k, v) for k, v in sc["leveling_allowances"].items() if not k.startswith("_")):
        r = 3 + i
        if labels == "keys":
            cells[f"A{r}"] = k
        cells[f"B{r}"] = k.replace("_", " ").capitalize()
        cells[f"C{r}"] = amt
    d.sheet("Leveling Allowances", cells)
    return d.build()


REQ_LABEL = {"standard": "Standard", "interrupting_rating_kA_480V": "Interrupting rating", "main_bus_ampacity_A": "Main bus",
             "bus_material": "Bus material", "breaker_type": "Breaker type", "arc_flash_mitigation": "Arc flash mitigation",
             "seismic_certification": "Seismic certification", "factory_witness_test": "Factory witness test",
             "finish": "Finish", "warranty_months": "Warranty"}


def spec_doc(sc: dict[str, Any] | None = None, revision: str = "A") -> dict[str, Any]:
    sc = sc or scenario()
    d = Doc(f"spec_26_23_00_rev{revision}", pages=4)
    d.block(1, f"SECTION {sc['project']['spec_section']} - LOW-VOLTAGE SWITCHGEAR  Revision {revision}", "heading")
    for r in sc["spec_requirements"]:
        v = r["required"]
        text = {"interrupting_rating_kA_480V": f"{v} kA minimum at 480 V", "main_bus_ampacity_A": f"{v} A minimum",
                "warranty_months": f"{v} months minimum"}.get(r["param"], str(v))
        d.block(2, f"{r['clause']} {REQ_LABEL[r['param']]}: {text} [{r['req_id']}]")
    return d.build()


# ----------------------------------------------------------------------------------------------- e2e helpers
async def call_checked(client: Any, server: str, tool: str, args: dict[str, Any], *, expect_error: str | None = None) -> dict[str, Any]:
    """Call a tool and assert the response contract: structuredContent == text block, passes ``validate_boundary``
    with no unexpected nulls, ``isError`` mirrors ``status``. Returns the envelope."""
    from amber_schemas.testing import unexpected_nulls
    from amber_schemas.validate import validate_boundary

    r = await client.call_tool(tool, args, read_timeout_seconds=60)
    env = r.structured_content
    assert env is not None, (tool, r.content)
    validate_boundary(server, tool, env)
    assert unexpected_nulls(env) == [], (tool, unexpected_nulls(env))
    assert json.loads(r.content[0].text) == env
    assert r.is_error == (env["status"] == "ERROR")
    if expect_error:
        assert env["status"] == "ERROR" and env["error"]["code"] == expect_error, env
    else:
        assert env["status"] != "ERROR", env
    return env


class ServerProc:
    """A specialist as a real subprocess on an ephemeral free port (never the fixed 87xx ports)."""

    def __init__(self, module: str, tmp: Path, env: dict[str, str] | None = None) -> None:
        import socket

        self.module, self.tmp, self.extra_env, self.proc = module, tmp, env or {}, None
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.blob_dir = tmp / "blobs"

    def start(self) -> ServerProc:
        import socket
        import subprocess
        import sys
        import time

        env = {k: v for k, v in os.environ.items() if not k.startswith("AMBER_") and k != "ANTHROPIC_API_KEY"}
        env.update({"AMBER_BLOB_DIR": str(self.blob_dir), "AMBER_CONFIG_DIR": str(repo_root() / "config"), **self.extra_env})
        self.log = open(self.tmp / f"{self.module}.log", "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", self.module, "--port", str(self.port)], stdout=self.log,
                                     stderr=self.log, env=env, cwd=str(repo_root()))
        deadline = time.time() + 30
        while time.time() < deadline:
            assert self.proc.poll() is None, (self.tmp / f"{self.module}.log").read_text()[-3000:]
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return self
            except OSError:
                time.sleep(0.1)
        raise TimeoutError(f"{self.module} did not come up")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            terminate_tree(self.proc)
            try:
                self.proc.wait(10)
            except Exception:
                kill_tree(self.proc)
        self.log.close()
