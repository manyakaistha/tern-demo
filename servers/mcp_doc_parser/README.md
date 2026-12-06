# mcp-doc-parser

Deterministic PDF / XLSX / EML parser (no LLM) exposed as 4 MCP tools: `parse_document`, `parse_email`,
`parse_xlsx`, `get_block`. Contracts: `x-tool-registry["mcp-doc-parser"]` in `tools.schema.json`.

```
uv run --all-packages mcp-doc-parser --port 8711      # Streamable HTTP (or --transport stdio)
AMBER_BLOB_DIR=var/blobs                              # shared BlobStore root (sha256:<hex> -> <hex[:2]>/<hex>)
```

## Block id grammar (what `get_block` accepts and citations carry)

| id | meaning | `anchor_type` | text |
|---|---|---|---|
| `b<N>` (PDF) | text block (heading/paragraph/footnote/list_item/caption/header/footer) | `PDF_SPAN` | block text |
| `t<T>.r<R>` (PDF) | table row `R` (1-based data row; the repeated header is never a row) | `PDF_TABLE_CELL` | non-empty cells in column order joined by one space, e.g. `1 Main section, 5000A drawout main breaker, LSIG $286,400` |
| `t<T>.r<R>.c<C>` (PDF) | cell `C` (1-based column) | `PDF_TABLE_CELL` | the cell text, bbox = the cell's own rect |
| `b<N>` (XLSX) | one block per non-empty cell, row-major per sheet; `page` = sheet index, `bbox` = grid box `[col-1,row-1,col,row]` (not points) | `XLSX_CELL` | cell text (`str(value)`) |
| `<Sheet>!<A1>` (XLSX) | a cell | `XLSX_CELL` | cell text |
| `t<T>.r<R>[.c<C>]` (XLSX) | table row / cell; `sheet_cell` is `Sheet!A8:D8` for a row | `XLSX_CELL` | joined row / cell text |
| `e<N>` (EML) | N-th body paragraph; `text == body[char_start:char_end]` | `EMAIL_SPAN` | paragraph |

Bboxes are PDF points, top-left origin. Table rows additionally carry `cell_bboxes` (PDF) / `cell_refs` + `range`
(XLSX), which are extra row keys the contract allows.

## Behaviour notes

* Tables: ruled grids via pdfplumber; header = first row. A table on page *p+1* whose header repeats the previous
  table's columns, whose column edges and right edge are within 3 pt, and whose predecessor ends within 40 pt of the
  page content bottom (`page height - 50 pt`) is stitched (`stitched=true`); every row keeps its own page and bbox.
  Table words are not repeated in `blocks`.
* OCR (E-23): image-only pages go through `ocrmypdf` only if `tesseract` is on PATH (deskew OFF so boxes stay in the
  original page frame; per-block `ocr_conf` from a tesseract TSV pass). Without tesseract: status `PARTIAL`,
  `confidence.components.extraction = 0.30`, warning `OCR_UNAVAILABLE`, and no cache entry. Mean OCR confidence
  below 0.80 adds `LOW_OCR_CONFIDENCE` (the Claude vision fallback is Wave 3).
* Cache: `(sha256, parser_version[, hints])` -> parsed record stored as a blob; the pointer lives under
  `<AMBER_BLOB_DIR>/_idx/doc_parser/`. Degraded results are never cached.
* `get_block` carries no hints, so it resolves ids against the parse most recently RETURNED for that artifact
  (a `latest` pointer under `_idx/doc_parser/`); block numbering differs between `hints` variants. A degraded
  (uncached) parse clears the pointer and `get_block` re-derives the default parse.
* Stitch rule "page bottom" = `page height - 50 pt` (top of the footer band), not the physical page edge.
* Docling is optional and only import-probed (`pdfparse.docling_available()`); pdfplumber is the engine.
* PyMuPDF/fitz is banned (AGPL).
