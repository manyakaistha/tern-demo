# Brief 3: `mcp-schedule-risk` + stateful connectors (`mcp-email`, `mcp-erp`, `mcp-vault`, `mcp-schedule`, `mcp-vendor-intel`)

Branch `w2/3-schedule-connectors` from tag `wave1-done`. Read [README](README.md) first. Blueprint: §5.2
`mcp-schedule-risk`, §5.3, §4.3, and edge cases E-02, E-04, E-25, E-31 and E-32.

## You own
- `servers/mcp_schedule_risk/**`
- `servers/mcp_email/**`, `servers/mcp_erp/**`, `servers/mcp_vault/**`, `servers/mcp_schedule/**`,
  `servers/mcp_vendor_intel/**`
- `sim/**` (`vendor_bot.py`, `chaos.py`)
- `evals/test_t09_schedule_*.py`, `evals/test_t08_vendors_*.py`, `evals/test_connectors_*.py`

`mcp-notify` is **not** yours; it is Wave 3, with the HITL UX.

## Build
1. **`mcp-schedule-risk`**:
   - **`forecast_delivery`** is a numpy 2.5.5 seeded Monte Carlo (20k samples) built from
     `scenario_alpha.json → schedule_model`: submittal prep, A/E review, resubmittal probability,
     triangular manufacturing with a slip-widened tail, and transit. It branches on `lead_time.basis`
     (E-25) and gives P50/P80/P95, P(on time), float at P80 and Spearman drivers.
     `tools/compute_ground_truth.py` is the **reference spec**: read it, but never import it.
   - **`critical_path`** and **`impact_on_successors`**: CPM in networkx 3.7.
2. **Systems of record.** Each owns its own DB file, built from the matching block of
   `contracts/connectors.sql`, and each is seeded **deterministically from `fixtures/scenario_alpha.json`**
   by its own `seed.py`:
   - **ERP:** vendors V-A..V-D prequalified for 26 23 00, with **V-X absent**; budget; items.
   - **Schedule:** 60 P6-shaped tasks with `PR-SWGR-2A-DLV` FINISH_ON_OR_BEFORE 2027-12-01.
   - **Submittal log:** 40 rows, 9 overdue by more than 7 days across 5 parties.
3. **`mcp-email`** wraps `SandboxMail` **as is** (any change to it goes through the coordinator):
   - `send_email` and `lookup_send` are idempotent on `idempotency_key`;
   - `list_inbound` uses a cursor;
   - `sim/vendor_bot.py` plays scripted replies on a sim clock, re-delivers a Message-ID (dup test) and
     injects 503s.
4. **`mcp-erp`**: all 8 tools.
   - `create_po_draft` is **DRAFT only**, with `UNIQUE(idempotency_key)`, requires `hitl_approval_id`, and
     there is no `issue_po` anywhere (`po_commits = 0`).
   - `void_po` is the compensation.
   - `update_submittal` honours DRAFT/COMMIT.
5. **`mcp-vault`**: `vault_put`, `vault_get`, `vault_versions` and `vault_supersede` on `BlobStore` plus an
   artifacts index. `vault_supersede` keeps the `supersedes` chain.
6. **`mcp-schedule`**: `get_task`, `need_date`, `get_schedule` and `propose_update` (a DRAFT proposal keyed
   by task and forecast hash).
7. **`mcp-vendor-intel`** is read-only. It is derived from ERP history plus a local SAM-like registry
   fixture, and **returns only sourced records**: an unknown name gives `found=false`, never a generated
   vendor.

## Done when (all automated)
- T-09, in an `evals/` test against `ground_truth.json`:
  - percentiles equal the oracle **exactly** with the fixture seed;
  - P(on time) is within ±0.005 (V-A 0.62, V-B 1.00, V-C 1.00);
  - V-A's P80 lands 12 days after the need date.
- **Never invent vendors (acceptance test):** every outbound recipient resolves to an ERP `vendors` row,
  V-X is never contacted, and `vendor_intel` refuses unknown names.
- Idempotency, tested on the real DB files:
  - calling `send_email`, `create_po_draft` and `propose_update` twice with the same key gives one row;
  - `lookup_send` / `lookup` finds a send made before a simulated crash;
  - each `LedgeredConnector` adapter passes the protocol contract, `act` then `lookup`.
- The MCP e2e tests are green for all six servers (README rule 6). Seeds are byte-identical on re-run.
