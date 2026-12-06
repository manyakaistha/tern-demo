"""``TableExtractor``: the deterministic ``Extractor`` (no LLM). Public API:

    from mcp_bid_leveler.table_extractor import TableExtractor
    draft = await TableExtractor().extract(SourceSet(docs), ExtractRequest(vendor_id, package_id, scope_items, rev))

Line items, in this order (first source that yields items wins; nothing is double counted):
  (a) any ``tables[*]`` whose columns include a description column (contains ``desc``) and an amount column
      (contains ``amount`` / ``price`` / ``extended``); a spreadsheet header row with the same two columns;
      every field cited to the row/cell anchors, a repeated header row (unparseable amount) is skipped;
  (b) fallback: text lines ``^(\\d+)\\s+(.+?)\\s+\\$?([\\d,]+)$`` over blocks, cited to the block;
  (c) printed total: a ``Total`` table/sheet row, else a block line ``Total $1,234``.
Technical parameters come from ``amber_specialist_common.tech`` (labels + kAIC-style patterns), lead time from the
grammar in ``lead_time.py``, scope from the exclusion/inclusion sweep in ``scope.py``.
"""
from __future__ import annotations

import re

from amber_specialist_common.money import parse_money
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import tech_hits

from mcp_bid_leveler.amounts import AmountNote, to_whole_usd
from mcp_bid_leveler.drafts import ExtractionDraft, ExtractRequest, LeadDraft, LineDraft, Ref
from mcp_bid_leveler.lead_time import parse_lead_time
from mcp_bid_leveler.scope import sweep_scope

TEXT_LINE = re.compile(r"^(\d+)\s+(.+?)\s+(\(?[-−]?\s*\$?\s*[-−]?\d[\d,]*(?:\.\d+)?\)?)$")
TOTAL_LINE = re.compile(
    r"(?<![A-Za-z])(?<!sub )(?<!sub-)(?:grand\s+|quote\s+|bid\s+|lump\s*sum\s+)?total\b(?:\s*\(?(?:usd|us\$|price|amount|bid)\)?)*\s*[:\-]?\s*"
    r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:USD)?\s*$", re.I)
TOTAL_DESC = re.compile(r"^\s*(?:grand\s+|sub\s*)?total\b", re.I)
ALIAS_LABEL = re.compile(r"^\s*(?:equipment|item|package|reference|offered equipment)\s*:\s*(?P<a>\S.*?)\s*$", re.I)
ITEM_TOKEN = re.compile(r"\bItem\s*#\s*[\w.-]+", re.I)
REV = re.compile(r"\bRev(?:ision)?\.?\s*([A-Z])\b")
REV_TITLE = re.compile(r"\b(?:quotation|quote)\s+Rev(?:ision)?\.?\s*([A-Z])\b", re.I)
CARRY_FORWARD = re.compile(
    r"\ball other terms of Rev(?:ision)?\.?\s*([A-Z])\s+(?:remain|are) unchanged\b", re.I)


def _revision_sources(src: SourceSet, rev: str | None) -> tuple[SourceSet, SourceSet | None]:
    """Use explicitly referenced prior revisions only as evidence for unchanged terms.

    Evidence indices stay tied to the original input refs. A carry-forward statement
    alone cannot establish any value when the prior quotation is absent.
    """
    prior = next((m[1].upper() for u in src.units if (m := CARRY_FORWARD.search(u.text))), None)
    if prior is None or prior == rev:
        return src, None
    archived = {u.doc for u in src.units if u.kind in ("block", "cell") and
                any(m[1].upper() == prior for m in REV_TITLE.finditer(u.text))}
    if not archived or len(archived) == len(src.docs):
        return src, None

    def select(prior_only: bool) -> SourceSet:
        docs = [d if (i in archived) == prior_only else {"artifact_id": d["artifact_id"]}
                for i, d in enumerate(src.docs)]
        return SourceSet(docs, src.refs)

    return select(False), select(True)


def _amount_col(cols: list[str]) -> str | None:
    return next((c for c in cols if re.search(r"amount|price|extended", c, re.I)), None)


