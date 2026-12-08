# Amber production and long-running work roadmap

Amber should keep a construction job moving across delays, revisions, outages, and restarts, while keeping a person in control of consequential actions. A release is ready for a customer pilot when an operator can deploy it, sign in, connect authorized systems, complete a supported job, recover interrupted work, and restore its records without losing unresolved effects.

This roadmap extends the [enterprise roadmap](../enterprise-roadmap/README.md). Existing modules count as delivered code, not automatically as verified product outcomes. Release evidence must identify the source revision, configuration, inputs, command, observed records, and remaining limits. No ranking or production guarantee follows from a feature checklist.

## Definition of done

The release candidate must satisfy these observable gates:

1. Production startup refuses missing identity, unsafe authentication, simulated clocks, evaluation fixtures, unconfigured required services, and malformed operational limits before accepting jobs.
2. An administrator provisions a fresh installation without writing a secret into source, logs, a browser bundle, or a world-readable file.
3. A browser operator signs in at runtime. The server derives identity, project access, permissions, and audit attribution from the credential.
4. Unauthenticated clients cannot list jobs, inspect evidence, approve work, or access MCP tools. Cross-project and cross-company requests remain denied.
5. Readiness becomes unhealthy when the scheduler stops, storage fails, free space is below the configured minimum, or a required service is unavailable. Public probes reveal no customer records.
6. A first-class connected demonstration covers delayed evidence, a reminder, escalation, a revised quote, stale-approval invalidation, an outage, a real process stop and restart, and a final draft-order handoff. Its exported records prove the expected effects and identify all simulation and scripted approval.
7. Cancellation, retries, receipt expiry, unknown external outcomes, and changed instructions preserve the ledger and require new approval when the approved packet changes.
8. Backup, restore, migration, and rollback preserve pending approvals, receipts, waits, blobs, identities, and unresolved external effects. A restored installation completes a concrete job without repeating a confirmed action.
9. A container release runs without root, preserves state outside the image, uses one active owner per SQLite store, serves the browser and APIs under one origin, and shuts down child processes cleanly.
10. A release command and CI exercise source generation, invariants, behavior, frontend compilation, configuration validation, and the supported deployment path. Live acceptance is reported separately.

## Delivery sequence

| Phase | Deliverable | Acceptance evidence | State |
|---|---|---|---|
| P0 | Baseline and decision log | Pre-change production behavior recorded; existing connected run and recovery checks identified | Done: `.audit/production-baseline.json` |
| P1 | Strict production profile and bootstrap | Invalid configuration exits before bind; generated files are private; no default administrator secret | Done; see [record](IMPLEMENTATION.md) |
| P2 | Runtime browser authentication | Sign-in checks the real identity API; logout removes the credential; browser build contains no credential | Done; Chromium flow verified in the container at `34e511b` |
| P3 | Health, operations, and graceful lifecycle | Scheduler, disk, DB, and required-service faults change readiness (503 -> 200); shutdown awaits cancelled work | Done; `evals/test_readiness_faults.py`, `evals/test_production_profile.py`, graceful container stop at `34e511b` |
| P4 | Deployable release | Nonroot container, persistent state, same-origin ingress, configuration preflight, documented TLS, secrets, and `AMBER_MCP_ALLOWED_HOSTS` host allowlist | Delivered; configured ingress verified with synthetic input at `34e511b` (`AMBER_MCP_ALLOWED_HOSTS` not yet exercised by a dedicated test) |
| P5 | Connected reliability demonstration | Reproducible 14-step run, 12-scenario disruption suite, job story view/export, and provider/ledger checks across simulated days and process restarts | Done for synthetic/sandbox paths: `scripts/reliability_demo.py`, `docs/production/disruption-scorecard.md` (12/12 PASS twice), `evals/test_job_story.py` |
| P6 | Release verification | CI and local release commands fail on unsafe settings or broken behavior | Delivered at `34e511b` (`scripts/qualify_release.py` not yet re-run post-`34e511b`); CI workflow written, not yet run on GitHub |
| P7 | Customer acceptance | Actual mailbox, approver, system of record, notification channel, and live model runs pass the acceptance protocol | NOT VERIFIED: dry-run mail only ([LIVE_MAIL.md](LIVE_MAIL.md)); live models tracked in [LIVE_RUNS.md](LIVE_RUNS.md) |

P1 through P6 are implementation work in this repository. P7 requires actual provider access and explicit real-world test recipients. An unattended code change cannot establish provider permissions, legal retention requirements, or business authorization.

## Done (verified in local and synthetic paths)

These items from the backlog are verified against local SQLite stores, sandbox connectors, or dry-run simulators. Live customer acceptance (P7) remains separate.

### Durable execution and recovery (done)

