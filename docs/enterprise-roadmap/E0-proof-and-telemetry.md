# E0: Proof-export fixes, operational trace correlation, and honest cost reporting

Wave: **A (Start immediately)**
Dependencies: **None**
Features covered: **63, 66, 67** (fixes confirmed audit defects **C-06** and **C-07**)

## Owned files

- `packages/amber_harness/src/amber_harness/proof_export.py`
- `scripts/proof_export.py`
- `packages/amber_harness/src/amber_harness/telemetry.py`
- `evals/test_e0_proof_and_telemetry.py` (new)

## Problem statement

1. **C-06 (Feature 63):** `proof_export.py` compares all rows in shared provider SQLite databases (`mail.db`, `erp.db`) against only the single target job's `effects_ledger`. When two jobs share provider databases (as in `scripts/demo.py`), each job's export falsely reports the other job's effects as unledgered orphans.
2. **C-07 (Feature 63):** `proof_export.py` groups chase emails by `(connector, action, vendor=null, phase=chase)` and flags five distinct recipient sends as duplicate effects.
3. **Feature 66:** Operational traces do not emit a unified correlation view joining `job_id`, `node_id`, `specialist_call_id`, `approval_receipt_id`, and `provider_effect_id`.
4. **Feature 67:** Model usage and cost summaries must explicitly report `MEASURED`, `UNAVAILABLE`, or `INCONCLUSIVE` with model ID, run count, and pricing source, never collapsing missing pricing into `$0.00`.

## Implementation plan

1. **Job-scoped ownership in `proof_export.py`:**
   - Query the global `effects_ledger` across all jobs to classify every provider row into one of three buckets: `owned_by_target_job`, `owned_by_other_job`, or `unledgered_orphan`.
   - Never classify another job's ledgered effect as an orphan. Still fail loudly if any provider row has no matching committed row in the global `effects_ledger`.
2. **Logical-action identity in `proof_export.py`:**
   - Compute logical-action identity from `(connector, action, party_or_recipient_set, phase, target_ref)`.
   - Distinct recipient sets in `chase` pass cleanly; two separate effects with different idempotency keys targeting the same logical action still fail as duplicates.
3. **Unified trace correlation in `telemetry.py`:**
   - Add a `build_trace_bundle(store, job_id)` helper that links job events, specialist spans, approval tickets/receipts, and ledger/provider effects by `trace_id` and `correlation_id`.
   - Export the trace bundle alongside proof JSON.
4. **Honest usage/cost reporting in `telemetry.py`:**
   - Emit structured cost status (`MEASURED`, `ESTIMATE`, `UNAVAILABLE`, `INCONCLUSIVE`) per provider/model and job total, naming the pricing table version and missing-cost reason when not measured.

## Acceptance criteria

- Running proof export on two jobs sharing `mail.db` and `erp.db` reports `0` false orphans and `0` false duplicates while distinguishing `owned_by_target_job` vs `owned_by_other_job`.
- Injecting a genuinely unledgered row into `mail.db` or duplicating a chase to the same recipient under a new idempotency key causes proof export to flag the defect.
- `build_trace_bundle` returns complete joined chains for every committed effect in a job.
- Missing pricing or replay runs report `UNAVAILABLE` / `INCONCLUSIVE` explicitly instead of `$0.00` measured.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e0_proof_and_telemetry.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