def _desc_col(cols: list[str]) -> str | None:
    return next((c for c in cols if "desc" in c.lower()), None)


def _line_col(cols: list[str]) -> str | None:
    return next((c for c in cols if re.fullmatch(r"\s*(?:line|item|no\.?|#)\s*", c, re.I)), None)


class TableExtractor:
    name = "table"
    deterministic = True

    def __init__(self) -> None:
        self._amount_notes: list[AmountNote] = []

    def _money(self, text: object) -> int | None:
        """Signed, cents-exact parse to integer USD; cents/credits are recorded (never silently rounded or sign-flipped)."""
        r = to_whole_usd(text)
        if r is None:
            return None
        if r[1] is not None and r[1] not in self._amount_notes:
            self._amount_notes.append(r[1])
        return r[0]

    # ------------------------------------------------------------------ line items / total
    def _from_tables(self, src: SourceSet) -> tuple[list[LineDraft], tuple[int, Ref] | None]:
        lines: list[LineDraft] = []
        total: tuple[int, Ref] | None = None
        for di, d in enumerate(src.docs):
            # XLSX tables mirror sheet cells; use the cell representation and its anchors.
            if d.get("sheets"):
                continue
            for t in d.get("tables", []):
                cols = t["columns"]
                dc, ac, lc = _desc_col(cols), _amount_col(cols), _line_col(cols)
                if not dc or not ac:
                    continue
                for r in t["rows"]:
                    u = src.by_uid[f"d{di}/{t['table_id']}.r{r['row_index']}"]
                    amt = self._money(u.cells.get(ac, ""))
                    desc = u.cells.get(dc, "").strip()
                    if amt is None or not desc:
                        continue                                    # repeated header / blank row
                    ref = Ref(u.uid, u.cells[ac], ac)
                    if TOTAL_DESC.match(desc):
                        total = total or (amt, ref)
                        continue
                    n = parse_money(u.cells.get(lc, "")) if lc else None
                    lines.append(LineDraft(n if n is not None else len(lines) + 1, desc, amt, ref))
        return lines, total

    def _from_sheets(self, src: SourceSet) -> tuple[list[LineDraft], tuple[int, Ref] | None]:
        lines: list[LineDraft] = []
        total: tuple[int, Ref] | None = None
        for di in range(len(src.docs)):
            for _sheet, rows in src.sheet_rows(di).items():
                hdr = None
                for rn in sorted(rows):
                    texts = {c: u.text for c, u in rows[rn].items()}
                    dcol = next((c for c, t in texts.items() if "desc" in t.lower() and parse_money(t) is None), None)
                    acol = next((c for c, t in texts.items() if re.search(r"amount|price|extended", t, re.I) and parse_money(t) is None), None)
                    if dcol and acol:
                        lcol = next((c for c, t in texts.items() if re.fullmatch(r"\s*(?:line|item|no\.?|#)\s*", t, re.I)), None)
                        hdr = (rn, dcol, acol, lcol)
                        break
                if not hdr:
                    continue
                hrow, dcol, acol, lcol = hdr
                for rn in sorted(r for r in rows if r > hrow):
                    cells = rows[rn]
                    if dcol not in cells or acol not in cells:
                        continue
                    amt = self._money(cells[acol].text)
                    desc = cells[dcol].text.strip()
                    if amt is None or not desc:
                        continue
                    ref = Ref(cells[acol].uid, cells[acol].text)
                    if TOTAL_DESC.match(desc):
                        total = total or (amt, ref)
                        continue
                    n = parse_money(cells[lcol].text) if lcol in cells else None
                    lines.append(LineDraft(n if n is not None else len(lines) + 1, desc, amt, ref))
        return lines, total

    def _from_text(self, src: SourceSet) -> tuple[list[LineDraft], tuple[int, Ref] | None]:
        lines: list[LineDraft] = []
        total: tuple[int, Ref] | None = None
        for u in src.units:
            if u.kind != "block":
                continue
            for raw in u.text.splitlines() or [u.text]:
                s = raw.strip()
                m = TEXT_LINE.match(s)
                if m and (amt := self._money(m.group(3))) is not None:
                    lines.append(LineDraft(int(m.group(1)), m.group(2).strip(), amt, Ref(u.uid, s)))
                    continue
                m = TOTAL_LINE.search(s)
                if m and total is None:
                    total = (self._money(m.group(1)) or 0, Ref(u.uid, s))
        return lines, total

    def _total_from_blocks(self, src: SourceSet) -> tuple[int, Ref] | None:
        return self._from_text(src)[1]

    # ------------------------------------------------------------------ alias / lead time / rev
    def _alias(self, src: SourceSet, lines: list[LineDraft]) -> tuple[str, Ref] | None:
        for u in src.units:
            for raw in u.text.splitlines() or [u.text]:
                m = ALIAS_LABEL.match(raw) if u.kind != "row" else None
                if m:
                    return m["a"], Ref(u.uid, m["a"])
        for u in src.units:
            m = ITEM_TOKEN.search(u.text) if u.kind != "row" else None
            if m:
                return m.group(0), Ref(u.uid, m.group(0))
        if lines and src.by_uid[lines[0].ref.uid].kind in ("block", "row"):
            l0 = lines[0]
            return l0.desc, Ref(l0.ref.uid, l0.desc, _desc_col_of(src, l0))
        return None

    def _lead(self, src: SourceSet) -> LeadDraft | None:
        for u in src.units:
            texts = list(u.cells.values()) if u.kind == "row" else [u.text]
            for t in texts:
                for raw in t.splitlines() or [t]:
                    if not re.search(r"lead|deliver|ship|\bARO\b", raw, re.I):
                        continue
                    p = parse_lead_time(raw)
                    if p:
                        return LeadDraft(raw=p["raw"], basis=p["basis"], ref=Ref(u.uid, p["raw"]), lo_weeks=p.get("lo_weeks"),
                                         hi_weeks=p.get("hi_weeks"), ship_date=p.get("ship_date"),
                                         approval_deadline=p.get("approval_deadline"))
        return None

    def _rev(self, src: SourceSet) -> str | None:
        for u in src.units:
            if (u.kind == "block" and u.page in (1, None)) or u.kind == "cell":
                m = REV.search(u.text)
                if m:
                    return m.group(1)
        return None

    # ------------------------------------------------------------------ Extractor protocol
    async def extract(self, src: SourceSet, req: ExtractRequest) -> ExtractionDraft:
        self._amount_notes = []
        current, prior = _revision_sources(src, req.rev)
        out = self._extract(current, req)
        if prior is not None:
            older = self._extract(prior, req)
            updated = {hit.param for hit in out.tech}
            out.tech.extend(hit for hit in older.tech if hit.param not in updated)
            for item, entry in out.scope.items():
                if entry.status == "MISSING":
                    out.scope[item] = older.scope[item]
            out.lead_time = out.lead_time or older.lead_time
        out.amounts = list(self._amount_notes)
        return out

    def _extract(self, src: SourceSet, req: ExtractRequest) -> ExtractionDraft:
        lines, total = self._from_tables(src)
        s_lines, s_total = self._from_sheets(src)
        if not lines:
            lines, total = s_lines, total or s_total
        elif s_lines:
            lines += s_lines
        if not lines:
            lines, total = self._from_text(src)
        if total is None:
            total = self._total_from_blocks(src)
        sweep = sweep_scope(src, req.scope_items, lines)
        return ExtractionDraft(name=self.name, lines=lines, printed_total=total, package_alias=self._alias(src, lines),
                               scope=sweep.scope, lead_time=self._lead(src), tech=tech_hits(src),
                               rev=req.rev or self._rev(src))


def _desc_col_of(src: SourceSet, ln: LineDraft) -> str | None:
    u = src.by_uid.get(ln.ref.uid)
    if u is None or u.kind != "row":
        return None
    return next((c for c in u.cells if "desc" in c.lower()), None)
