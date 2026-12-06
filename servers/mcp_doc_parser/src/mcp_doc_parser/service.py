"""Tool logic: sniff, parse (cached), resolve block anchors. Transport-free so tests can call it directly."""
from __future__ import annotations

import asyncio
import io
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure

from . import emailquote, emlparse, pdfparse, xlsxparse
from .cache import ParseCache

SERVER = "mcp-doc-parser"
VERSION = "0.1.0"
PARSER_VERSIONS = {"pdf": pdfparse.PARSER_VERSION, "xlsx": xlsxparse.PARSER_VERSION, "eml": emlparse.PARSER_VERSION}


def sniff(data: bytes) -> str:
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "xl/workbook.xml" in z.namelist():
                    return "xlsx"
        except zipfile.BadZipFile:
            pass
        return "zip"
    head = data[:4096].lower()
    if b"message-id:" in head or b"\nfrom:" in head or head.startswith(b"from:") or b"\nsubject:" in head:
        return "eml"
    return "unknown"


def row_text(t: dict[str, Any], r: dict[str, Any]) -> str:
    """One text line per table row (`<line> <description> $<amount>`): non-empty cells in COLUMN order."""
    return " ".join(r["cells"][c] for c in t["columns"] if r["cells"].get(c))


def band(score: float) -> str:
    return "HIGH" if score >= 0.85 else "MEDIUM" if score >= 0.60 else "LOW"


@dataclass
class Loaded:
    kind: str
    record: dict[str, Any]
    cached: bool