- Persist job goals, deadlines, budgets, context, active plan, waits, approvals, effects, and explicit completion criteria (`packages/amber_harness`, `evals/test_reliability_demo.py`).
- Recover the original job and actor context after process death; keep the logical action key stable across retries and restarts (`evals/test_t01_kill9_resume.py`, `evals/test_54_actor_context_http.py`, `scripts/reliability_demo.py`).
- Test process death before dispatch, after provider acceptance, before ledger commit, and during reconciliation on sandbox/dry-run connectors (`scripts/reliability_demo.py`, `evals/test_t01_kill9_resume.py`, [LIVE_MAIL.md](LIVE_MAIL.md)).
- Preserve receipts and their expiry across restart; expired or superseded approvals cannot release an action (`evals/test_reliability_demo.py`, `evals/test_r1_dispatch_gate.py`, `evals/test_approval_delegation.py`).
- Invalidate affected outputs, approvals, and downstream steps after source revisions while preserving unaffected work and retaining older arrivals as `STALE` (`evals/test_t03_rev_b_invalidation.py`, [disruption-scorecard.md](disruption-scorecard.md)).
- Detect duplicate emails, out-of-order revisions, late replies, and ambiguous replies in the 12-scenario disruption suite, scoring **12 PASS, 0 FAIL** twice ([disruption-scorecard.md](disruption-scorecard.md)).
- Support safe cancellation (`evals/test_kaya_kill.py`), documented recovery runbook ([OPERATIONS.md](OPERATIONS.md)), and single-owner SQLite operation.

### Planning and judgment (done)

- Route unfamiliar goals with no template to the adaptive planner by default when `AMBER_LLM_PROVIDERS` is set, showing missing information or `CAPABILITY_GAP` before execution (`evals/test_unfamiliar_goal_connected.py`, [UNFAMILIAR_GOALS.md](UNFAMILIAR_GOALS.md)).
- Make plans explain required systems, reads, writes, waits, limits, completion evidence, and approval gates ([UNFAMILIAR_GOALS.md](UNFAMILIAR_GOALS.md), `apps/mission_control/src/panels/Story.tsx`).
- Validate generated plans deterministically against tool schemas, authority (RBAC + mandates), available services, budget, node limits (max 60 nodes, fan-out 8, 5 loop iterations, 90-day waits, max 8 revisions), and allowed effects ([UNFAMILIAR_GOALS.md](UNFAMILIAR_GOALS.md)).
- Replan when evidence changes without altering dispatched effects or reusing stale approvals (`evals/test_t03_rev_b_invalidation.py`, `scripts/reliability_demo.py`, [disruption-scorecard.md](disruption-scorecard.md)).
- Support bounded loops, deadline-aware reminders, **approver delegation** (48 h timeout to backup approver), and ownership escalation (`evals/test_approval_delegation.py`, `scripts/reliability_demo.py`).
- Surface conflicting specialist conclusions and missing evidence as escalation tickets until resolved (`missing_certificate`, `ambiguous_reply` in [disruption-scorecard.md](disruption-scorecard.md); `README.md`).

### Construction outcomes (done for synthetic fixtures)

- Chase submittals through verified replies, log updates, and schedule exposure (`evals/test_job2_late_submittals_e2e.py`).
- Prepare and distribute approved RFQs while preserving communication history and attachment versions (`scripts/reliability_demo.py`).
- Extract native PDF, scanned PDF (OCR), spreadsheet, and email quote formats with source anchors (`evals/test_t04_docs_anchors.py`).
- Compare scope, exclusions, lead times, schedule exposure, and vendor price vs. leveled comparison cost, enforcing budget and date constraints before approval (`evals/test_t05_leveling_oracle.py`, `evals/test_t06_compliance_oracle.py`, `evals/test_r1_dates_award.py`).
- Gate DRAFT PO creation behind exact-packet approval and re-open approval if price changes after approval (`scripts/reliability_demo.py`: Revision C +USD 6,500 copper surcharge moves V-B from USD 1,294,350 to 1,300,850).

### Identity and application security (done)

- Require authenticated users, project roles, tenant isolation, attributable approvals, revocable credentials, and project mandates (`evals/test_production_lifecycle.py`, `evals/test_production_profile.py`).
- Keep secrets encrypted in the credential vault with key rotation, revocation, and OAuth token refresh (`apps/amberd/src/amberd/identity/vault.py`, `apps/amberd/src/amberd/connectors.py`).
- Refuse open or static-token authentication in production; apply browser origin/host checks, request limits, security headers, and non-compiled tab-scoped sessions (`apps/amberd/src/amberd/production.py`, `apps/mission_control/src/SessionGate.tsx`, `deploy/`).
- Treat emails and documents as untrusted data; enforce file limits (9 MiB edge limit), MIME magic-byte checks, `RecipientPolicy` ERP allowlists, and `SUBMITTING` uncertain-send handling (`apps/amberd/src/amberd/rest.py`, `servers/mcp_email/src/mcp_email/live.py`).

### Operator workspace (done)

