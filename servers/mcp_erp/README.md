# mcp-erp

Sandbox ERP system of record behind the `mcp-erp` contract tools (`list_vendors`, `get_budget`, `create_rfq`, `record_quote`,
`create_po_draft`, `void_po`, `list_submittals`, `update_submittal`). **DRAFT only: there is no tool or code path that issues a PO.**

```
python -m mcp_erp seed  --db var/erp.db                       # deterministic, from fixtures/scenario_alpha.json (no-op if seeded)
python -m mcp_erp serve --db var/erp.db --blob-dir var/blobs --port 8722
env fallbacks: AMBER_ERP_DB, AMBER_BLOB_DIR, AMBER_FIXTURE
```

`serve` seeds an empty DB and never reseeds an existing one. Vendors V-A..V-D (prequalified for `26 23 00`, `rfq_email` =
`rfq@<vendor-slug>.sandbox.invalid`); V-X is never a row. 40-row submittal log anchored on 2027-03-01 (9 open, >7 days overdue,
5 parties: `party = responsible_vendor_id or ball_in_court`).

## Engine adapter (`LedgeredConnector`): `mcp_erp.connector.ErpConnector` (in-process) or, over HTTP

| ledger `act(action, args, key, mode)` | MCP tool | args | `external_ref` |
|---|---|---|---|
| `create_po_draft` | `create_po_draft` | tool args + `idempotency_key=key` | `result.po_number` |
| `create_rfq` | `create_rfq` | tool args | `result.rfq_id` |
| `record_quote` | `record_quote` | tool args | `result.quote_id` |
| `void_po` | `void_po` | `{po_number, reason}` or `{create_idempotency_key, reason}` | `result.po_number` |
| `update_submittal` | `update_submittal` | tool args + `mode` | `result.submittal_id` |

Use `lookup_effect` with `action` and `idempotency_key` to reconcile a recorded ERP write. A miss returns
`{"found": false}`. A hit includes the ERP identifier as `external_ref` and the current status for a PO.
