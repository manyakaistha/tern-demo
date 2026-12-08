# Run report, 2026-12-08

This report covers what was built, what was tested and what real-model runs cost on 2026-12-08. The branch is `design/independent-workspace`; this report was written at commit `f37277b` and updated at `e9832c3` with the model connections page and the voice changes (sections 2.10 and 2.11). That day there were 79 commits and 24 merges.

Every number here names the run or test it came from. **NOT VERIFIED** marks anything that was not run. The live-model tables have one run per row, so each row is a single observation, not an average.

Contents:

1. [Summary](#1-summary)
2. [Features added](#2-features-added)
3. [Bugs found and fixed](#3-bugs-found-and-fixed)
4. [Tests and checks](#4-tests-and-checks)
5. [Real-model runs and their cost](#5-real-model-runs-and-their-cost)
6. [The one billed run](#6-the-one-billed-run)
7. [Live email against real Gmail](#7-live-email-against-real-gmail)
8. [How the work was run](#8-how-the-work-was-run)
9. [NOT VERIFIED and open items](#9-not-verified-and-open-items)
10. [How to reproduce](#10-how-to-reproduce)

---

## 1. Summary

| Area | Result |
|---|---|
| Live demo on a metered API key (claude-sonnet-5-5) | **Passed all 14 steps**: 8 calls, 154,708 tokens, **$0.40552** billed from API usage |
| Live demo on subscription CLIs | **Passed** on gpt-6.1-terra ($0.1497) and claude-sonnet-5-5 ($0.3840). claude-haiku-5-5 escalated safely ("no eligible vendor"). gpt-6.1-sol was not rerun on the final commit (Codex usage limit) |
| Cost accuracy | For every Claude call, Amber's imputed cost equals Claude's own `total_cost_usd` to 1e-8 (11 calls re-imputed, plus all final runs). For every run, CLI stdout, Amber spans and CLI transcripts agree on token counts (difference 0) |
| Live email (real Gmail, IMAP/SMTP) | **14/14 checks passed**, including a SIGKILL right after Gmail accepted the RFQ, recovered with no second send |
| Disruption suite (12 scenarios) | **12/12 PASS, twice in a row** |
| Full non-live test suite | 1,204 passed, 1 failed, 9 deselected in 658 s on `1b1acfb`. The one failure was an outdated test expectation, now fixed. The full suite was not rerun after later merges |
| Usage & spend page | Built, polished, and captured with real spend from the live runs |
| Model connections page (Settings) | Anyone can point Ask Tern at the Claude CLI, a Claude API key or the Codex CLI. Real Claude CLI test passed in 3.6 s and real Codex CLI test in 6.3 s; the chat answered through both |
| Voice | Local transcription and ElevenLabs talkback working. **Enter now sends a spoken message straight away**; tapping the mic keeps the review countdown. Checked in a real browser |

---

## 2. Features added

### 2.1 Usage & spend (API, page, prices)

- **Usage API.** Docs: `docs/production/USAGE_API.md`; code: `apps/amberd/src/amberd/usage_api.py`.
  - `GET /v1/usage?from&to&bucket=hour|day&provider&model&project` returns:
    - totals, `by_provider`, `by_model`, `series`, `by_job` and `unpriced`;
    - every token type: input, cache read, cache write (with its 1-hour share), output and reasoning;
    - `cost_usd`, `billed_usd`, `imputed_usd` and `reported_usd`;
    - `cost_by_type`, cache savings, cache hit rate, replay calls, unpriced calls and error calls.
  - `GET/PUT /v1/usage/prices`: PUT is admin-only, negative prices return 422, `reset: [id]` removes an override, and every change is audited and bumps `pricing_version`.
  - Project-scoped keys see only their own project's jobs. An empty window returns zeros, not 404.
- **Cost basis on every figure.** Each call has one basis: `billed` (API key), `imputed` (subscription CLI priced at list), `reported` (the provider's own dollar figure, shown beside the computed one and never added to it), `replay` (zero cost; the original tokens are kept only in `recorded_*`) or `unpriced` (never shown as $0).
- **Prices.**
  - The `config/pricing.yaml` prices are checked against vendor pages (`docs/production/PRICING_SOURCES.md`).
  - Automatic list prices come from the LiteLLM price list (`price_sync.py`, `AutoPriceCatalog`). The order of precedence is: override, then file, then automatic.
  - The 1-hour cache-write rate (`cache_write_1h`) is supported for Claude.
  - Each model inside one call is priced at its own rate (see 3.6).
- **Usage page in Tern.** It is at Settings → "Usage & spend", and also reachable from the ⌘K palette.
  - **Charts and toggles:** a cost/tokens toggle, hourly or daily buckets per provider, and a breakdown by model, by token type and by job.
  - **What it flags:** cache savings, unpriced usage (flagged, never shown as $0) and the provider-reported figure, labelled "not added".
  - **Price editor:** with source labels and model-id mappings.
  - **Layout fixes:** the Activity dock no longer covers the Output tile, and the price table no longer hides columns behind a horizontal scroll.
- **Capture from a real database.** `scripts/capture_usage_from_db.py` screenshots the page from any `harness.db`, read-only, from a SQLite backup copy. Screenshots of the real spend are in `artifacts/usage-dashboard/live-20261208/`.

### 2.2 Exact token capture from the subscription CLIs

- **`claude_code` (`claude -p --output-format json`).**
  - Tokens are read from `modelUsage`, which covers every turn of the call. The top-level `usage` block covers only the last turn.
  - `total_cost_usd` is kept as the reported figure.
  - The 1-hour cache-write share and thinking tokens are kept.
- **`codex_cli` (`codex exec --json`).**
  - Tokens are read from the `turn.completed` usage. Cached input is split out of input, and reasoning is counted as a share of output, never added on top.
- **Replay hits.** A cached answer counts as zero live calls, tokens and cost. The original recording is kept only in `recorded_*` fields, under provider `replay`.
- **Specialist servers.** The quote extractor, spec extractor and parameter mapper now pass their model usage up through the envelope, so their calls appear in spans and in the usage page.

### 2.3 Live model runner (`scripts/live_model_runs.py`)

- **What it runs.** Each real run starts with an empty replay directory, so every model call is live. It runs one of two scenarios:
  - `heldout`, an unfamiliar goal planned by the live model;
  - `demo`, the 14-step reliability demo with model-backed specialists.
- **Three independent counts per run.** CLI stdout, Amber's `telemetry_spans` and the CLI transcripts. Any difference is reported.
- **Isolation and safety.**
  - Codex can run from an isolated `CODEX_HOME`.
  - Claude runs with flags that stop the user's settings, tools and plugins from loading.
  - The runner refuses to start if any API key is set in the environment.
- **Results saved as each run ends** (`runs.partial.jsonl`). A runner killed mid-way now loses only the run in progress.
- **Billed mode** (`--billed-key-file`, `--max-usd-billed`, default $2).
  - Only `{anthropic, claude-sonnet-5-5}` rows run in this mode, and CLI rows in the same invocation are refused.
  - The key is read from a file and passed only to that run's processes.
  - An inherited `ANTHROPIC_BASE_URL` is removed.
  - Every output is scanned for the key; finding it exits with code 3.
  - Results include a "Billed run" section.

### 2.4 Reliability demo: 14 steps

- **What the demo now covers.**
  - absent-approver delegation (off by default in `config/policy.yaml`): a primary ticket expires and goes to a backup approver;
  - a price change after approval (Rev C, +USD 6,500 copper surcharge, USD 1,294,350 → 1,300,850), which needs a fresh approval;
  - a PO draft that checks ERP health first.
- **Final effects of a passing run:** one V-B draft PO for USD 1,300,850 and five outbound messages, with no repeated logical send.

### 2.5 Disruption suite (12 scenarios)

- **Where it lives:** scenarios in `evals/disruptions/scenarios/*.yaml`, run by `scripts/run_disruption_suite.py` through `scripts/disruption_amber_adapter.py`.
- **Scenarios:**
  - absent approver
  - ambiguous reply
  - crash during send
  - delivery date change
  - duplicate email
  - ERP outage
  - late reply
  - missing certificate
  - no reply
  - out-of-order revision
  - price after approval
  - price before award
- **Results:** see 4.2.

### 2.6 Unfamiliar goals and reminder loops

- **Adaptive planner by default.** A goal with no matching template goes to the adaptive planner. `AMBER_ADAPTIVE_PLANNER=0` opts out. Plans are limited to 8 revisions.
- **New: `loop.params.until_event`.** A reminder loop can now stop when a named `wait.event` receives its event, such as a confirmation email.
  - On timeout, the loop continues to the approval and the reminder.
  - When the event arrives, the rest of the loop and all later rounds are skipped, and any open approval is cancelled.
  - Confirmation is checked again before each reminder is handed to dispatch.
  - A send that was already in progress keeps its real outcome.
  - The plan validator enforces the safe shape, and the planner prompt now includes a "remind until confirmed, at most 2 times" example.
- **Before this change, it could not be done.** `wait.event` treated both an arrived event and a timeout as success, and `loop` unrolled into a fixed chain. A plan could look right, pass validation and still send every reminder.

### 2.7 Job story

- **What it is.** A sidecar journal (`story_journal.db`) feeds a day-by-day story of the job.
  - **Where to see it:** the Story tab in Tern, or exported as HTML.
  - **Route:** `/api/jobs/{id}/story`, restricted to callers who can read the job.
  - **Badges:** `expired`, `delegated` and `refused` mark approval and refusal events.

### 2.8 Live email (IMAP/SMTP)

- **The live mail module** (`servers/mcp_email/src/mcp_email/live.py`) uses implicit-TLS IMAP (993) and SMTP (465) with app passwords.
  - Each send is idempotent through an idempotency key.
  - After a crash, it reconciles by searching the Sent folder by Message-ID.
  - It keeps an inbox position (high-water mark) so mail is not read twice.
  - A recipient guard refuses any address that is not the vendor's registered address.
- **The verifier** is `scripts/verify_live_mail.py`, with 15 checks.
- **New single-mailbox mode** (`--single-account-file`). It uses one Gmail account, with the "vendor" as a plus-address on the same inbox.
  - Amber's own copy of the RFQ, which lands in that same inbox, is skipped.
  - The inbox position starts at the current last message, so existing mail is never read.

### 2.9 Production readiness

- **Readiness faults are now tested** (`evals/test_readiness_faults.py`):
  - **Faults covered:** scheduler stall, storage failure and low disk.
  - **Defaults:** `AMBER_SCHEDULER_STALL_SECONDS` is 30, `AMBER_MIN_FREE_DISK_MB` is 128 and `AMBER_HEALTH_PROBE_SECONDS` is 15.
  - **Storage probe:** `BEGIN IMMEDIATE`/`ROLLBACK`.
  - **Test hook guard:** the stall test hook is refused in production.
- **Connector host approval in production.** `deployment_host_denied` uses `AMBER_MCP_ALLOWED_HOSTS` and is enforced on connect, check and call. A denied call returns `HOST_NOT_APPROVED` (403).
- **Tern UI merged from main.** The new design, the connectors service and the session gate. Brand text now comes from `PRODUCT_NAME`.

### 2.10 Model connections (Settings → Model connections)

Before this, Ask Tern only worked if the daemon was started with the right environment variables, so a new tester saw "Tern can't answer right now". Now anyone can pick the chat model in the UI.

- **Three choices:**
  - **Claude CLI:** uses the logged-in `claude` command (subscription, no key).
  - **Claude API key:** pasted on the page and stored in a 0600 file `amber-anthropic-key*.secret` beside the database. It is passed to the client explicitly, never through the environment, and never returned by the API.
  - **Codex CLI:** uses the logged-in `codex` command.
  - Each has a model drop-down.
- **API:** `GET` and `PUT /api/settings/model-connection`, and `POST /api/settings/model-connection/test` which makes one real call and reports the time.
- **The saved choice is read on every turn and takes precedence over environment variables.** No restart is needed.
- **Usage:** chat and test calls are recorded as telemetry spans. Unscoped (local or static-token) usage reports now include these job-less assistant spans, so Ask Tern spend shows on Usage & spend.
- **The chat's "connect a model" note now has a link** to this page that you can click. It used to ignore the pointer.
- **Code:**
  - `apps/amberd/src/amberd/model_connection.py`, `assistant_providers.py`
  - `apps/mission_control/src/settings/ModelConnections.tsx`, `ConnectModelLink.tsx`
- **Commits:** `ab94596`, `be23dd4`, `9cd97d5`, `a8f652f`, `c94f1c1`.

### 2.11 Voice: working end to end, and Enter sends

- **Voice was showing as unavailable** because no transcription provider and no ElevenLabs key were configured. The demo now runs with:
  - `AMBER_TRANSCRIPTION_PROVIDER=local` (faster-whisper, `--extra voice`);
  - `ELEVENLABS_API_KEY`, read from a private file, for talkback.
- **Check of the voice routes against the running demo:**
  - `/api/assistant/speak` returned 21,150 bytes of ElevenLabs mp3.
  - `/api/assistant/transcribe` turned that mp3 back into "Turn is ready, one request needs your decision." in about 2 s.
  - The "Voice is unavailable" warning is gone.
- **Change: Enter sends at once in voice mode** (commit `e9832c3`; `useVoiceSession.ts`, `Conversation.tsx`, `VoicePill.tsx`):

  | Voice state | Enter now does |
  |---|---|
  | Listening | Stops recording and sends as soon as the transcript is ready, with no countdown |
  | Transcribing | Sends the moment the text is ready |
  | Countdown showing | Sends now. When focus is on Cancel or Edit, Enter presses that button instead |

  - A **tap** on the mic still opens the 2-second countdown with Cancel and Edit, so you can review first.
  - **Escape** still cancels.
  - The listening hint reads "Press Enter to send, tap to review first, Escape to cancel."

---

## 3. Bugs found and fixed

| # | Bug | How it was found | Fix |
|---|---|---|---|
| 3.1 | A late, older quote revision (Rev A) replaced the newer Rev B, and the award switched vendors | Disruption scenario `out_of_order_revision` failed | Quote revision ordering (`quote_versions.py`) uses the revision label, then the quote date |
| 3.2 | The job showed `RUNNING` while it was waiting on a fresh approval | Disruption scenario `price_after_approval` failed | Job status counts a stale node as active only when all its parents are done |
| 3.3 | Live demo stalled at the award with every model | Live runs: all 4 demos stopped after 41 steps | The live quote merge kept the old Rev A rating (65 kAIC) next to Rev B's (100 kAIC), so compliance excluded V-B. Revision precedence is now applied before comparing drafts (`docs/production/LIVE_DEMO_REVISION_FIX.md`) |
| 3.4 | Claude cost too low (1-hour cache writes priced at the 5-minute rate) | Recorded Haiku call: Amber $0.000213 vs CLI $0.0003011 | `cache_write_1h` tokens and price added end to end |
| 3.5 | Claude tokens undercounted by up to 27% | Live Haiku runs: CLI cost 7% and 27% above token × price | Tokens are read from `modelUsage`, which covers every turn of the call |
| 3.6 | A call that used a second model internally was priced entirely at the requested model's rate | Live Sonnet demo: imputed $0.50 vs reported $0.37 (an internal Haiku call) | Per-model breakdown in `LlmUsage`, spans, report and budget; 11 recorded calls now match within 1e-8 |
| 3.7 | Merge doubled reasoning tokens and the reported cost in `LlmUsage.add` | Tests after the auto-prices merge | Duplicate lines removed |
| 3.8 | Amber listed its own outbound RFQ as an inbound vendor message when it landed in its own inbox | Building the single-mailbox mode | Inbox messages whose Message-ID or `X-Amber-Key` match Amber's sent journal are skipped |
| 3.9 | A quote with no revision label could discard a newer-dated quote | Correctness review | Unknown labels fall back to date ordering |
| 3.10 | Delegation accepted `NaN` or infinite timeouts | Correctness review | Refused at startup |
| 3.11 | A quoted `'false'` turned delegation on | Correctness review | The flag must be a real boolean |
| 3.12 | Reminder loops could not stop on a confirmation | Live gpt-6.1-sol and gpt-6.1-terra reported `CAPABILITY_GAP`; code reading confirmed it | `loop.until_event` (2.6) |
| 3.13 | Live-run results were lost when the runner died | The runner was killed at run 7 of 8, likely out of memory (not confirmed) | Results saved as each run ends |
| 3.14 | Ledger tab: reliability panel had no gap; usage price table hid columns | UI release check | CSS and layout fixes |
| 3.15 | Catalog planner test expected no replay span | Full suite on `1b1acfb` | Test updated: replay spans are now recorded with zero cost by design |

Checked and found correct by the review:
- usage report isolation by project and tenant;
- admin-only price updates;
- 422 on invalid prices;
- zeros for an empty window;
- the host-approval gate on all three paths;
- backup approvers cannot bypass project permissions;
- expired and late decisions are refused;
- story export needs job read access.

---

## 4. Tests and checks

### 4.1 Test runs

| Run | Command | Result |
|---|---|---|
| Full non-live suite on `1b1acfb` (Mac mini) | `uv run --all-packages python -m pytest -q -m "not live" -p no:cacheprovider` | **1,204 passed, 1 failed, 9 deselected in 658.34 s**. The failure was the outdated test in 3.15, then fixed (30 passed) |
| Usage and cost tests after the per-model merge | `evals/test_cli_usage_capture.py`, `test_usage_report.py`, `test_auto_prices_and_specialist_usage.py`, `test_live_model_runs.py`, `test_quote_versions.py`, `test_approval_delegation.py`, `tests/contracts/test_contracts.py`, `servers/specialist_common/tests` | 127 passed |
| Reminder loop merge | `test_e7_adaptive_planning.py`, `test_unfamiliar_goal_connected.py`, `test_r1_catalog_planner.py`, `tests/engine/test_engine.py`, `test_r1_reply_loop.py` | 119 passed, 2 deselected |
| Single-mailbox email merge | `evals/test_live_mail_dryrun.py`, `servers/mcp_email/tests` | 24 passed |
| Billed mode merge | `evals/test_live_model_runs.py`, `evals/test_cli_usage_capture.py` | 61 passed |
| Engine, disruption, story, delegation | `tests/engine/test_engine.py`, `evals/test_disruption_suite.py`, `test_job_story.py`, `test_approval_delegation.py` | 29 passed |
| Lint and codegen | `scripts/lint_invariants.py`, `scripts/codegen.py --check` | Passed (260 runtime files); committed models match |
| Frontend | `npm run build` in `apps/mission_control` | Passed |
| Model connections | `uv run --all-packages python -m pytest -q evals/test_model_connections.py` | 4 passed in 14.77 s (rerun at `e9832c3`) |
| Model connections, real CLIs | Settings → Model connections → Test, then one chat question, in the running demo | Claude CLI (`claude-sonnet-5-5`): passed in 3.6 s and the chat answered. Codex CLI: passed in 6.3 s and the chat answered. Screenshots in `artifacts/model-connections/real-*.png` |
| Model connections, browser check | `scripts/capture_model_connections.py` (real daemon, fake CLIs, headless Chromium at 1440×900) | Five screenshots in `artifacts/model-connections/01-05*.png` |
| Voice Enter-to-send, real browser | Playwright Chromium against the running demo (port 5173). Fake microphone playing an ElevenLabs recording of "Which request needs my decision?". One run per case | **Enter:** chat request sent 0.9 s after the key press, no countdown shown, and Tern answered with the pending switchgear approval (`artifacts/voice/enter-sends-tern-answers.png`). **Tap:** countdown shown, nothing sent automatically during the check. No page errors |
| Frontend after the voice change | `npx tsc --noEmit`, `npm run build` | Clean; build passed |

Tests added during the work:
- **Real-number tests:**
  - a recorded Claude result run through the provider, telemetry and the usage report gives $0.0003011, equal to the CLI's own figure;
  - a mixed Sonnet+Haiku call gives $0.0419488, equal to the CLI's own figure;
  - tokens are taken from `modelUsage`.
- **Reminder loop:** `test_confirmation_stops_reminders_and_survives_restart`, run with and without a restart.
- **Email:** a test that Amber's own outbound copy is never listed as inbound.
- **Quote ordering:** a regression test for each edge case in `evals/test_quote_versions.py`.
- **Billed mode:** checked against a local stub server, with a leak scan for the key.

### 4.2 Disruption suite: 12/12 PASS, twice

Command: `uv run --all-packages python scripts/run_disruption_suite.py --output <fresh dir>`, run twice in a row with synthetic fixtures and zero model calls. The times below include process startup, parsing, polling and cleanup on a shared machine.

| Scenario | Both runs | Run 1 s | Run 2 s |
|---|---|---:|---:|
| absent_approver | PASS | 29.056 | 30.346 |
| ambiguous_reply | PASS | 26.009 | 27.646 |
| crash_during_send | PASS | 35.839 | 47.671 |
| delivery_date_change | PASS | 26.970 | 30.092 |
| duplicate_email | PASS | 31.627 | 29.150 |
| erp_outage | PASS | 33.777 | 32.621 |
| late_reply | PASS | 38.246 | 28.732 |
| missing_certificate | PASS | 28.295 | 26.783 |
| no_reply | PASS | 26.947 | 27.883 |
| out_of_order_revision | PASS | 27.475 | 39.146 |
| price_after_approval | PASS | 33.530 | 32.577 |
| price_before_award | PASS | 30.285 | 28.785 |
| **Total** | **12/12** | **368.064** | **381.440** |

Progress during the day: 3 PASS, 1 FAIL, 8 not supported → 10 PASS, 2 FAIL → 12 PASS (fixes 3.1 and 3.2). Scenario criteria and the adapter were not loosened.

---

## 5. Real-model runs and their cost

**How the runs were made.**
- **Machine and code.** On the development workstation, from frozen worktrees.
- **Command:** `scripts/live_model_runs.py --scenarios heldout,demo --heldout a_unfamiliar_job_waits_and_loop --repeats 1 --concurrency 1 --state-timeout-s 600`, with one model per invocation.
- **Codex** ran from a freshly logged-in, isolated `CODEX_HOME`.
- **Claude** ran through `claude -p` with the isolation flags.
- **Dollar figures.** Imputed at list price (LiteLLM snapshot of 2026-12-08, matching the vendor pages). They are not a bill. "CLI $" is Claude's own `total_cost_usd`.

### 5.1 Final runs

| Model | Scenario | Outcome | Pass | Calls | Uncached in | Cache read | Cache write | Output | Total tokens | Imputed $ | CLI $ | Wall s | Commit |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| gpt-6.1-terra (low) | heldout | CAPABILITY_GAP | no | 1 | 25,996 | 0 | 0 | 244 | 26,240 | 0.0272 | – | 17 | 1643380 |
| gpt-6.1-terra (low) | demo | PASSED (14 steps) | yes | 6 | 115,919 | 71,808 | 0 | 6,029 | 193,756 | 0.1497 | – | 170 | 1643380 |
| claude-sonnet-5-5 | heldout | PLANNED | yes | 1 | 1,285 | 2,993 | 742 | 3,171 | 8,191 | 0.0349 | 0.0349 | 25 | 1643380 |
| claude-sonnet-5-5 | demo | PASSED (14 steps) | yes | 6 | 68,857 | 10,883 | 65,623 | 12,262 | 157,625 | 0.3840 | 0.3840 | 105 | 1643380 |
| claude-haiku-5-5 | heldout | REJECTED by the plan validator | no | 1 | 1,285 | 3,373 | 386 | 5,664 | 10,708 | 0.0031 | 0.0031 | 27 | 1643380 |
| claude-haiku-5-5 | demo | parked: "no eligible vendor" escalation | no | 4 | 61,652 | 9,231 | 57,288 | 17,988 | 146,159 | 0.0267 | 0.0267 | 680 | 1643380 |
| gpt-6.1-sol (low) | heldout | CAPABILITY_GAP | no | 1 | 25,642 | 0 | 0 | 267 | 25,909 | 0.0540 | – | 22 | 49ef68c |
| gpt-6.1-sol (low) | demo | FAILED (before fix 3.3) | no | 5 | 161,401 | 0 | 0 | 6,599 | 168,000 | 0.3888 | – | 771 | 49ef68c |

How to read it:

- **gpt-6.1-sol was not rerun on the final commit.** The Codex subscription hit its usage limit (reset 20:36 IST).
  - Amber reported `LLM_RATE_LIMITED` and parked the quotes for a human rather than guess. That is the safe behaviour.
  - Sol's row is from the earlier commit, before the revision fix.
- **Haiku's demo failure is a misreading.** It misread compliance item R-08, so every vendor looked ineligible. Amber refused to award and escalated.
- **Codex carries about 25.6–26K input tokens per call of its own.**
  - With the user's normal `~/.codex`, a Sol call used 27,765 input tokens; with an isolated, freshly logged-in home it used 25,642.
  - So about 2K came from the user's configuration and the rest is the CLI's built-in instructions.
- **gpt-6.2-sol was removed from the run matrix** at the owner's request. "Sol" means gpt-6.1-sol only.

### 5.2 The reminder loop rerun (commit 3a7e27c, one run each)

| Model | Outcome | Tokens | Imputed $ = CLI $ |
|---|---|---|---|
| claude-haiku-5-5 | PLANNED with `until_event`; job SUCCEEDED | 9,894 | 0.0031 |
| claude-sonnet-5-5 | Used `until_event` but wrote an unbounded wait and a malformed match; REJECTED by the validator | 7,484 | 0.0353 |

Codex models were not rerun (usage limit).

### 5.3 Cross-checks

- **Token counts.** On every final run, CLI stdout, Amber spans and CLI transcripts gave identical token totals: the reported differences are all 0.
- **Claude dollar figures.** Imputed list price equals the CLI's `total_cost_usd` to 1e-8:
  - on all 11 recorded Claude calls of the clean run, re-imputed after fix 3.6: Haiku heldout 0.00280263, Haiku demo 0.02309028, Sonnet heldout 0.04194880, Sonnet demo 0.36999360;
  - on every Claude row in 5.1.

### 5.4 Earlier run on the user's normal `~/.codex` (superseded)

A first local matrix (commit `b74f964` and later) ran with the user's normal Codex home. The runner process was killed at run 7 of 8, likely out of memory (not confirmed), and pass/fail results were lost. Its token logs gave:

| Model, scenario | Uncached input | Output | Imputed cost |
|---|---|---|---|
| Sol, held-out goal | 27,765 | 278 | $0.0583 |
| Sol, demo | 170,756 | 6,596 | $0.4075 |
| Terra, held-out goal | 27,699 | 262 | $0.0290 |
| Terra, demo | 120,794 (plus 49,664 cache read) | 5,076 | $0.1487 |

These are superseded by 5.1.

---

## 6. The one billed run

**How it was run.**
- **Command.** `scripts/live_model_runs.py --matrix config/live_model_matrix_billed.yaml --scenarios demo --billed-key-file <file> --max-usd-billed 2`, from a frozen worktree at `7da7f69`.
- **Key handling.**
  - The key was read from a file and found in no output file afterwards (grep over the run directory and its log: 0 files).
  - The key file was deleted after the run.

| Model | Scenario | Pass | Billed calls | Input | Cache read | Cache write | Output | Total tokens | Billed $ | Span $ | Wall s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| claude-sonnet-5-5 (metered API) | demo, 14 steps | **yes** | 8 | 142,695 | 0 | 0 | 12,013 | 154,708 | **0.40552** | 0.40552 | 88 |

- **How the figure is made.** $0.40552 = 142,695 × $2/M + 12,013 × $10/M, from the API's own `usage` on each response, recorded in spans with `basis=billed`. There were no non-billed live spans.
- **Comparison with the subscription CLI.** The same demo on the Claude Code CLI cost $0.3840 at list price (6 calls, 157,625 tokens), with most input written to and read from the prompt cache. The metered provider sends no cache control, so all its input was billed at the full rate. **Adding prompt caching to the metered provider is the clearest next saving.**
- **NOT VERIFIED:** the figure was not compared with the Anthropic console invoice.

---

## 7. Live email against real Gmail

**How it was run.**
- **Command.** `scripts/verify_live_mail.py --single-account-file <one Gmail account with an app password>`, at commit `e5ace9d`.
- **Result.** **PASS 14/14**: C01–C13 and C15. C14 is the dry-run send count and does not apply live.

| Check | What it proved on real Gmail |
|---|---|
| C01–C03 | TLS login, Sent folder found (`[Gmail]/Sent Mail`), clean baseline, inbox position seeded |
| C04 | A stranger address, the account's base address and a wrong plus-tag are all refused, with nothing reaching SMTP |
| C05–C07 | The daemon was SIGKILLed after Gmail accepted the RFQ. On restart the journal said `SUBMITTING`; reconciliation found the message in Sent by Message-ID and marked it `SENT`. **No second send** |
| C08–C09 | Exactly one RFQ in the vendor inbox; Message-ID preserved |
| C10–C11 | The vendor reply, with a PDF quote, was stored once across two polls and threaded by In-Reply-To. Amber's own RFQ copy was skipped. Gmail rewrote the reply's From to the base address, and matching still worked |
| C12–C13 | The attachment matched byte for byte (sha256); the inbox position survived a restart |
| C15 | The password appears in no log, journal or report |

The first attempt used two accounts and failed at login: the passwords given were the normal account passwords (13 and 15 characters), and Gmail refuses those for IMAP. The single-mailbox mode was built so one app password is enough. The files holding the normal passwords were deleted.

**NOT VERIFIED:** the two-mailbox mode live, and providers other than Gmail.

---

## 8. How the work was run

- **Machines.**
  - The development workstation: 4 cores, 7 GB RAM.
  - The Mac mini, for most of the parallel agents.
- **Agents.** About 30 delegated tasks over the day, across:
  - Codex (gpt-6.1-sol, gpt-6.1-terra), locally and on the Mac mini;
  - the Claude pool (Opus 5.5, Sonnet 5.5);
  - mk-jio (Gemini 4 Hydrogen).
- **Isolation.** Each agent worked in its own git worktree and pushed its own branch. All merges were serialized on `design/independent-workspace`, with targeted tests before each push.
- **Limits hit.**
  - The Codex usage limit was reached twice. Two tasks moved to the Claude pool, and the final Sol rerun was not possible.
  - The Claude pool was rate-limited once earlier in the day.
  - One local agent and one runner were killed, likely out of memory (not confirmed). After that, live runs ran one model at a time, with nothing else heavy alongside.
- **Credentials.**
  - The Anthropic key and the Gmail credentials came through private secret cards and were written only to files outside the repository.
  - No key appeared in code, logs, commits or task briefs.
  - Credential files of the CLIs were never read.

---

## 9. NOT VERIFIED and open items

| Item | Status |
|---|---|
| gpt-6.1-sol on the final commit (demo and held-out goal) | Not run: Codex usage limit |
| gpt-6.1-sol and gpt-6.1-terra with `until_event` | Not run: Codex usage limit |
| Sonnet's unfamiliar-goal plan with `until_event` | Rejected once by the validator (unbounded wait). One run only; a prompt fix may be needed |
| Haiku demo | Safe escalation, not a pass (R-08 misreading) |
| Billed figure vs the Anthropic invoice | Not compared |
| Prompt caching on the metered Anthropic provider | Not implemented; it would lower the billed input cost |
| Full test suite after the last seven merges | Not rerun (last full run: `1b1acfb`) |
| Two-mailbox live email; non-Gmail providers | Not run live |
| Repeat counts | Every live row is a single run. No averages or variance are claimed |
| UI checks needing a live model (assistant avatar) | Not run. Voice was checked in a real browser (section 4.1) |
| Voice on a real microphone and in non-Chromium browsers | Not run. Only Chromium's fake audio device was used |
| Claude API key option on the Model connections page with a real key | Not run. The key was already spent on the billed run and deleted; it was checked against a local stub only |
| Story titles cut mid-word (backend `message[:100]`) | Seen, not fixed |

---

## 10. How to reproduce

```sh
# Disruption suite (no model calls)
uv run --all-packages python scripts/run_disruption_suite.py --output "$(mktemp -d)/run"

# Live model runs on subscription CLIs (no API key in the environment)
uv run --all-packages python scripts/live_model_runs.py --matrix config/live_model_matrix.yaml \
    --scenarios heldout,demo --heldout a_unfamiliar_job_waits_and_loop --repeats 1 --concurrency 1 \
    --codex-home <isolated, logged-in CODEX_HOME> --max-usd-imputed 2 --out var/live_runs/<new dir>

# The one billed run (key in a file; API key variables unset)
uv run --all-packages python scripts/live_model_runs.py --matrix config/live_model_matrix_billed.yaml \
    --scenarios demo --billed-key-file <file> --max-usd-billed 2 --out var/live_runs/billed-<stamp>

# Live email, one Gmail account with an app password
uv run --all-packages python scripts/verify_live_mail.py --single-account-file <file> --out-dir <private dir>

# Usage page from a real database (read-only)
uv run --all-packages --with playwright python scripts/capture_usage_from_db.py --harness-db <harness.db> --out <dir>
```

Related docs:
- `docs/production/LIVE_RUNS.md`
- `docs/design/independent-workspace/CHAT-AND-VOICE.md`
- `docs/production/LIVE_MAIL.md`
- `docs/production/USAGE_API.md`
- `docs/production/USAGE_SOURCES.md`
- `docs/production/PRICING_SOURCES.md`
- `docs/production/disruption-scorecard.md`
- `docs/production/LIVE_DEMO_REVISION_FIX.md`
- `docs/production/UNFAMILIAR_GOALS.md`