- Provide runtime sign-in, project selection, plain-language intake, plan review, exception queue, exact approval packets, live activity, and stop controls (`apps/mission_control`).
- Explain why a job is waiting, who owns the next action, reliability incidents, and full simulated-day recovery via the **Story** tab and offline HTML export (`apps/mission_control/src/panels/Story.tsx`, `scripts/export_story.py`, `evals/test_job_story.py`).
- Provide searchable evidence, PDF highlight viewer, proof export (`scripts/proof_export.py`), and **Usage & spend** dashboard (`apps/mission_control/src/panels/Usage.tsx`).

### Integrations and operations (done locally)

- Pin MCP contracts, propagate trace identity, and read remote tokens from `bearer_token_env` ([OPERATIONS.md](OPERATIONS.md)).
- Enforce model and project budgets, rate limits, CLI concurrency (`2`) and timeouts, and revision ceilings ([UNFAMILIAR_GOALS.md](UNFAMILIAR_GOALS.md), `apps/amberd/src/amberd/production.py`).
- Capture exact CLI tokens (`claude_code` `modelUsage` and `codex_cli` `turn.completed`/rollouts), separate billed/imputed/reported/replay/unpriced usage, track cache savings and 1-hour cache writes, and support admin price overrides with automatic LiteLLM list prices ([USAGE_API.md](USAGE_API.md), [USAGE_SOURCES.md](USAGE_SOURCES.md), [PRICING_SOURCES.md](PRICING_SOURCES.md)).
- Monitor scheduler stall (`30` s default), storage failure, low free disk (`128` MB default), required MCP services, stalled jobs, failed nodes, and overdue decisions (`evals/test_readiness_faults.py`, `apps/mission_control/src/panels/Reliability.tsx`).
- Supply container deployment, Caddy TLS example, secret-file instructions, and backup/restore/upgrade/rollback runbooks (`deploy/README.md`, [OPERATIONS.md](OPERATIONS.md)).

## Remaining backlog

Items below are unbuilt, tested only in dry run or replay, or require live customer systems (P7).

### Durable execution and recovery

- Build an operator-release tool for a live-mail `SUBMITTING` row stuck on a provider that never files Sent copies ([LIVE_MAIL.md](LIVE_MAIL.md)).
- Test lost wakeups and delayed provider visibility against live external systems rather than sandbox clocks.
- Support compensation proposals alongside cancellation and partial outcomes.
- Design and failure-test distributed storage and fencing if multi-host availability is ever needed beyond single-owner SQLite.

### Planning and judgment

- Add business calendars for deadline-aware reminders and escalations.
- Complete live evaluation of unfamiliar goals on the 8 held-out scenarios without changing prompts or templates ([LIVE_RUNS.md](LIVE_RUNS.md)).
- Live model cost table: see docs/production/LIVE_RUNS.md
- Publish aggregate abstention, handoff, failed-job, and human-intervention evaluation reports alongside per-run story exports.

### Construction outcomes

- Support real PO issuance (beyond `DRAFT` handoff), supplier acknowledgments, quantity changes, shortages, partial deliveries, and live ERP record updates.

### Identity and application security

- Support verified OIDC for company sign-in, SAML, enterprise user provisioning, and administrator ownership transfer.
- Add a dedicated automated test for `AMBER_MCP_ALLOWED_HOSTS` enforcement (`HOST_NOT_APPROVED`) in `apps/amberd/src/amberd/connectors.py`.
- Add inbound attachment quarantine / malware scanning and review browser automation if ever added.

### Operator workspace

- Add UI queues for quarantined events and failed ingest, and route overdue escalations through verified external notification channels.
- Verify whether the Usage page displays spans when `amberd` is pointed at a `live_model_runs.py` run store ([LIVE_RUNS.md](LIVE_RUNS.md)).
- Expand real-backend UI tests for loading, offline, stale, retry, and recovery states across all panels.

### Integrations and operations

- Verify `mcp_email.live` against two real mailboxes (Gmail `Message-ID` / `X-Amber-Key` preservation, `[Gmail]/Sent Mail` sync latency; currently dry-run only in [LIVE_MAIL.md](LIVE_MAIL.md)).
- Connect and qualify real customer ERP, schedule, document, and notification systems (no production Procore or SAP adapter exists; Gmail/Outlook/Slack/Jira/Linear connectors are mock/sandbox verified only).
- Declare source freshness, last successful synchronization, and provider-specific delivery limits, plus ambiguous-match quarantine.
- Establish customer-specific encrypted backup storage, key escrow, RTO/RPO targets, retention/deletion policy, DNS, incident response, and support SLAs.
- Run the CI workflow (`.github/workflows/production.yml`) on a hosted runner and re-run `scripts/qualify_release.py` on current HEAD.

## Release and evidence policy

Use `VERIFIED`, `NOT VERIFIED`, or `INCONCLUSIVE` for each acceptance gate. Record exact commands and inspect resulting state. Passing a synthetic test verifies that scenario and its connector contract. It does not prove an external service has identical delivery semantics.

The [implementation record](IMPLEMENTATION.md) will list completed changes, commands, and open acceptance work. The append-only decision trail is `.audit/production-readiness.tsv`. The frozen implementation blueprint remains unchanged.
