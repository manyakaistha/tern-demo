# Architecture

This document describes Amber Computer as built on `main` at the `wave4-done` tag. It was written against `8962ce1` and updated after the web app (#15, now branded Tern; formerly Mission Control), the demo runner (#16) and the #18 review fixes merged. I checked it against the code. Where the code and `kaya-track01-blueprint/IMPLEMENTATION_BLUEPRINT.md` disagree, the code is the reference and the gap is called out in a "Gap" note. Test status and open items are tracked in `PROGRESS.md`.

## 1. Summary

Amber Computer is a durable job runner for construction procurement. A caller gives `amberd` a plain-English goal through the inbound `amber-computer` MCP server. `amberd` instantiates a shipped YAML template into a DAG of typed nodes (the demo seeds `goal_overrides`; free-text goals are not compiled by a model today), runs the nodes on a single asyncio scheduler, and stores every state change as an event in a SQLite WAL database (`harness.db`). Nodes call specialist MCP servers for parsing, bid leveling, spec compliance and schedule risk. They call connector MCP servers for email, ERP, vault and schedule effects. Every outbound effect passes through an idempotency ledger, so a retried effect reuses its stored key. The kill tests cover two crash windows, after the `PREPARED` row is written and after the connector call returns (`chaos.maybe_kill` in `ledger.py`, `evals/test_t01_kill9_resume.py`). In both, resume sends one email per vendor. Other crash points are not tested. When a vendor sends a revised quote, a graph-derived invalidation marks only the nodes that read the old quote as stale. Numbers, dates and rankings come from deterministic Python. Language models only read cited text, and every cited claim is re-verified against parser anchors before a report is marked final.

Two job types run on this engine. `procure_package` is the 480 V switchgear flow, from RFQs to an approved ERP PO draft. `chase_late_submittals` sends one approved follow-up per late-submittal party (`config/templates/`).

## 2. Components

```mermaid
flowchart LR
  subgraph Callers
    AMB["Amber / Claude Desktop / MCP Inspector"]
  end
  subgraph AMBERD["amberd, one process (apps/amberd)"]
    AUTH["BearerAuth (auth.py)"]
    IN["Inbound MCP server amber-computer (server.py)"]
    ENG["Engine scheduler (engine.py)"]
    POOL["McpEndpoint pool: pin, timeout, breaker (mcp_pool.py)"]
    ST[("harness.db, SQLite WAL (store.py)")]
  end
  subgraph SPEC["Specialist MCP servers, stateless"]
    DP["mcp-doc-parser"]
    BL["mcp-bid-leveler"]
    SC["mcp-spec-compliance"]
    SR["mcp-schedule-risk"]
  end
  subgraph CONN["Connector MCP servers, own their DB"]
    EM["mcp-email, mail.db"]
    ERP["mcp-erp, erp.db"]
    VA["mcp-vault, vault.db"]
    SCH["mcp-schedule, schedule.db"]
    VI["mcp-vendor-intel"]
  end
  MC["Tern web app: /api REST + SSE"]

  AMB -->|"Streamable HTTP or stdio"| AUTH --> IN
  IN --> ST
  ENG <--> ST
  ENG --> POOL
  POOL -->|"read-only calls"| SPEC
  POOL -->|"ledgered effects and reads"| CONN
  MC -.->|"reads through /api, writes via MCP tool handlers"| IN
```

Tern, the web app (formerly Mission Control), lives in `apps/mission_control` (Vite, React, TypeScript). Its pages are Ask Tern (chat and voice), Inbox, Jobs, Activity and Settings. Its server side is `apps/amberd/src/amberd/rest.py`, mounted under `/api` in the same Starlette app as the MCP endpoint, so `BearerAuth` covers it. Per that file, reads go through `engine.store.read`, and the routes are `/jobs`, `/jobs/{id}` with `dag`, `nodes/{node_id}`, `events`, `hitl`, `ledger`, `artifacts`, `citations`, `telemetry`, `stream` (SSE) and `reports/{kind}`, plus `/artifacts/{id}/blob`, `/economics` and `/economics/report`. Later work added `/jobs/{id}/kill`, `/activity` (with an SSE stream), `/assistant/*` (chat, voice transcription, talkback) and `/workspace/*`, in `activity.py`, `kill.py`, `assistant_api.py` and `workspace_store.py`. Writes (`POST /hitl/{id}/resolve`, `/jobs/{id}/steer`, `/jobs/{id}/external-events`) call the registered inbound MCP tool handlers, so contract validation and `STALE_NONCE` behave as for MCP callers. It was verified in a browser against a live `amberd`, including the hard-kill/resume and Rev B flows driven by `scripts/demo.py`.

Process model, from `apps/amberd/src/amberd/cli.py` (`serve`):

- `amberd` is the only writer to `harness.db`. `HarnessStore` (`packages/amber_harness/src/amber_harness/store.py`) takes an OS lock on `<db>.owner.lock` (`msvcrt.locking` on Windows, `fcntl.flock` elsewhere). A second owner raises `StoreLocked`. The kernel drops the lock when the owner dies, so a restart takes over at once.
- `HarnessStore` extends `SqliteActor` (`packages/amber_connectors_sdk/src/amber_connectors_sdk/sqlite_actor.py`), one thread that owns the connection. Its pragmas are `journal_mode=WAL` and `synchronous=FULL`.
- Specialists and connectors are separate processes. `config/servers.yaml` lists ten endpoints on ports 8711 to 8714 and 8721 to 8726. All ship with `enabled: false`. `endpoints_from_config` in `outbound.py` builds a `McpEndpoint` only for enabled entries.
- If `mcp-email` is not enabled, `amberd` falls back to an in-process `SandboxMail` (`packages/amber_connectors_sdk/src/amber_connectors_sdk/sandbox_mail.py`).
- `amberd` removes the `procure_package` template at boot unless all seven servers in `PROCUREMENT_SERVERS` (`outbound.py`) are enabled.
- Contracts live in `packages/amber_schemas/src/amber_schemas/contracts/` as `tools.schema.json`, `envelope.schema.json`, `harness.sql` and `connectors.sql`. Pydantic models are generated by `scripts/codegen.py`, and `make verify` checks for drift.

Gap: the blueprint lists a `mcp-notify` server. The REST and SSE layer exists (`rest.py`, see above), but `servers/` has no `mcp_notify` directory. The `servers/mcp_notifications` package is a notifier library (Slack, Teams, webhook), not an MCP server. The `mcp-notify` contract and its `servers.yaml` entry exist, with nothing serving them. The blueprint also lists `fold.py`, `checkpoints.py`, `scheduler.py`, `leases.py`, `invalidation.py`, `hitl.py` and `policy.py`. In the code those functions live in `core.py`, `engine.py` and `events.py`.

## 3. Life of a job

1. Create. The `create_procurement_job` tool (`apps/amberd/src/amberd/server.py`) calls `parse_goal` (`packages/amber_harness/src/amber_harness/planner/goals.py`). It picks a job type with local keyword rules, plus an optional model classification when `AMBER_LLM_PROVIDERS` is set. A model-proposed field is kept only if `_grounded` finds it in the goal text. An ungrounded field goes to `unresolved_fields`. The result must validate against the `GoalSpec` contract.
2. Plan. `compile_template` (`templates.py`) expands `config/templates/<job_type>.yaml`. It substitutes parameters, expands `for_each` over `vendor_pool`, resolves `after` edges and calls `validate_plan` (`graph.py`) to reject cycles. With `dry_run=true`, every side-effecting node type gets `mode: DRAFT`. A missing template parameter becomes an unresolved field and no plan is submitted. `Engine.submit_plan` persists `PLAN_COMPILED`, `dag_nodes` and `dag_edges` in one transaction.
3. Approve the plan. The first node is a `hitl.approval` node (`hitl_plan`). The tool result carries `plan_hitl_id`. Nothing is sent until a human resolves it.
4. Run nodes. `Engine._tick` expires timers, claims READY nodes with `core.claim_ready` and starts one asyncio task per node, up to `fanout=4`. `_run_node` calls the handler and gets a JSON object back. It writes the object to the blob store under its sha256, then commits via `core.complete_node`.
5. Wait. A node that needs outside input calls `ctx.wait_for` or `ctx.ask_human`, which raise `Suspend`. `core.suspend_on_wait` parks the node as WAITING, re-checks the log in the same transaction, and wakes it at once if the event already arrived. The `procure_package` template waits on `document_uploaded` for the procurement context, and on `vendor_email` per vendor.
6. Events arrive. `submit_external_event` runs `core.submit_external_event`, one transaction that dedupes on `dedupe_key`, appends the event, ingests artifacts, runs invalidation and wakes matching waits.
7. Evaluate. The `procurement.quote` handler (`EvaluateQuote`, `outbound.py`) calls `mcp-doc-parser` (`parse_email`, `parse_document`, `parse_xlsx`), then `mcp-bid-leveler.extract_quote`, then `mcp-spec-compliance.check_compliance`. `procurement.forecast` calls `mcp-schedule-risk.forecast_delivery`. The `level_bids` node calls `mcp-bid-leveler.level_bids`.
8. Recommend. The `Recommend` class (`packages/amber_harness/src/amber_harness/outbound.py`, registered as node type `decide.recommend`) ranks bids in Python. A vendor is ineligible if it is excluded, has a `CRITICAL_NON_COMPLIANCE` or `UNVERIFIABLE` finding, has a P80 delivery date after the need date, or exceeds `budget_cap_usd`. The cheapest eligible leveled bid wins.
9. Approve the award. `ApproveAward` calls `ctx.ask_human` with trigger `IRREVERSIBLE_ACTION`. Rejection raises `NodeRejected`, which fails the node without retry.
10. Effect. `DraftPurchaseOrder` calls `ctx.side_effect("erp", "create_po_draft", ..., mode="DRAFT")`. The agent has no tool that issues a PO.
11. Report. `get_verified_report` (`reports.py`, `verified_report`) builds `bid_tab`, `compliance_matrix`, `risk_register`, `award_packet` or `status_report`. See section 6.

The `chase_late_submittals` template follows the same path through the `submittals.*` handlers in `submittal_nodes.py`. The as-of date and overdue threshold arrive as an uploaded artifact, so no node reads the wall clock.

HITL tickets (`hitl_requests`) carry a `decision_nonce`. `core.resolve_hitl` compares it with `secrets.compare_digest`. A superseded ticket or a stale nonce returns `STALE_NONCE`. A decision of `edit` takes a `constraint_patch`, which enters `apply_constraint_patch` and invalidates dependent nodes. `get_job_state` surfaces open tickets with their nonces. Tickets are resolved through the `resolve_hitl_approval` MCP tool. The web app's `POST /api/hitl/{id}/resolve` calls the same handler.

Gap: the blueprint describes event-driven expansion (`on_event`) and conditional node inserts. The templates in `config/templates/` do not use either. Vendor nodes come from `for_each: vendor_pool`, fixed at compile time. A quote revision does not add nodes. It re-runs existing ones. The blueprint's Opus-driven structural replans (a PlanSpec diff, capped at 5) are not implemented. `jobs.plan_version` is set to 1 at plan submission and nothing increments it.

Gap: the planner is a template compiler. `parse_goal` classifies and grounds fields. A goal that matches no template gets `job_type=generic`, no plan, and `job_type` in `unresolved_fields` (see the comment in `create_procurement_job`). The blueprint's `generic` planner and its Opus plan composition do not exist.

## 4. Durability

All state transitions go through `emit` in `packages/amber_harness/src/amber_harness/events.py`. One call appends a row to `event_log` and applies the matching projection changes (`apply_proj`) to `dag_nodes`, `waits`, `hitl_requests` and `jobs`. Both happen inside the caller's transaction, so a projection never differs from the log. A `dedupe_key` collision raises `DuplicateEvent`, which is how duplicate webhooks, ticket resolutions and compensations become no-ops.

### Event log, fold and checkpoints

- `fold`, `fold_apply`, `state_hash` and `projection_snapshot` (`events.py`) rebuild node, edge, ticket, wait and job-flag state from the log.
- `core.maybe_checkpoint` (`core.py`) writes a `checkpoints` row after every 50 events (`CHECKPOINT_EVERY`) and forces one on every transition to WAITING. It also runs at node completion and after each external event.
- `core.state_as_of` loads the latest checkpoint at or before a sequence number and folds the tail. Resume and time travel share it. `Engine.audit_trace` returns paged events and, with `as_of_seq`, the folded state and its hash. The MCP tool is `replay_audit_trace`.
- `core.verify_resume` asserts that checkpoint plus replay hashes equal to the live projections. `Engine.start` runs it for every non-terminal job and raises `INTERNAL` on a mismatch.

### Leases and crash reconciliation

- `core.claim_ready` sets `lease_owner` and `lease_expires_at` (now plus `lease_seconds`, default 300) and increments `attempt`.
- `Engine.start` calls `core.reclaim_running`. Any node still RUNNING belonged to a dead owner, because the new process holds the store lock. The node returns to READY with `NODE_READY` and `reclaimed_from` in the payload. The node re-runs from the start.
- Re-running is safe because reads are recorded and pure, and effects pass through the ledger.
- Optimistic commit checks. `complete_node` discards a result if the claim is no longer current (`_claim_current`, matching the attempt number), or if any read it recorded has since changed (`stale_reads`). In the second case `_requeue_stale_run` queues the node again. `suspend_on_wait` applies the same checks before opening a ticket. This closed a race, recorded in `PROGRESS.md` as W1.4, where a node invalidated mid-run committed a stale result.
- Failures. `_run_node` retries with exponential backoff (`retry_base_seconds`, capped at `retry_max_seconds`, with jitter seeded from job, node and attempt). A node is not retried after `INVALID_INPUT`, `SCHEMA_VALIDATION_FAILED`, `NodeRejected` or `PermanentRefusal`.
- Specialist outage. `_park_on_outage` in `outbound.py` converts a failed contract pin or an open circuit breaker into a `MISSING_DATA` HITL ticket. A brief transport error takes the normal retry path.

Gap: `lease_expires_at` is written and cleared, but no code reads it to reclaim an expired lease while `amberd` is running. Crash recovery works through the store lock and `reclaim_running` at boot. The blueprint's "crashed worker, lease expires, node re-runs" holds only across a process restart.

### Idempotency ledger

`packages/amber_harness/src/amber_harness/ledger.py`, function `side_effect`:

1. The key is `idem_key(job_id, node_id, action, args)`, which is `sha256(job_id | node_id | action | canonical_json(args))`.
2. `_prepare` runs in one transaction. It inserts an `idempotency_ledger` row with status `PREPARED` and emits `SIDE_EFFECT_PREPARED`. It also stores the compensation, if any. The `request_hash` of an existing key must match, or the call raises `EngineError("INTERNAL")`.
3. If the row is `COMMITTED` or `COMPENSATED`, `side_effect` returns the stored response with no call. If it is `FAILED`, it raises `PermanentRefusal`. If it is `PREPARED` from an earlier run, `side_effect` calls `connector.lookup(action, idempotency_key=key)`. A found effect becomes `COMMITTED` through `_commit` with `via=reconcile`.
4. Otherwise `connector.act(action, args, idempotency_key=key, mode=mode)` runs. The provider dedupes on the key.
5. `_commit` sets `COMMITTED`, stores `external_ref` and emits `SIDE_EFFECT_COMMITTED`.
6. A non-retryable error from the connector marks the row `FAILED` through `_fail`, so a re-run never re-sends (issue #6). A retryable error leaves the row `PREPARED`, and the retry reconciles on the same key.

The chaos hook `chaos.maybe_kill` (`chaos.py`) sends SIGKILL at `after_prepare` or `after_send` when `AMBER_CHAOS_KILL` is set. `evals/test_t01_kill9_resume.py` exercises both windows against a real subprocess. `PROGRESS.md` records one mail per vendor and a clean resume.

Connectors implement `lookup` as well as `act` (`McpLedgeredConnector`, `McpErpConnector`, `McpScheduleConnector` in `outbound.py`). Server-side, `connectors.sql` declares `idempotency_key UNIQUE` on outbound email and on ERP purchase orders.

Dispatch gate (R1-M1b, issue #22). An external effect also needs a single-use receipt. Approving a HITL ticket mints one receipt bound to the exact rendered packet (recipients, subject, body or PO terms) the approver saw and to the node it was minted for; `side_effect` claims it in the same transaction as `_prepare`, and the database enforces single use. A plan with an ungated email send gets no mail and no ledger rows. A lookup hit during reconciliation needs no receipt. Cancel and expiry invalidate the receipt. Receipt lifetime is `AMBER_RECEIPT_TTL_HOURS` (default 24, on the engine clock): an expired, unclaimed receipt re-opens a freshly rendered approval ticket instead of failing or skipping the send. Evidence: `evals/test_r1_dispatch_gate.py` (ungated plan, exact-packet binding, single use, kill after prepare, cancel and expiry, in-flight invalidation) and `evals/test_r1_days_scenario.py::test_expired_receipt_reopens_a_fresh_approval_and_sends_exactly_once`. The DRAFT PO carries the vendor's quoted price (`evals/test_r1_dispatch_gate.py::test_po_effect_carries_the_vendor_quote_price_not_the_leveled_total`); the award ticket shows vendor price, owner adders and leveled total as three figures (`evals/test_r1_dates_award.py`: $1,294,350 + $24,000 = $1,318,350 for V-B Rev B).

Compensation. `Engine.cancel_job` makes no connector call (R-32/R-33). A `COMMITTED` DRAFT row that has a provider record is left in place at the provider, and one without a record was only local state. `JOB_CANCELLED` records each draft's disposition and a ledger-derived `compensation_status` (`MANUAL_COMPENSATION_REQUIRED` when committed effects stand; `REVERSED` only when the ledger already says `COMPENSATED`).

Gap: the blueprint's `ctx.llm` and `ctx.call` do not exist on `NodeContext` (`context.py`). Handlers call `_call` in `outbound.py`, which wraps `McpEndpoint.call` in an `MCP_CALL` span.

### Cancel and user kill

`Engine.cancel_job` stops work and does not just change a status. It never sends, voids or compensates anything.

1. Once a cancel starts, the job's new dispatches are refused, and the scheduler claims no new steps for it.
2. Every running node task that is not inside `Engine.dispatching` is cancelled at once. That stops in-flight LLM calls (CLI providers kill their subprocess) and specialist MCP calls.
3. An effect already past its last receipt check is waited for, never raced. If that wait exceeds `cancel_inflight_wait_seconds`, the cancel is refused with `CONFLICT`. The stopped nodes go back to `READY` and nothing else changes.
4. One transaction then cancels the job's open nodes, waits and tickets. It writes `JOB_CANCELLED` with `reason`, `requested_by`, `interrupted` (`[{node_id, label, status}]` for the RUNNING/WAITING steps), `interrupted_mcp_calls`, and `killed_by: "user"` for a user kill. It also writes one `MCP_CALL_INTERRUPTED` per abandoned specialist call, using the same dedupe key as the boot orphan scan.
5. After that commit, the receipt gate refuses every effect of the job. `claim_ready` skips CANCELLED jobs, so a restart never resumes a cancelled job.

Evidence is in `evals/test_kaya_kill.py`.

`POST /api/jobs/{job_id}/kill` takes the body `{"reason": string|null}` and calls the registered `cancel_job` tool. It goes through `Api._tool`, so validation, actor binding and auth match `steer`; `auth.py` requires `UPDATE_RECORD` on the job. The route sets `amberd.kill.USER_KILL`, which an MCP caller cannot set.

Responses:

| Status | Body |
| --- | --- |
| 200 | `{job_id, status: "CANCELLED", killed_by: "user", reason, cancelled_at, interrupted: [{node_id, label}], warnings: [{code, message}]}` |
| 404 | Unknown job |
| 409 | `{"error": "already_terminal", "status": "SUCCEEDED"\|"FAILED"\|"CANCELLED"}` |
| 409 (`CONFLICT` envelope) | An effect was still in flight when the wait timed out; retry the kill |

In the 200 body, `reason` is the user's reason, or `null` if none was given. In that case the event records "Stopped by the user".

After a user kill:

- **Tern conversation.** `AssistantApi.report_kill` aborts any in-flight chat reply whose page is that job. That chat request returns 409 `JOB_KILLED`. It then posts a server-rendered message built from the event log and ledger, never from a model. The message starts "Okay, this was killed by the user." and has the sections Interrupted, Already done, Left as drafts and Will not run, with `outcome.kind = "killed"` and a receipt id of `JOB_CANCELLED#<seq>`. It goes into the killer's threads about the job; if there are none, into their most recent thread; if they have no threads, into a new one. It is posted at most once per thread.
- **Amber (the MCP caller).** The frozen contract has no kill field (`get_job_state_out` and `cancel_job_out` are `additionalProperties: false`), so Amber observes the kill through three signals:
  - `get_job_state`, the `amber://jobs/{id}` resource and `cancel_job` report `status: "CANCELLED"`. The `summary` starts "Killed by the user: <reason> (at <time>). Work in progress was stopped; nothing further will run or be sent for this job."
  - The envelope `warnings` carry `KILLED_BY_USER`, plus `INTERRUPTED` and `MCP_CALL_INTERRUPTED` when they apply.
  - Every committed cancel publishes `notifications/resources/updated` for `amber://jobs/{job_id}` on the server's subscription bus. That reaches 2026-07-28 `subscriptions/listen` streams, as fire-and-forget with no replay.
  - No broadcast `notifications/message` log is sent, because the SDK drops connection-level logs on 2026-07-28 connections. Legacy `resources/subscribe` sessions are not tracked, because `MCPServer` registers no legacy subscribe handler.
- **Outbound notifications.** `mcp_notifications.transitions_from_events` maps a user-killed `JOB_CANCELLED` to a `killed` transition ("Killed by user"). A deployment that runs `notify_pending` with a configured Slack, Teams or webhook notifier sends it. amberd itself does not run a notifier.

### Quote waits and the simulated clock (R1-M3, issue #25)

`procure_package` waits for quotes in explicit DAG nodes per vendor: `await_quote` (3 days) then `remind_gate` (an approval ticket), `remind` (the gated email), `await_quote_2` (2 days) and `await_quote_final`, which opens one escalation ticket. A quote that arrives at the deadline wins, and a timed-out wait never reaches quote parsing. Wake times are stored in `waits.wake_at` on the engine clock; the demo amberd runs a `FileClock` (wall time plus an offset in `<datadir>/clock.json`) that `POST /demo/advance {"days": N}` moves. The job state gains an additive `outcome` (`COMPLETED` or `COMPLETED_WITH_HANDOFF`); the status enum is unchanged. `GET /demo/proof?job=<id>` and `/demo/proof.md?job=<id>` (also `scripts/proof_export.py`) export the proof. The days scenario (day 0 RFQs, day 3 one approved reminder, day 5 one escalation, a late Rev B re-running the frozen dirty set, an ERP outage that parks, `kill -9`, restart to SUCCEEDED with 1 PO and no repeated logical send) is `evals/test_r1_days_scenario.py::test_days_scenario_reminder_escalation_rev_b_outage_kill9_restart`. The default demo does not show a reminder: all Alpha quotes arrive before the deadline.

## 5. Invalidation and Rev B replanning

Every `ctx.read_artifact`, `ctx.constraint`, `ctx.upstream` and `ctx.inputs` records a `(kind, key, version)` tuple. `core.write_reads` stores them in `node_reads` on completion. This is the only input to invalidation.

`core.invalidate` (`core.py`) runs inside the transaction that ingested the new artifact:

1. Seeds are the nodes whose `node_reads` match a changed `(kind, key)`. A superseding artifact with the same `logical_name` creates `("ARTIFACT", logical_name)`. A patch to the goal creates `("CONSTRAINT", key)`.
2. If the event is a reply (`in_reply_to`), the request node is the one whose `COMMITTED` ledger row has that `external_ref`. The causal set is that node, its descendants, and its `hitl.*` parents. These nodes become `SATISFIED` with a `NODE_WOKEN` event. They stay as history and are never re-sent.
3. The affected set is the seeds plus their descendants, minus the causal set. SUCCEEDED, WAITING, RUNNING and FAILED nodes become `STALE` through `NODE_INVALIDATED`. Open tickets on those nodes go to `SUPERSEDED`, which rotates the nonce and makes the old one return `STALE_NONCE`. Open waits are cancelled. PENDING nodes stay as they are. READY nodes drop back to PENDING.
4. A side-effecting node with a `COMMITTED` ledger row is not made stale. `invalidate` opens an `IRREVERSIBLE_ACTION` ticket offering the stored compensation or keeping the action.
5. `promote_ready` moves STALE nodes back to READY once their parents are done.
6. Early cutoff. If a re-run produces an identical `output_ref`, `core.early_cutoff` reverts STALE children whose reads are all still current and which had been SUCCEEDED. They do not run again.

`core.invalidate` returns `seeds`, `stale`, `satisfied`, `pending`, `irreversible`, `superseded_tickets` and `request_node`. `evals/test_t03_rev_b_invalidation.py` compares them with the oracle in `fixtures/ground_truth.json`. `PROGRESS.md` records the Rev B gate result as 8 nodes re-run, 3 satisfied, 3 pending and 20 untouched, with a stale nonce returning `STALE_NONCE` and the event sequence unchanged. Those are the oracle numbers. The `make demo` Rev B is a different run: 5 nodes re-run and 21 reused (`PROGRESS.md`, issue #20). `evals/test_wave2_procurement_e2e.py` runs the same path across the specialist servers. It observes V-C winning on Rev A and V-B Rev B at $1,318,350 winning after the revision.

Steering. `steer_job` (`planner/steering.py`) accepts two shapes of instruction. A single ISO need date becomes a `PATCH_CONSTRAINT` on `required_on_site_date`. Anything else, including a conflicting hold and negotiate pair, returns an `ADD_NOTE` question and applies nothing. With `confirm=false`, `steer` runs the patch inside a `SAVEPOINT` and rolls it back, so the caller sees the blast radius without changing state. With `confirm=true` the patch commits and invalidation runs.

Gap: the blueprint calls the Rev B response "replanning". In the code it is invalidation and re-execution of the existing DAG. There is no plan editing, as noted in section 3.

## 6. Trust

### Citations and anchors

- `mcp-doc-parser` emits blocks and table rows with IDs. PDF anchors carry `page` and `bbox` in PDF points with a top-left origin (`servers/mcp_doc_parser/src/mcp_doc_parser/pdfparse.py`). XLSX anchors carry `sheet_cell`. EML anchors carry `email_id` and a character span. The parser uses pdfplumber. Docling is an optional import. Scanned pages go through `ocrmypdf` and Tesseract, and without Tesseract the page yields no text and an explicit warning.
- `SourceSet.cite` (`servers/specialist_common/src/amber_specialist_common/sources.py`) is the only way to obtain a citation ID. It re-locates the quoted text at the claimed unit. The accepted methods are `exact`, `normalized_ws`, `ocr_fuzzy` at 0.92 or higher, and `cell_value`. A claim that cannot be re-located is dropped, and the drop count lowers `citation_coverage`.
- A citation ID is content-addressed (`cit_` plus 16 hex characters of a sha256 over the anchor fields). `reports._verified` recomputes it from the parsed document.
- Models return unit IDs and verbatim quotes. They never return amounts. The Claude Citations API is not used, because it cannot be combined with structured output.

### Deterministic money, dates and rankings

- Money is integer USD. `amber_specialist_common/money.py` (`parse_money`) parses amounts out of cited text and refuses cents instead of rounding.
- `mcp-bid-leveler.level_bids` (`level.py`) is pure Python. It sums line items, reconciles the printed total, and adds an adder only from a cited leveling allowance (`allowances.py`). It ranks by `(leveled_total, vendor_id)`.
- `mcp-schedule-risk` runs a seeded Monte Carlo. The model in `fixtures/scenario_alpha.json` sets `seed` 20261201 and `n_samples` 20000. `montecarlo.py` uses one RNG stream per vendor, `default_rng([seed, vendor_index])`. The CPM float pass is in `cpm.py`.
- `Recommend` is the award rule (section 3, step 8). No prompt asks a model to pick a vendor.
- Goal dates are accepted only if an ISO date copied from the goal text appears in it (`_grounded`). `budget_cap_usd` must equal a dollar amount in the text.

Gap: the blueprint lists `verify/money.py`, `verify/dates.py`, `verify/citations.py` and `verify/guard_entities.py` under the harness. The harness `verify/` directory holds only `narrative_numbers.py`. The money parser and the entity guard live in `servers/specialist_common`. Citation verification lives in `sources.py` and `reports.py`.

### Verified reports

`reports.verified_report` loads persisted node outputs and their citations. It recomputes, from the stored quote extractions, that `printed_total`, `line_item_sum`, `arithmetic_delta`, `leveled_total` and each adder match the bid tab. It checks that the recommended total equals the leveled total of the recommended vendor. It counts compliance findings that lack a spec citation, or lack a vendor citation where the offered value is present. `_verified` re-checks each cited citation against the parsed source, and against the blob store for content integrity. `_render` sets `unverified_claims` to the sum of missing citation IDs, unsupported claims, unverified citations and unsupported numbers. `is_final` is true only when that sum is zero and every used node is SUCCEEDED or SATISFIED. After a revision, a report built from STALE nodes is `stale=true` and not final. Output formats are `json`, `markdown` and `pdf`.

`verify/narrative_numbers.py` (`unsupported_numbers`) rejects any numeric token in prose that is absent from the evidence rendering. The report body today is the JSON evidence itself, so this check has nothing to catch yet (`PROGRESS.md`, Known Wave 3 limits).

### Confidence and HITL policy

- `amber_specialist_common/confidence.py` (`composite`) computes `min(extraction, citation_coverage, arithmetic) x (0.5 + 0.5 x cross_source_agreement)`. The bands are HIGH at 0.85 or above, MEDIUM from 0.60, LOW below. Native text scores 0.98 and OCR uses mean word confidence. Specialists place the result in the envelope `confidence` field. `mcp-bid-leveler.level_bids` uses method `deterministic`.
- Specialists attach `hitl` reasons to their envelopes. Examples are `CRITICAL_NON_COMPLIANCE` and `EVIDENCE_CONFLICT` from `mcp_spec_compliance/check.py`, and `LOW_CONFIDENCE` and `VENDOR_ARITHMETIC_DISCREPANCY` from `mcp_bid_leveler/extract.py` and `level.py`. A blocking reason sets the envelope status to `NEEDS_HUMAN`.
- The harness opens tickets from node code through `ctx.ask_human`. The triggers it opens today are plan approval, award approval, quote reminder approval and submittal follow-up approval (`IRREVERSIBLE_ACTION`), specialist outage and intake gaps (`MISSING_DATA`), quote-wait escalation, specialist escalations, and committed effects made stale (`IRREVERSIBLE_ACTION`).

Escalations (R1-M1c, issue #23). A specialist envelope `hitl` block now reaches a person. Ticket titles start `Escalation:`, they carry citations, propose no effects, and block the award. In the Alpha run, Rev A opens three before the provisional award (V-A $54,000 arithmetic discrepancy, V-B critical non-compliance, V-B evidence conflict) and Rev B re-opens the V-A discrepancy before "Approve V-B Rev B". The recommendation lists a verdict for all four vendors (V-D is `excluded:NO_BID`). The demo and eval drivers acknowledge them as `script:alpha-reviewer`, which is a scripted approval, not a person. Evidence: `evals/test_wave2_procurement_e2e.py` (the R-22 block).

Gap: `config/policy.yaml` is not read by any code (its first-line comment now says so). The 0.85 and 0.60 bands are constants in `confidence.py`. The checkpoint interval (50) is `CHECKPOINT_EVERY` in `core.py`. The lease (300 seconds), fan-out (4) and retry values are `Engine.__init__` defaults. The budget values `default_max_usd` and `warning_ratio` have no reader. `jobs.max_usd` is stored and `telemetry.py` adds LLM span cost to `jobs.spent_usd`, but nothing compares them. The `COST_GUARD` trigger, the `BUDGET_WARNING` and `BUDGET_EXCEEDED` events (defined in `events.py`, never emitted), are not implemented. The `BUDGET_THRESHOLD` and `SCHEDULE_RISK` trigger types are emitted only for infeasible awards (`ApproveAward._infeasible` in `outbound.py`: no eligible vendor, or `order_by` infeasible); a spend-threshold or `COST_GUARD` comparison against committed spend is still not implemented. Budget cap and P80 lateness are enforced as eligibility rules in `Recommend`.

### Never-invent guard

- `amber_specialist_common/guard.py` (`unseen_entities`) scans every string in a specialist output for vendor-like names, manufacturer and model strings and item or tag numbers. Any that do not appear in the input documents, or in an explicit allow-list such as the package ID, is returned as unseen.
- Vendors enter a job only from the caller's `vendor_pool` and the ERP vendor master. The planner drops a `vendor_pool` that the goal text does not name (`_grounded`). `mcp-email` validates outbound recipients against the ERP directory (`servers/mcp_email/src/mcp_email/guard.py`, `RecipientPolicy`). When no ERP database is configured, the policy is open and `guard.py` logs a warning.
- `mcp-vendor-intel` returns only sourced records and found=false for unknown names. `evals/test_t08_vendors_never_invented.py` covers this.

## 7. MCP catalog

The registry holds 61 tools on 12 entries: the inbound `amber-computer` server and 11 others (`mcp-erp` has 16 tools, including 6 PO lifecycle tools; `mcp-gmail` has 6). The 49 tools on 11 servers figure is the 2026-11-24 count. Source of truth is the `x-tool-registry` object in `packages/amber_schemas/src/amber_schemas/contracts/tools.schema.json`, read through `amber_schemas.validate.registry()`. The "Served" column checks that the server code registers each tool with `register_tool`. The `lint_invariants.py` gate requires that call.

| Server | Port in `servers.yaml` | Kind | Tools | Served |
|---|---|---|---|---|
| `amber-computer` (`apps/amberd`) | 8700 (CLI default) | inbound | `create_procurement_job`, `get_job_state`, `submit_external_event`, `resolve_hitl_approval`, `steer_job`, `get_verified_report`, `replay_audit_trace`, `cancel_job`, `list_capabilities` | 9 of 9 |
| `mcp-doc-parser` | 8711 | specialist | `parse_document`, `parse_email`, `parse_xlsx`, `get_block` | 4 of 4 |
| `mcp-bid-leveler` | 8712 | specialist | `extract_quote`, `level_bids`, `diff_revisions` | 3 of 3 |
| `mcp-spec-compliance` | 8713 | specialist | `extract_requirements`, `check_compliance` | 2 of 2 |
| `mcp-schedule-risk` | 8714 | specialist | `forecast_delivery`, `critical_path`, `impact_on_successors` | 3 of 3 |
| `mcp-email` | 8721 | connector | `send_email`, `lookup_send`, `list_inbound` | 3 of 3 |
| `mcp-erp` | 8722 | connector | `list_vendors`, `get_budget`, `create_rfq`, `record_quote`, `create_po_draft`, `void_po`, `lookup_effect`, `list_submittals`, `list_project_parties`, `update_submittal` | 10 of 10 |
| `mcp-vault` | 8723 | connector | `vault_put`, `vault_get`, `vault_versions`, `vault_supersede` | 4 of 4 |
| `mcp-schedule` | 8724 | connector | `get_task`, `need_date`, `get_schedule`, `propose_update`, `lookup_proposal` | 5 of 5 |
| `mcp-notify` | 8725 | connector | `post_ticket`, `update_ticket`, `post_summary` | contract only, no server |
| `mcp-vendor-intel` | 8726 | connector | `vendor_history`, `registry_check`, `financial_flags` | 3 of 3 |
| `mcp-gmail` (E2) | none (not in `servers.yaml`) | connector | `gmail_sync_status`, `gmail_list_messages`, `gmail_get_message`, `gmail_list_quarantine`, `gmail_assign_quarantine`, `gmail_project_history` | 6 of 6 |

Inbound tool annotations (`server.py`). `get_job_state`, `get_verified_report`, `replay_audit_trace` and `list_capabilities` are read-only. `create_procurement_job` and `submit_external_event` are idempotent. `resolve_hitl_approval`, `steer_job` and `cancel_job` are marked destructive. The inbound server registers one resource, `amber://jobs/{job_id}`.

Gap: the blueprint also lists `amber://jobs/{job_id}/reports/{kind}`, `amber://artifacts/{sha}` and `amber://citations/{id}`. Only the first resource exists. The MCP Tasks extension is not implemented, as the blueprint expected. The blueprint's `mcp-doc-parser` fallback to Claude vision below 0.80 OCR confidence is not implemented. The parser records `LOW_OCR_CONFIDENCE` and flags the vision fallback as future work (`pdfparse.py`, `OCR_VISION_THRESHOLD`).

### Contract pinning

- Every server builds its tools with `register_tool` (`packages/amber_connectors_sdk/src/amber_connectors_sdk/tools.py`). It advertises the exact `*_in` schema as `inputSchema` and the `AmberEnvelope` with `result` set to the `*_out` def as `outputSchema`. It validates each input and each response. A failure returns an `ERROR` envelope with a code from the closed enum in `envelope.schema.json`.
- `McpEndpoint._pin_client` (`packages/amber_harness/src/amber_harness/mcp_pool.py`) runs once per session. It requires the advertised tool set to equal the registry for that server, and each tool's input and output schema to equal the contract. Any difference raises `ContractMismatch`. It stores a sha256 hash per tool of `{in, out}`.
- `McpEndpoint.call` rejects a tool outside the contract before the network call. It then runs `validate_boundary` on every response, so a server that returns an off-contract envelope fails loudly.
- `amberd` pins every enabled endpoint at boot. A pin failure logs a warning and the server stays unpinned. A later call retries the pin and fails the node, or parks it behind a ticket (section 4).
- Each endpoint has a per-call timeout (`timeout_s`, default 120), a concurrency cap (4), and a circuit breaker. The breaker opens after 3 consecutive failures for 30 seconds, and one caller probes through a half-open lock. All four values can be set per server in `servers.yaml`.
- `list_capabilities` reports each server's tools, health, and a `contract_hash` from `amber_schemas.validate.contract_hash`.
- `parent_span_id` travels in the request `meta`, so a specialist span joins the job trace.
- `tests/contracts` and the blueprint verifier that `scripts/verify.sh` runs check the registry. `evals/test_t12_outage_recovery.py` covers outage recovery, and `evals/test_wave2_procurement_e2e.py` covers a tampered advertised schema, which produces a blocking ticket.

## 8. Models, replay cache and providers

Where models run. A node never calls a model directly. Models run inside the specialists, plus the optional goal classification in `amberd`.

| Place | Selector | Default | Alternatives |
|---|---|---|---|
| `mcp-bid-leveler.extract_quote` | `AMBER_QUOTE_EXTRACTOR` | `table`, deterministic, no LLM | `claude`, `groq`, `openai`, `claude_code`, `codex_cli` |
| `mcp-spec-compliance.extract_requirements` | `AMBER_SPEC_EXTRACTOR` | `clause`, deterministic | `claude`, `groq`, `openai`, `claude_code`, `codex_cli` |
| `mcp-spec-compliance.check_compliance` mapping | `AMBER_PARAM_MAPPER` | `regex`, deterministic | `claude`, `groq`, `openai`, `claude_code`, `codex_cli` |
| `amberd` goal classification | `AMBER_LLM_PROVIDERS` | unset, no model call | `anthropic`, `openai`, comma-separated, tried in order |

Specifics:

- The live Anthropic client is `AnthropicStructuredLLM` (`amber_specialist_common/llm.py`). The model is `claude-sonnet-5-5`, effort `medium`, with JSON-schema output through `output_config.format`. It raises `LlmUnavailable` on refusal or truncation.
- `OpenAICompatibleStructuredLLM` in the same file serves `groq` (default model `openai/gpt-oss-120b`, set with `AMBER_LLM_MODEL`) and `openai`. Keys come from `GROQ_API_KEY` and `OPENAI_API_KEY`. `packages/amber_harness/src/amber_harness/llm.py` has a second OpenAI-compatible client and `RoutedStructuredLLM`, which tries providers in order and never fabricates a response.
- Replay cache. `ReplayCache` writes `var/llm_replay/<key>.json`, or the directory in `AMBER_LLM_REPLAY_DIR`. The key is `request_key`, a sha256 over model, system prompt, messages and schema. The provider and base URL are part of the model string for non-Anthropic clients. A hit returns the stored response with zero calls and zero cost. A miss with no API key raises `ReplayCacheMiss` and never invents a response. A live run writes to the cache only when `AMBER_LLM_RECORD=1`.
- Cost. `config/pricing.yaml` carries `pricing_version: anthropic-2026-11-03` and per-million-token prices for five models: three Claude models, `openai/gpt-oss-120b` and `gpt-5.4-mini` (the Codex CLI default). `gpt-5.4` (Unrestricted-mode OpenAI default) and `gpt-6.1-terra` (Ask Tern default) are not in the file, so their spans are stored with `cost_unavailable`. The Haiku cache-read price, the `gpt-oss` price and the `gpt-5.4-mini` price are marked as assumptions in the file. The `claude_code` and `codex_cli` subscription providers have their cost imputed at these list prices, never billed. `SpanRecorder` (`telemetry.py`) writes `telemetry_spans` rows, computes `cost_usd` with `Pricing.cost`, and `Pricing.cost` raises `KeyError` on an unpriced model instead of costing zero. An LLM span for a model absent from the pricing file is stored with `cost_unavailable` set and no `cost_usd`. NODE, MCP_CALL, CONNECTOR and LLM spans share one trace per job. Specialist LLM usage arrives as an `LLM_USAGE` warning on the envelope and is stored in `MCP_CALL` span attributes (`specialist_usage`).

Gap: the blueprint routes Opus 5.5 to planning and the award memo, Sonnet 5.5 to extraction, and Haiku 5.5 to triage, with `config/routing.yaml`. There is no `routing.yaml` and no model-written narrative. Haiku is priced but not routed. Opus is reached only by Ask Tern Unrestricted mode: `UNRESTRICTED_DEFAULTS` in `apps/amberd/src/amberd/assistant_providers.py` routes the assistant router to `claude-opus-5-5` (Anthropic) or `gpt-5.4` (OpenAI), overridable with `AMBER_ANTHROPIC_MODEL_UNRESTRICTED` / `AMBER_OPENAI_MODEL_UNRESTRICTED`. Each provider runs one model per process: a default (`claude-sonnet-5-5`, `openai/gpt-oss-120b`, `gpt-5.4-mini`) that `AMBER_CLAUDE_MODEL`, `AMBER_LLM_MODEL` or `AMBER_CODEX_MODEL` can override, with no per-task routing. The blueprint's `AMBER_LLM_REPLAY=only` switch does not exist. Replay is the default behavior whenever a recorded response exists, and a miss without a key fails.

Gap: the blueprint caches LLM responses as artifacts by request hash inside `harness.db`. The cache is a directory of JSON files outside the database.

### T-17 economics status: INCONCLUSIVE

T-17 asks for measured dollars and latency per run. It is not measured. `evals/report_economics.py` returns `MEASURED` only for a live run on a production provider where every specialist call reports usage. Replay runs and Groq runs are always `INCONCLUSIVE` by construction.

- No Anthropic or OpenAI key is available for this project.
- The only live provider available is the Groq free tier. It caps requests at 8,000 tokens per minute. The extraction requests for the V-A and V-B quotes are about 17,000 tokens, which exceeds the cap. A one-run Groq test made one real call, then received HTTP 413 on those two quotes (`PROGRESS.md`, issue #13).
- Groq numbers are labelled as plumbing checks in the report and are never T-17 evidence. The `openai/gpt-oss-120b` price in `pricing.yaml` is unverified.

To measure it, run `uv run --all-packages python evals/report_economics.py --runs 10 --live` with `ANTHROPIC_API_KEY`, or with `OPENAI_API_KEY` and `--model`. The report lands in `var/economics/<UTC stamp>/report.{md,json}`.

## 9. Security

In scope:

- Static bearer token. `amberd` serves HTTP behind `BearerAuth` (`apps/amberd/src/amberd/auth.py`) when `AMBER_TOKEN` is set. The check compares the credential with `secrets.compare_digest`. It requires exactly one `Authorization` header with the `Bearer` scheme. An empty or whitespace-padded token is refused at startup, and every failure returns `401` with `WWW-Authenticate: Bearer`. WebSocket scopes are closed. `evals/test_w3_bearer_auth.py` covers it.
- If `AMBER_TOKEN` is unset, `amberd` runs in open mode and logs a warning. The stdio transport has no auth, as it is a local pipe.
- Default bind address is `127.0.0.1`.
- Windows. The cross-platform owner lock (`msvcrt` branch in `store.py`) and the process-tree kill helpers in `packages/amber_connectors_sdk/src/amber_connectors_sdk/proc.py` are on main, merged at `c209276`.
- Operator-set connector limits. The email guard restricts outbound recipients to ERP-known parties. `DraftPurchaseOrder` always uses DRAFT mode, and the agent has no tool for issuing a PO.
- Evidence integrity. Blobs are content-addressed. `BlobStore` verifies the hash on read (`BlobIntegrityError`). Vault reads in `submit_external_event` go by verified content address and never open a path supplied by a remote endpoint.
- The runtime does not read the ground-truth oracle. `scripts/lint_invariants.py` enforces that.

Deliberately out of scope:

- OAuth 2.1, Protected Resource Metadata and audience validation. The blueprint names these as the production path.
- Multi-tenant isolation and RBAC. `jobs.tenant_id` exists and defaults to `default`. No code partitions on it. Any holder of the token can read and resolve every job.
- TLS. The server speaks plain HTTP on localhost.
- Authentication between `amberd` and the specialist or connector servers. Those endpoints trust the local network and rely on contract pinning for integrity only. Pinning detects schema drift. It does not authenticate a server.
- HITL approver identity. `resolved_by` is a caller-supplied string, and the nonce prevents stale or duplicate decisions. It does not prove who approved.
- Production adapters for Gmail, Graph, Procore, SAP, P6 or Slack. The connectors are sandbox systems of record, verified only against local mock servers; no live external endpoint is called in tests.
- Postgres. The store is SQLite only.

## 10. Known limits

Copied from `PROGRESS.md`.

Known Wave 3 limits:

- `verify/narrative_numbers.py` is vacuous until LLM prose reaches the reports.
- Specialist LLM cost is captured on `MCP_CALL` spans (`attrs.specialist_usage`). It is not added to `jobs.spent_usd` or the `max_usd` guard.
- Job #2 does not yet parse replies or move submittal-log updates from DRAFT to COMMIT (blueprint steps 6 and 7).
- `make verify` can time out on the V-C OCR node when heavy e2e work runs concurrently on this 4-core host. Run the gate on an idle machine.

Open item, issue #13: Live T-17 economics is open and INCONCLUSIVE. Reporter merged. No Anthropic or OpenAI key is available. A one-run Groq test made 1 real call, then hit HTTP 413 on the V-A and V-B quotes.

Issue #5, the provider-pluggable extractor, is recorded as "Code landed" with a passing live Groq record/replay eval, not a full Done.

Further limits found while checking this document against the code, not listed in `PROGRESS.md`:

- Lease expiry is not enforced at runtime (section 4).
- `config/policy.yaml` is not read, and no cost guard exists (section 6).
- `mcp-notify` has a contract and a config entry, with no server.
- Templates cannot expand on events, and no structural replan exists (section 3).
- The default extractors are deterministic. The LLM extraction path is verified only through replay and the Groq record/replay eval.
- Tern has no fan chart for schedule risk; P80 is read from the `schedule_risk` node drawer or the `risk_register` report.
