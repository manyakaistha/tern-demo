# Brief 1: PDF/Excel/EML fixtures + `mcp-doc-parser`

Branch `w2/1-docs` from tag `wave1-done`. Read [README](README.md) first. Blueprint: §5.2 `mcp-doc-parser`,
§11.2, and edge cases E-20, E-22, E-23 and E-24.

## You own
- `fixtures/generate_docs.py`, `fixtures/rendered/**` (the committed outputs) and
  `fixtures/rendered/_anchors.json` (oracle: true page and bbox of every trap string). You are the only
  brief that writes under `fixtures/`.
- `servers/mcp_doc_parser/**`
- `evals/test_t04_docs_*.py`

## Build
1. **`generate_docs.py`** (reportlab 5.1.0, openpyxl, stdlib `email`) renders every **document** in §11.2
   from `fixtures/scenario_alpha.json`. It is deterministic: fixed fonts, no timestamps, byte-identical on
   re-run. The documents are:
   - `spec_26_23_00.pdf` (R-01..R-10 clause anchors)
   - `drawing_equipment_schedule.pdf` (`SWGR-2A` plus the distractor `SWGR-2B`)
   - `budget.xlsx` (`Budget!C7`, `Leveling Allowances!C3:C7`)
   - `quote_VA_northline.pdf`: 16 pp, a split table on pp. 2-3 with a repeated header, a printed total of
     $1,128,400 against a sum of $1,182,400, and the p. 14 footnotes
   - `email_VB_quote.eml` + `VB_pricing.xlsx` (the 65 kAIC cell against "per plans and specs")
   - `quote_VC_cobalt_scan.pdf` (200 dpi raster, 1.2° skew, noise)
   - `email_VD_nobid.eml`, `email_VX_unsolicited.eml` + PDF, `email_VA_confirm.eml`
   - `quote_VB_revB.pdf`, with `In-Reply-To` set to the clarification
   - `_anchors.json`

   Every footer is stamped **SYNTHETIC**. Brief 3 seeds the structured systems of record (ERP rows,
   schedule, submittal log), so do not generate them here.
2. **`mcp-doc-parser`** has four tools, `parse_document`, `parse_email`, `parse_xlsx` and `get_block`. Their
   contracts are `parse_*_in` → `ParsedDocument` / `ParsedEmail` / `get_block_out`.
   - Read bytes by `artifact_id` through `BlobStore`.
   - Block IDs (`b17`, `t2.r5`) carry `(page, bbox)` in PDF points with a top-left origin.
   - Table stitching (E-22): a repeated header, x-alignment within 3 pt, and a page bottom within 40 pt
     give `stitched=true`. Each row keeps its own anchor.
   - XLSX cells are `Sheet!A1` anchors (`XLSX_CELL`).
   - EML gives Message-ID / In-Reply-To headers. Attachments are written to `BlobStore` and returned as
     `artifact_id`s.
   - Parsed output is cached by `(sha256, parser_version)` as a blob.
   - **Native path:** pdfplumber + pypdfium2. Docling 2.152.0 is optional, behind an import check; if it
     is absent, pdfplumber must pass every test on its own.
   - **OCR path (E-23):** `ocrmypdf`, only when `tesseract` is on PATH. Otherwise return
     `confidence.components.extraction` below 0.80 plus a `warnings[]` entry; never empty text silently.
     The Claude vision fallback is Wave 3.
   - **No AGPL:** PyMuPDF is banned.
   - The server uses no LLM.

## Done when (all automated)
- `generate_docs.py` is idempotent: run it twice and get identical sha256 for every file.
- On V-A, `parse_document` returns all line-item rows across pp. 2-3 as one stitched table. Every
  footnote exclusion block is present, with bbox IoU ≥ 0.5 against `_anchors.json` for at least 95% of
  trap strings. That comparison is an `evals/` test.
- On `VB_pricing.xlsx`, `parse_xlsx` yields `Clarifications!B4` "65kAIC @ 480V frames" and `Pricing!D8`.
  On the email, `parse_email` yields the Message-ID that the duplicate delivery reuses.
- For every block ID, `get_block` round-trips the exact text the citation verifier will string-match.
- The MCP e2e test (README rule 6) is green, and lint is green.