class Service:
    def __init__(self, blobs: BlobStore) -> None:
        self.blobs = blobs
        self.cache = ParseCache(blobs)

    def _read(self, artifact_id: str) -> bytes:
        try:
            return self.blobs.get(artifact_id)
        except FileNotFoundError as e:
            raise ToolFailure("NOT_FOUND", f"artifact {artifact_id} is not in the blob store") from e

    async def load(self, artifact_id: str, want: str | None, ocr_mode: str = "auto", detect_tables: bool = True,
                   touch: bool = True) -> Loaded:
        data = self._read(artifact_id)
        kind = sniff(data)
        if kind not in PARSER_VERSIONS:
            raise ToolFailure("INVALID_INPUT", f"{artifact_id}: unsupported media (sniffed {kind!r}); expected PDF, XLSX or EML")
        if want and kind != want:
            hint = {"pdf": "parse_document", "xlsx": "parse_xlsx", "eml": "parse_email"}[kind]
            raise ToolFailure("INVALID_INPUT", f"{artifact_id} is a {kind.upper()}; use {hint}")
        version = PARSER_VERSIONS[kind]
        if kind == "pdf":
            version += (f" ocr={ocr_mode}" if ocr_mode != "auto" else "") + ("" if detect_tables else " tables=off")
        rec = self.cache.get(artifact_id, version)
        if rec is not None and (kind != "eml" or all(self.blobs.exists(a["artifact_id"])
                                                      for a in rec["parsed"]["attachments"])):
            if touch:
                self.cache.set_latest(artifact_id, version)
            return Loaded(kind, rec, True)
        if kind == "pdf":
            res = await asyncio.to_thread(pdfparse.parse_pdf, data, ocr_mode=ocr_mode, detect_tables=detect_tables)
            rec = {"kind": kind, "parser_version": version, **res}
        elif kind == "xlsx":
            res = await asyncio.to_thread(xlsxparse.parse_xlsx, data)
            rec = {"kind": kind, "parser_version": version, "degraded": False, "warnings": [], "extraction": 1.0, **res}
        else:
            res = emlparse.parse_eml(data, self.blobs)
            rec = {"kind": kind, "parser_version": version, "degraded": False, "warnings": [], "extraction": 1.0, **res}
        if not rec["degraded"]:
            self.cache.put(artifact_id, version, rec)
        if touch:   # a degraded (uncached) parse clears the pointer: get_block then re-derives the default parse
            self.cache.set_latest(artifact_id, None if rec["degraded"] else version)
        return Loaded(kind, rec, False)

    async def extract_email_quote(self, artifact_id: str) -> dict[str, Any]:
        """E6/C-08: a plain-text email quote (no PDF/XLSX needed). Citations are EMAIL_SPAN offsets into the parsed body."""
        ld = await self.load(artifact_id, "eml")
        return emailquote.extract_email_quote(ld.record["body"], email_id=ld.record["parsed"]["message_id"] or artifact_id)

    async def load_latest(self, artifact_id: str) -> Loaded:
        """Parse most recently returned for this artifact (any hint variant), else the default parse."""
        data = self._read(artifact_id)
        ver = self.cache.latest_version(artifact_id)
        rec = self.cache.get(artifact_id, ver) if ver else None
        if rec is not None:
            return Loaded(sniff(data), rec, True)
        return await self.load(artifact_id, None, touch=False)

    @staticmethod
    def doc_result(artifact_id: str, rec: dict[str, Any]) -> dict[str, Any]:
        return {"artifact_id": artifact_id, **rec["parsed"]}

    @staticmethod
    def confidence_and_warnings(rec: dict[str, Any]) -> tuple[str, dict[str, Any], list[dict[str, str]] | None]:
        ext = float(rec["extraction"])
        warnings = []
        for w in rec["warnings"]:
            code, _, msg = w.partition(": ")
            warnings.append({"code": code if re.fullmatch(r"[A-Z_]+", code) else "PARSE_WARNING",
                             "message": msg if re.fullmatch(r"[A-Z_]+", code) else w})
        status = "PARTIAL" if rec["degraded"] or any(w["code"] in ("LOW_OCR_CONFIDENCE", "OCR_UNAVAILABLE") for w in warnings) else "OK"
        method = "deterministic" if rec["parsed"].get("extraction", {}).get("method", "") in ("native_text", "xlsx", "email_mime") \
            or rec["kind"] == "eml" else "rule_composite"
        conf = {"score": round(ext, 4), "band": band(ext), "method": method, "components": {"extraction": round(ext, 4)}}
        return status, conf, warnings or None

    # ------------------------------------------------------------------------------------- get_block
    @staticmethod
    def resolve(artifact_id: str, kind: str, rec: dict[str, Any], block_id: str) -> dict[str, Any]:
        p = rec["parsed"]
        out: dict[str, Any] = {"artifact_id": artifact_id, "block_id": block_id}
        if kind == "eml":
            for b in p["body_blocks"]:
                if b["block_id"] == block_id:
                    return {**out, "anchor_type": "EMAIL_SPAN", "char_start": b["char_start"], "char_end": b["char_end"],
                            "text": rec["body"][b["char_start"]:b["char_end"]]}
            raise ToolFailure("NOT_FOUND", f"no block {block_id!r} in {artifact_id}")
        m = re.fullmatch(r"b(\d+)", block_id)
        if m:
            for b in p["blocks"]:
                if b["block_id"] == block_id:
                    if kind == "xlsx":
                        cell = rec["block_cells"][int(m.group(1)) - 1]
                        return {**out, "anchor_type": "XLSX_CELL", "sheet_cell": cell, "page": b["page"], "bbox": b["bbox"],
                                "text": b["text"]}
                    return {**out, "anchor_type": "PDF_SPAN", "page": b["page"], "bbox": b["bbox"], "text": b["text"]}
        if kind == "xlsx" and "!" in block_id:
            sheet, _, ref = block_id.rpartition("!")
            for s in p["sheets"]:
                if s["name"] == sheet and ref in s["cells"]:
                    v = s["cells"][ref]
                    idx = rec["block_cells"].index(block_id)
                    return {**out, "anchor_type": "XLSX_CELL", "sheet_cell": block_id, "page": p["blocks"][idx]["page"],
                            "text": p["blocks"][idx]["text"] if v is not None else ""}
        m = re.fullmatch(r"(t\d+)\.r(\d+)(?:\.c(\d+))?", block_id)
        if m:
            for t in p["tables"]:
                if t["table_id"] != m.group(1):
                    continue
                for r in t["rows"]:
                    if r["row_index"] != int(m.group(2)):
                        continue
                    if m.group(3) is None:
                        text = row_text(t, r)
                        if kind == "xlsx":
                            return {**out, "anchor_type": "XLSX_CELL", "sheet_cell": r["range"], "page": r["page"],
                                    "bbox": r["bbox"], "text": text}
                        return {**out, "anchor_type": "PDF_TABLE_CELL", "page": r["page"], "bbox": r["bbox"], "text": text}
                    ci = int(m.group(3))
                    if 1 <= ci <= len(t["columns"]):
                        col = t["columns"][ci - 1]
                        if col in r["cells"]:
                            if kind == "xlsx":
                                return {**out, "anchor_type": "XLSX_CELL", "sheet_cell": r["cell_refs"][col],
                                        "page": r["page"], "bbox": r["bbox"], "text": r["cells"][col]}
                            return {**out, "anchor_type": "PDF_TABLE_CELL", "page": r["page"],
                                    "bbox": r["cell_bboxes"].get(col, r["bbox"]), "text": r["cells"][col]}
        raise ToolFailure("NOT_FOUND", f"no block {block_id!r} in {artifact_id}")
