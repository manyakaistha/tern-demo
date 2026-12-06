"""Parsed documents as addressable, verifiable evidence units + the citation factory.

Unit ids (what an extractor cites; the LLM sees them in brackets):
    ``d0/b17``            a text block                      -> PDF_SPAN citation (page, bbox)
    ``d0/t1.r5``          a table row (cite a column)       -> PDF_TABLE_CELL citation
    ``d1/Pricing!D8``     a spreadsheet cell                -> XLSX_CELL citation
Every citation is a content hash (``cit_`` + 16 hex of sha256 over artifact, anchor and quoted text) and is
``verified`` only when the quoted text is re-located at the anchor (exact, normalized_ws, ocr_fuzzy >= 0.92,
cell_value). An unverifiable quote yields NO citation, so an extractor can never smuggle in an unanchored claim.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from amber_specialist_common.money import cell_text

OCR_FUZZY_MIN = 0.92
_WS = re.compile(r"\s+")


def norm_ws(s: str) -> str:
    return _WS.sub(" ", s).strip()


@dataclass(frozen=True)
class Unit:
    uid: str
    doc: int
    kind: str                 # "block" | "row" | "cell"
    text: str                 # block text, "col=val | col=val" for rows, str(value) for cells
    page: int | None = None
    bbox: tuple[float, ...] | None = None
    ocr_conf: float | None = None
    block_id: str | None = None
    table_id: str | None = None
    row_index: int | None = None
    cells: dict[str, str] = field(default_factory=dict, hash=False, compare=False)   # row: column -> text
    sheet: str | None = None
    cell_ref: str | None = None                                                       # "Pricing!D8"
    block_kind: str | None = None
    email_id: str | None = None          # ParsedEmail body block: RFC 5322 Message-ID + char range of the block
    char_start: int | None = None
    char_end: int | None = None

    @property
    def is_ocr(self) -> bool:
        return self.ocr_conf is not None


def _partial_ratio(needle: str, hay: str) -> float:
    n, h = norm_ws(needle).lower(), norm_ws(hay).lower()
    if not n:
        return 0.0
    if n in h:
        return 1.0
    if len(h) <= len(n):
        return difflib.SequenceMatcher(None, n, h).ratio()
    best = 0.0
    for i in range(0, len(h) - len(n) + 1):
        best = max(best, difflib.SequenceMatcher(None, n, h[i:i + len(n)]).ratio())
        if best >= 1.0:
            break
    return best


def verify_quote(unit: Unit, quote: str, col: str | None = None) -> tuple[bool, str]:
    """Re-locate ``quote`` in the unit (deterministic; never an LLM)."""
    if not quote.strip():
        return False, "unverified"
    if unit.kind == "row":
        target = unit.cells.get(col or "", "")
        return (True, "cell_value") if norm_ws(quote) in norm_ws(target) else (False, "unverified")
    if unit.kind == "cell":
        return (True, "cell_value") if norm_ws(quote) in norm_ws(unit.text) else (False, "unverified")
    if quote in unit.text:
        return True, "exact"
    if norm_ws(quote) in norm_ws(unit.text):
        return True, "normalized_ws"
    if unit.is_ocr and _partial_ratio(quote, unit.text) >= OCR_FUZZY_MIN:
        return True, "ocr_fuzzy"
    return False, "unverified"


def _col_letters(ref: str) -> tuple[int, int]:
    m = re.fullmatch(r"([A-Z]{1,3})(\d+)", ref)
    if not m:
        return 0, 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + ord(ch) - 64
    return int(m.group(2)), n


class SourceSet:
    """The documents of one tool call, their evidence units, and the citations built from them."""

    def __init__(self, docs: list[dict[str, Any]], refs: list[str] | None = None) -> None:
        self.docs = docs
        self.refs = refs or [d["artifact_id"] for d in docs]
        self.units: list[Unit] = []
        self.by_uid: dict[str, Unit] = {}
        self._citations: dict[str, dict[str, Any]] = {}
        for i, d in enumerate(docs):
            self._index(i, d)

    # ------------------------------------------------------------------ indexing
    def _add(self, u: Unit) -> None:
        self.units.append(u)
        self.by_uid[u.uid] = u

    def _index(self, i: int, d: dict[str, Any]) -> None:
        for b in d.get("blocks", []):
            self._add(Unit(uid=f"d{i}/{b['block_id']}", doc=i, kind="block", text=b["text"], page=b["page"],
                           bbox=tuple(b["bbox"]), ocr_conf=b.get("ocr_conf"), block_id=b["block_id"],
                           block_kind=b["kind"], email_id=(b.get("email") or {}).get("message_id"),
                           char_start=(b.get("email") or {}).get("char_start"), char_end=(b.get("email") or {}).get("char_end")))
        for t in d.get("tables", []):
            for r in t["rows"]:
                cells = {k: cell_text(v) for k, v in r["cells"].items()}
                self._add(Unit(uid=f"d{i}/{t['table_id']}.r{r['row_index']}", doc=i, kind="row",
                               text=" | ".join(f"{k}={v}" for k, v in cells.items()), page=r["page"],
                               bbox=tuple(r["bbox"]), table_id=t["table_id"], row_index=r["row_index"], cells=cells))
        for s in d.get("sheets") or []:
            for ref, v in sorted(s["cells"].items(), key=lambda kv: _col_letters(kv[0])):
                txt = cell_text(v)
                if txt:
                    self._add(Unit(uid=f"d{i}/{s['name']}!{ref}", doc=i, kind="cell", text=txt, sheet=s["name"],
                                   cell_ref=f"{s['name']}!{ref}"))

    def doc_of(self, u: Unit) -> dict[str, Any]:
        return self.docs[u.doc]

    def sheet_rows(self, doc: int) -> dict[str, dict[int, dict[int, Unit]]]:
        """sheet -> row number -> column index -> cell unit (for header detection over xlsx data)."""
        out: dict[str, dict[int, dict[int, Unit]]] = {}
        for u in self.units:
            if u.doc == doc and u.kind == "cell":
                row, col = _col_letters(u.cell_ref.split("!", 1)[1])
                out.setdefault(u.sheet, {}).setdefault(row, {})[col] = u
        return out

    # ------------------------------------------------------------------ citations
    def cite(self, uid: str, quote: str, col: str | None = None) -> str | None:
        """Return a citation id for ``quote`` at ``uid`` or ``None`` if it cannot be verified there."""
        u = self.by_uid.get(uid)
        if u is None:
            return None
        quote = quote.strip()[:600]
        if u.kind == "row" and col is None:
            col = next((c for c, v in u.cells.items() if norm_ws(quote) in norm_ws(v)), None)
            if col is None:
                return None
        ok, how = verify_quote(u, quote, col)
        if not ok:
            return None
        art = self.docs[u.doc]["artifact_id"]
        if u.kind == "block" and u.email_id is not None:
            at = u.text.find(quote)
            lo = (u.char_start or 0) + (at if at >= 0 else 0)
            hi = lo + len(quote) if at >= 0 else (u.char_end or lo)
            anchor: dict[str, Any] = {"anchor_type": "EMAIL_SPAN", "email_id": u.email_id, "char_start": lo, "char_end": hi}
        elif u.kind == "block":
            anchor = {"anchor_type": "PDF_SPAN", "page": u.page, "bbox": list(u.bbox or ())}
        elif u.kind == "row":
            anchor = {"anchor_type": "PDF_TABLE_CELL", "page": u.page, "table_id": u.table_id,
                      "row_index": u.row_index, "col_key": col}
        else:
            anchor = {"anchor_type": "XLSX_CELL", "sheet_cell": u.cell_ref}
        body = {"artifact_id": art, **anchor, "quoted_text": quote}
        cid = "cit_" + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
        self._citations.setdefault(cid, {"citation_id": cid, **body, "verified": True, "verifier": how})
        return cid

    def citation_objects(self, cids: list[str] | set[str] | None = None) -> list[dict[str, Any]]:
        keep = None if cids is None else set(cids)
        return [c for k, c in sorted(self._citations.items()) if keep is None or k in keep]

    def doc_anchor_cite(self) -> str | None:
        """A citation to the first unit of the first document (used only for 'nothing found' placeholders)."""
        for u in self.units:
            if u.text.strip():
                return self.cite(u.uid, u.text[:80])
        return None


def render_units(src: SourceSet, max_chars: int = 400_000) -> str:
    """The prompt view of the documents: ``[unit_id pPAGE] text`` per block / row / cell (block-IDed text, 4.5)."""
    out: list[str] = []
    for u in src.units:
        tag = u.uid + (f" p{u.page}" if u.page else "")
        out.append(f"[{tag}] {u.text}")
    text = "\n".join(out)
    if len(text) > max_chars:
        raise ValueError(f"documents render to {len(text)} chars (> {max_chars}); chunk them upstream rather than truncating")
    return text
