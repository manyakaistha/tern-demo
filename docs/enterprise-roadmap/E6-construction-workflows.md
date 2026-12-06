# E6: Complete construction workflows — submittal closure, email-text quotes, disagreements, and PO fulfillment

Wave: **B (Starts after E2 + E5 land)**
Dependencies: **E2** (inbound email/MIME), **E5** (approved outbound + reconciliation)
Features covered: **26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36** (closes **C-02**, **C-08**, **C-09**)

## Owned files

- `packages/amber_harness/src/amber_harness/submittal_replies.py`
- `packages/amber_harness/src/amber_harness/submittal_nodes.py`
- `packages/amber_harness/src/amber_harness/completion.py`
- `servers/mcp_erp/src/mcp_erp/`
- `servers/mcp_doc_parser/src/mcp_doc_parser/`
- `evals/test_e6_construction_workflows.py` (new)

## Problem statement

Current procurement stops at a PO draft (`C-02`), plain-text email quotes without PDF/XLSX attachments fail extraction (`C-08`), specialist disagreements do not preserve competing evidence with a clear resolution path, and completion labels reflect node success rather than explicit domain evidence (`C-09`).

## Implementation plan

1. **End-to-end submittal closure (Feature 26):**
   - Wire inbound email replies (from E2) through reply correlation, dated-statement extraction with citations, schedule-exposure calculation, approved ERP submittal-log update, and explicit reporting of resolved vs unresolved items.
2. **RFQ preparation & approved distribution (Feature 27):**
   - Generate package RFQ packets (scope, drawings/spec references, due date, return instructions) and require explicit approval before distribution.
3. **PDF, spreadsheet, and supported email-text quote extraction (Feature 28, C-08):**
   - Keep PDF/XLSX extraction intact; add supported plain-text email quote extraction citing exact `EMAIL_SPAN` offsets.
   - When an email quote is ambiguous or missing required commercial fields (price, validity, exclusions, lead time), emit an explicit clarification ticket instead of guessing or crashing.
4. **Full bid comparison, specialist disagreements, and budget/deadline enforcement (Features 29, 30, 31):**
   - Level bids across scope, exclusions, commercial terms, validity dates, and delivery commitments.
   - When specialists disagree (e.g., compliance vs schedule risk), preserve both competing claims with citations and request discriminating evidence/decision instead of letting a confidence score auto-resolve.
   - Enforce budget ceilings and `order_by_date` / `required_on_site` deadlines as hard gates before award/issue.
5. **Versioned PO drafting, separately authorized PO issue, supplier acknowledgment, and delivery tracking (Features 32, 33, 34, 35, C-02):**
   - Add ERP tools and harness stages for `issue_po` (separate approval receipt + mandate check, never reusing draft approval), `record_supplier_ack` (matching issued PO version and flagging price/date/qty discrepancies), `amend_po` (invalidating superseded approvals), and `record_delivery` (supporting partial deliveries, shortages, damage, and open exceptions).
6. **Evidence-based completion predicates (Feature 36, C-09):**
   - Replace generic node-status completion with domain predicates distinguishing `DRAFTED`, `ISSUED`, `ACCEPTED`, `DELIVERED`, and `HANDED_OFF`. A PO draft can never report `ORDERED` or `DELIVERED`.

## Acceptance criteria

- Submittal chase correlates an inbound reply, updates only approved items, calculates schedule exposure, and lists remaining open submittals in the report.
- Plain-text email quote produces `EMAIL_SPAN` citations; incomplete text quote opens a clarification ticket.
- Specialist disagreement preserves both cited claims and blocks auto-award until resolved.
- Procurement requires separate approvals for PO draft vs PO issue; a draft never counts as `ISSUED`/`DELIVERED`; partial delivery keeps the job open or explicitly `HANDED_OFF` with shortage details.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e6_construction_workflows.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
