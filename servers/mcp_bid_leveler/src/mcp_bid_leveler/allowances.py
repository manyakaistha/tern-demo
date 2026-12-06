"""Leveling Allowances (E-21): read ONLY from the cited allowance sheet; a missing allowance is never guessed."""
from __future__ import annotations

import re
from dataclasses import dataclass

from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common.blobio import load_parsed_document
from amber_specialist_common.sources import SourceSet

from mcp_bid_leveler.amounts import parse_amount
from mcp_bid_leveler.scope import keywords_for

# signed / cents forms are matched too so they are REJECTED (item -> bad) instead of silently read as a positive whole dollar
_PLAIN_AMOUNT = re.compile(r"^\s*(?:\(\s*)?[-−–]?\s*\$?\s*[-−]?\s*\d[\d,]*(?:\.\d+)?\s*\)?\s*$")


@dataclass(frozen=True)
class Allowance:
    item: str
    amount: int
    citation_id: str


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def load_allowances(store: BlobStore, ref: str, scope_items: list[str]) -> tuple[dict[str, Allowance], SourceSet, list[str]]:
    """-> (item -> Allowance, the SourceSet that owns the allowance citations, items with an ambiguous/absent row).

    Rows come from the sheet named ``*Allowance*`` (else every sheet) and from tables; the amount is the rightmost
    plain-number cell, the label is the other cells of the row (exact key, else the item's keyword set).
    """
    doc = load_parsed_document(store, ref)
    src = SourceSet([doc], [ref])
    rows: list[tuple[str, str, list[str]]] = []          # (amount uid, amount text, label texts)
    sheets = doc.get("sheets") or []
    pick = [s for s in sheets if "allowance" in s["name"].lower()] or sheets
    for s in pick:
        for rn, cols in src.sheet_rows(0).get(s["name"], {}).items():
            amt_cols = [c for c in sorted(cols) if _PLAIN_AMOUNT.match(cols[c].text)]
            if not amt_cols:
                continue
            ac = amt_cols[-1]
            rows.append((cols[ac].uid, cols[ac].text, [cols[c].text for c in sorted(cols) if c != ac]))
    # Spreadsheet tables duplicate the sheet cells already visited above.
    for t in ([] if sheets else doc.get("tables", [])):
        for r in t["rows"]:
            u = src.by_uid[f"d0/{t['table_id']}.r{r['row_index']}"]
            amts = [c for c, v in u.cells.items() if _PLAIN_AMOUNT.match(v)]
            if amts:
                rows.append((u.uid + "|" + amts[-1], u.cells[amts[-1]], [v for c, v in u.cells.items() if c != amts[-1]]))
    out: dict[str, Allowance] = {}
    bad: list[str] = []
    for item in scope_items:
        kw = keywords_for(item)
        hits = [r for r in rows if any(_norm(x) == item for x in r[2])] or [
            r for r in rows if any(kw.search(x) for x in r[2])]
        if len(hits) != 1:
            bad.append(item)
            continue
        uid, text, _ = hits[0]
        col = None
        if "|" in uid:
            uid, col = uid.split("|", 1)
        exact = parse_amount(text)
        # an allowance is a non-negative whole-dollar figure; a credit or cents amount is ambiguous here, never coerced
        amount = int(exact) if exact is not None and exact >= 0 and exact == int(exact) else None
        cid = src.cite(uid, text, col)
        if amount is None or cid is None:
            bad.append(item)
            continue
        out[item] = Allowance(item, amount, cid)
    return out, src, bad
