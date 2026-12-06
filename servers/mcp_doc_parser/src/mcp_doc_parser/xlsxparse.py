"""XLSX -> ``ParsedDocument`` with ``sheets[].cells`` keyed by A1 ref (``XLSX_CELL`` citations), per-cell blocks and
detected tables. Empty cells are omitted (never emitted as null)."""
from __future__ import annotations

import datetime as dt
import io
from typing import Any

import openpyxl
from openpyxl.utils import get_column_letter

PARSER_VERSION = "mcp-doc-parser/0.1.0 openpyxl-3.1.5"


def cell_text(v: Any) -> str:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    return str(v)


def cell_value(v: Any) -> str | int | float:
    if isinstance(v, bool) or isinstance(v, (dt.datetime, dt.date)):
        return cell_text(v)
    if isinstance(v, (int, float)):
        return v
    return str(v)


def parse_xlsx(data: bytes) -> dict[str, Any]:
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    sheets: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    for si, ws in enumerate(wb.worksheets, start=1):
        cells: dict[str, Any] = {}
        grid: dict[int, dict[int, Any]] = {}
        for row in ws.iter_rows():
            for c in row:
                if c.value is None or (isinstance(c.value, str) and not c.value.strip()):
                    continue
                cells[c.coordinate] = cell_value(c.value)
                grid.setdefault(c.row, {})[c.column] = c.value
                blocks.append({"block_id": f"b{len(blocks) + 1}", "page": si,
                               "bbox": [float(c.column - 1), float(c.row - 1), float(c.column), float(c.row)],
                               "kind": "paragraph", "text": cell_text(c.value), "sheet_cell": f"{ws.title}!{c.coordinate}"})
        sheets.append({"name": ws.title, "cells": cells})
        tables += _sheet_tables(ws.title, si, grid, len(tables))
    block_cells = [b.pop("sheet_cell") for b in blocks]   # b<N> -> "Sheet!A1", kept in the cache record only
    return {"parsed": {"page_count": max(1, len(sheets)), "blocks": blocks, "tables": tables, "sheets": sheets,
                       "extraction": {"method": "xlsx"}},
            "block_cells": block_cells}


def _sheet_tables(title: str, si: int, grid: dict[int, dict[int, Any]], offset: int) -> list[dict[str, Any]]:
    """A table is a maximal run of consecutive rows with >=2 non-empty cells; its first row is the header."""
    out: list[dict[str, Any]] = []
    run: list[int] = []

    def flush() -> None:
        if len(run) >= 2:
            hdr = grid[run[0]]
            cols_idx = sorted(hdr)
            names: list[str] = []
            for ci in cols_idx:
                n = cell_text(hdr[ci]).strip()
                names.append(n if n not in names else f"{n}_{names.count(n) + 1}")
            rows = []
            for k, r in enumerate(run[1:], start=1):
                cs = {names[j]: cell_text(grid[r][ci]) for j, ci in enumerate(cols_idx) if ci in grid[r]}
                refs = {names[j]: f"{title}!{get_column_letter(ci)}{r}" for j, ci in enumerate(cols_idx) if ci in grid[r]}
                used = [ci for ci in grid[r]]
                rows.append({"row_index": k, "page": si,
                             "bbox": [float(min(used) - 1), float(r - 1), float(max(used)), float(r)],
                             "cells": cs, "cell_refs": refs,
                             "range": f"{title}!{get_column_letter(min(used))}{r}:{get_column_letter(max(used))}{r}"})
            out.append({"table_id": f"t{offset + len(out) + 1}", "pages": [si], "columns": names, "stitched": False,
                        "rows": rows})
        run.clear()

    for r in sorted(grid):
        if len(grid[r]) >= 2 and (not run or r == run[-1] + 1):
            run.append(r)
        else:
            flush()
            if len(grid[r]) >= 2:
                run.append(r)
    flush()
    return out
