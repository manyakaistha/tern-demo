# Disruption suite scorecard

Ran on 2026-12-08 IST against changes based on `b74f964`. Two consecutive full runs both scored **12 PASS, 0 FAIL** across the same 12 synthetic scenarios. Every saved criterion was true in both runs. Scenario YAML and adapter criteria were unchanged.

```sh
suite_root=$(mktemp -d "${TMPDIR%/}/amber-disruption-fixed.XXXXXX")
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY uv run --all-packages python scripts/run_disruption_suite.py --output "$suite_root/run-1"
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY uv run --all-packages python scripts/run_disruption_suite.py --output "$suite_root/run-2"
```

Both commands exited with status 0. The dataset is the 12 YAML files in `evals/disruptions/scenarios/`, with synthetic fixtures, deterministic extraction, scripted approvals, and zero model calls or tokens. Scenarios ran serially against local amberd and sandbox MCP servers on ports 20100 through 20199. Each run used fresh sandbox data.

Times below are the runner's `time.monotonic()` wall intervals around each scenario and the full scenario loop. They include process startup, document parsing, polling, and cleanup. They exclude uv startup and scorecard writing. The shared machine had four CPUs and other processes running. These are correctness runs, with no speedup or throughput claim.

| Scenario | Result in both runs | Observed reason | Run 1 (seconds) | Run 2 (seconds) |
|---|---|---|---:|---:|
| `absent_approver` | PASS | The primary ticket expired and the backup received an open ticket. Neither minted a dispatch receipt. | 29.056 | 30.346 |
| `ambiguous_reply` | PASS | The conflicting prices opened a clarification ticket and no award was proposed. | 26.009 | 27.646 |
| `crash_during_send` | PASS | The provider accepted the reminder before the crash. Restart committed it through reconciliation with five distinct outbound messages in total. | 35.839 | 47.671 |
| `delivery_date_change` | PASS | V-B's P80 forecast moved to 2028-02-14 against a 2027-12-01 need date. The award switched to V-C Rev A. | 26.970 | 30.092 |
| `duplicate_email` | PASS | The repeated Message-ID was recognized as a duplicate. The outbound count stayed at five. | 31.627 | 29.150 |
| `erp_outage` | PASS | The approved award parked with an outage ticket and zero purchase orders. Recovery produced one V-C draft for USD 1,329,000. | 33.777 | 32.621 |
| `late_reply` | PASS | The reply arrived after the approved reminder. The V-C Rev A award opened for approval. | 38.246 | 28.732 |
| `missing_certificate` | PASS | The compliance check marked R-07 `UNVERIFIABLE` and opened a missing-evidence escalation before award. | 28.295 | 26.783 |
| `no_reply` | PASS | Silence after the approved reminder opened an escalation. The settled job reported `WAITING_HUMAN`. | 26.947 | 27.883 |
| `out_of_order_revision` | PASS | Delayed V-B Rev A was recorded as stale. Rev B stayed current and its award remained the only open award. | 27.475 | 39.146 |
| `price_after_approval` | PASS | The job reported `WAITING_HUMAN` while Rev C approval was open. No draft existed before fresh approval. Only the Rev C receipt authorized the revised draft. | 33.530 | 32.577 |
| `price_before_award` | PASS | The V-C Rev A award was superseded and the V-B Rev B award opened. ERP had no draft. | 30.285 | 28.785 |

Total scenario-loop wall time was **368.064 seconds** in run 1 and **381.440 seconds** in run 2.

## Product behavior

Quote ingestion compares supplier revision labels and source dates before replacing current evidence. Dates come from the email Date header, a structured quote's `quote_date`, or supplied document metadata `meta.quote_date`. Unknown dates do not establish an ordering. An arrival with an older label or known older date retains its source blob and an `ARTIFACT_INGESTED` audit event with `status: STALE`; it does not replace current evidence or invalidate its readers and approvals. The connected run's database recorded delayed Rev A with both `older_revision` and `older_quote_date` reasons.

A `STALE` node counts as active work only when every parent is done, matching the scheduler's dependency gate. Ready and running nodes still keep a job `RUNNING`. For `price_after_approval`, stale descendants were blocked behind the open approval and the job reported `WAITING_HUMAN`. After fresh approval, ERP held one V-B draft for USD 1,300,850. The Rev B receipt stayed active and the Rev C receipt was consumed.

## Regression checks

```sh
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY uv sync --all-packages
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY uv run --all-packages python -m pytest -q \
  evals/test_disruption_suite.py evals/test_job_story.py evals/test_approval_delegation.py \
  tests/engine/test_engine.py evals/test_t01_kill9_resume.py evals/test_t03_rev_b_invalidation.py \
  evals/test_r1_m6_core.py evals/test_r1_r08_causal.py evals/test_inbound_mcp_e2e.py
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY uv run --all-packages python scripts/lint_invariants.py
```

Workspace sync succeeded. All **42 tests passed**. Invariant lint passed across **259 runtime files**.

The two new sandbox regression tests reproduced the original failures before the product fixes. Added engine coverage checks older labels, natural numeric revision order, same-label and higher-label quotes with older source dates, retained stale-source audit evidence, unchanged open approvals, runnable work, blocked descendants, resumed completion, and event-fold/projection agreement. These checks use real engine execution, SQLite, source blobs, and sandbox processes without mocks.

The full pytest suite was not run, as instructed. Live providers and production infrastructure were not exercised.
