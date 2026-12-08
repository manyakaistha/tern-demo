# PROGRESS

Coordinator-only file: updated once per slice, after that slice's `make verify` is green.

| Slice | Branch | Status | Verify evidence |
|---|---|---|---|
| W1.1 Bootstrap, contracts, codegen | `slice/1-bootstrap` | DONE (2026-11-24) | `make verify`: blueprint 8/8 PASS; codegen drift OK; lint OK; pytest 15 passed |
| W1.2 Durable engine + invalidator | `slice/2-engine` | DONE (2026-11-24) | `make verify`: pytest 27 passed. Gate T-01 real SIGKILL x2 windows: 1 mail/vendor, resume reconciles; gate T-03 Rev B: 8 re-run / 3 satisfied / 3 pending / 20 untouched == oracle, stale nonce -> STALE_NONCE, seq unchanged. Gates 10/10 repeat runs green. **DBOS fallback NOT triggered.** |
| W1.3 Inbound amber-computer MCP | `slice/3-inbound-mcp` | DONE (2026-11-24) | `make verify`: blueprint 8/8 PASS, codegen OK, lint OK, pytest 32 passed. e2e: real `mcp` Client over Streamable HTTP vs `amberd` subprocess (SIGKILL + restart between duplicate creates); 9 tools advertise exact contract in/out schemas; every OK+ERROR response passes `validate_boundary` with 0 unexpected nulls. |
| W1.4 Hardening (advisor review) | `slice/w1-hardening`, `slice/w1-freeze-surfaces` | DONE (2026-11-24) | Fixed a race in which a node invalidated mid-run committed its stale result (commit-time read validation plus claim-attempt checks); the regression test fails on the old code and passes now. `register_tool` proven on all 46 tools; shared `BlobStore` frozen; `servers/` collected. |
| W2.1 Rendered fixtures and document parser | [#1](https://github.com/manyakaistha/amber-computer/issues/1) | Done at `8594a1f` | `make verify` passed with 82 tests. |
| W2.2 Bid leveling and compliance | [#2](https://github.com/manyakaistha/amber-computer/issues/2) | Done at `cdfd225` | `make verify` passed with 199 tests and 4 live tests deselected. |
| W2.3 Schedule risk and stateful connectors | [#3](https://github.com/manyakaistha/amber-computer/issues/3) | Done at `dc5b4a6` | `make verify` passed with 265 tests and 4 live tests deselected. |
| Rendered document integration | [#8](https://github.com/manyakaistha/amber-computer/issues/8) | Done at `6b20f90` | `make verify` passed with 266 tests and 4 live tests deselected. The rendered specialist test matches the leveling, compliance, and schedule oracles. |
| Permanent connector refusal | [#6](https://github.com/manyakaistha/amber-computer/issues/6) | Done at `84f95c0` | `make verify` passed with 267 tests and 4 live tests deselected. Replaying a refused key makes no lookup or send. |
| W2.4 Cross-server procurement and contract pinning | [#4](https://github.com/manyakaistha/amber-computer/issues/4) | Done at `c38c139`, tagged `wave2-done` | `uv lock && uv sync --all-packages && make verify` passed. Pytest reported `269 passed, 4 deselected in 115.84s (0:01:55)`. |

## Wave 2 procurement

Enable the seven endpoints named in [servers.yaml](config/servers.yaml) to use [procure_package](config/templates/procure_package.yaml). Run the endpoints and `amberd` against the same blob directory. Configure the email connector to use the ERP directory.

Create a `procure_package` job with a package ID, spec section, budget cap, and vendor pool. Submit a `document_uploaded` event with `payload.kind=procurement_context` and three inline artifacts named `procurement_context`, `specification`, and `allowances`. The first contains JSON fields `award_date`, `erp_item_id`, `budget_code`, and `scope_items`. Submit each rendered response as a `vendor_email` event with `payload.kind=vendor_response` and an EML artifact named `quote:<vendor_id>`. Use the same logical name and a new revision for a superseding quote.

Run `.venv/bin/python -m pytest -q evals/test_wave2_procurement_e2e.py` to exercise this path. The test observes V-C Rev A, then V-B Rev B at $1,318,350. The old nonce returns `STALE_NONCE`. Four RFQs go to ERP recipients, and approval creates one ERP PO draft. A second test tampers with an advertised schema and observes a blocking ticket.

## Wave 3

| Issue | Status | Commit | Verify evidence |
|---|---|---|---|
| [#7](https://github.com/manyakaistha/amber-computer/issues/7) Frozen connector contracts | Done | `9c1724c` | `make verify`: 269 passed, 4 deselected. |
| [#9](https://github.com/manyakaistha/amber-computer/issues/9) Pooled MCP, breaker, T-12 recovery | Done | `5feb1c1` | `make verify`: 271 passed, 4 deselected. |
| [#10](https://github.com/manyakaistha/amber-computer/issues/10) Goal planner, `steer_job`, verified reports | Done | `84519d7`, `ef04223` | `make verify`: 273 passed, 4 deselected in 385.22s. |
| [#12](https://github.com/manyakaistha/amber-computer/issues/12) Static bearer auth for `amberd` | Done | `0271029` | `make verify`: 277 passed, 5 deselected in 367.97s. |
| [#5](https://github.com/manyakaistha/amber-computer/issues/5) Provider-pluggable extractor | Code landed | `0271029` | Live Groq record/replay eval: 2 passed. |
| [#11](https://github.com/manyakaistha/amber-computer/issues/11) Job Type #2, chase late submittals | Done | `95bdf13`, `6557b71`, `7f5de17` | `make verify`: 283 passed, 5 deselected in 310.28s. Exactly 5 emails (T-15), 0 duplicates across replay and SIGKILL. |
| [#13](https://github.com/manyakaistha/amber-computer/issues/13) Live T-17 economics | **Open: INCONCLUSIVE** | `47d00a6` and the live passthrough fix | Reporter merged; `make verify`: 288 passed. No Anthropic or OpenAI key is available. A one-run Groq test made 1 real call, then hit HTTP 413 on the V-A and V-B quotes. |

### Running T-17

Run `uv run --all-packages python evals/report_economics.py --runs 10 --live` with `ANTHROPIC_API_KEY` (or `OPENAI_API_KEY` and `--model`) set. The report is written to `var/economics/<UTC stamp>/report.{md,json}`. The verdict is `MEASURED` only for a clean live production run in which every specialist call carries usage. Replay runs and Groq runs are always `INCONCLUSIVE`.

### Known Wave 3 limits

- `verify/narrative_numbers.py` is vacuous until LLM prose reaches the reports.
- Specialist LLM cost is captured on `MCP_CALL` spans (`attrs.specialist_usage`). It is not added to `jobs.spent_usd` or the `max_usd` guard.
- Job #2 does not yet parse replies or move submittal-log updates from DRAFT to COMMIT (blueprint steps 6 and 7).
- `make verify` can time out on the V-C OCR node when heavy e2e work runs concurrently on this 4-core host. Run the gate on an idle machine.

## Wave 4

| Item | Status | Commit | Verify evidence |
|---|---|---|---|
| W4.0 Native Windows support (prerequisite for the rest of Wave 4 on this host) | Done | `baf9fda`, merged at `c209276` | Windows 11, Tesseract 5.4 on PATH: lint OK (162 runtime files); `pytest -m "not live"`: 288 passed, 5 deselected in 963.60s, 0 skipped. Linux (WSL Ubuntu, uv 0.11.25, Python 3.13): `test_t04_docs_generate` 2 passed (fixture bytes unchanged); kill9, inbound MCP, connector harness and engine tests 14 passed. |
| [#15](https://github.com/manyakaistha/amber-computer/issues/15) Mission Control UI + amberd `/api` REST/SSE | Done | `e21fcb2`, merged at `60e1a07` | Gate on e21fcb2: lint OK (166 runtime files); `pytest -m "not live"` 295 passed, 5 deselected in 944.56s. Coordinator browser check against a live amberd: DAG, node drawer, citation bbox on text, table-cell and the skewed V-C scan, HITL inbox, live STALE_NONCE refusal, Economics ESTIMATE badge. |
| [#17](https://github.com/manyakaistha/amber-computer/issues/17) `verify-amber` release-gate skill | Done | `54353ee`, `0bc44db`, merged at `0b2d2a0` | doctor.py flags CPU load and stray gate processes; T-15 eval 2 passed; codegen and lint OK; blueprint verifier 8/8 on Windows and on Linux (WSL). |
| [#16](https://github.com/manyakaistha/amber-computer/issues/16) One-command demo runner | Done | `c1fc44a`, `cf60de9`, `c6b83d0`, merged at `579f9e9` | Worker proof: crash returns code 9, resume brings amberd back, mail.db has 9 OUTBOUND messages and 0 duplicate keys; a fresh-clone run passed. Coordinator run from main: `scripts/demo.py --fresh --no-hold --ui none` ran both jobs in 72.5s (job #2 SUCCEEDED; procurement job #1 stops in WAITING_HUMAN at the Rev B award ticket by design — corrected in Round 1, #26), with all ports free after teardown. Audit fixes: `/api` limit clamp and artifact-id fullmatch (7 API tests pass). |
| [#18](https://github.com/manyakaistha/amber-computer/issues/18) `/interrogate` review and fixes | Done | `5740f03`, `09438f2`, merged at `71ad0bb` | 7 findings fixed: terminal-job steering returns CONFLICT with no write; cancelled jobs never claim nodes; reports enforce F2/F3 completeness and F5 cited-text support and flag ARITHMETIC_DELTA; T-17 refuses MEASURED without cost capture; planner usage recorded on every call. `evals/test_interrogate_fixes.py` 22 tests. Reviewer was Claude only (no cross-family model available). |
| [#19](https://github.com/manyakaistha/amber-computer/issues/19) Architecture doc, demo script, 10-slide deck | Done (video needs a human) | `451f2cf`, `201b4ac`, `23353e7`, `303e1b3`, plus release-day corrections | Every demo beat checked in a live `scripts/demo.py --fresh --manual-rev-b --ui dev` run in the browser; the script names the observed evidence per beat. Haiku audit removed claims of a CRITICAL ticket, model routing, AP/legal templates and an enforced $5 guard. |
| Release gate | Green | `a6345b2` (gate ran on `ee4823e`) | Windows 11, Tesseract 5.4: blueprint verifier 8/8; codegen OK; lint OK (166 runtime files); `pytest -m "not live"` **317 passed, 5 deselected in 953.63s**. First attempt failed 3 tests from host state (CRLF working copies in a pre-`.gitattributes` checkout; Tesseract not on the gate shell's PATH); `doctor.py` now checks EOL drift. |
| Mission Control demo fixes | Done | `7a351e0`, merged at `39805a3` | Header badge turns Offline 2.5 s after Simulate crash (health probe + silence watchdog) and Live 8 s after Resume; verified-report warnings render (bid tab shows ARITHMETIC_DELTA 54000). `npm run build` OK; browser-checked. |
| [#20](https://github.com/manyakaistha/amber-computer/issues/20) Mission Control clarity | Done | `4089931`, merged at `cb68a84` | Chromium against the real demo stack at 1440 × 900 and 960 × 720. Verified the decision summary, Rev B (V-C → V-B, 5 re-run and 21 reused), HTTP 409 `STALE_NONCE`, approval through completion, PDF text/table/skewed scan highlights, late-submittal follow-ups, and crash/resume. Demo dialog checked down to 900px. Build, invariant lint, and both Python gates passed (317 passed, 5 deselected each). Screenshots and logs in `var/ux-proof/`. |

## Round 1 (issue #28)

| Issue | Status | Commit | Verify evidence |
|---|---|---|---|
| [#21](https://github.com/manyakaistha/amber-computer/issues/21) R1-M1a containment | Done | `8bc0b83`, merged at `4c589d8` | Coordinator run on merged main: `pytest evals/test_r1_containment.py evals/test_connectors_ledger_contract.py evals/test_wave2_procurement_e2e.py evals/test_inbound_mcp_e2e.py evals/test_t01_kill9_resume.py -m "not live"` → 16 passed in 145.34s; lint OK (166 runtime files). Cancel never dispatches; `rfq_round` refused at public admission; standalone mail is directory-guarded and fails closed; seeded approvals are `script:`. |
| [#23](https://github.com/manyakaistha/amber-computer/issues/23) R-08 part (causal satisfaction) | Done | `408bcb5`, merged at `2af4240` | r08_causal + T-03 + wave2 + inbound + containment: 13 passed in 125.64s. X2 leaves `await_quotes` WAITING; T-03 sets unchanged. |
| [#26](https://github.com/manyakaistha/amber-computer/issues/26) phase 1 (README, deck, policy) | Done (phase 2 after #25) | `5603b9c`, merged at `25080b8` | Marp render: 10 slides; `git grep TBD docs/deck`: team names only. |
| [#22](https://github.com/manyakaistha/amber-computer/issues/22) R1-M1b dispatch gate + award packet | Done | `141729b`, `f9bde26`, merged at `be86576` | 15 affected files incl. T-01/T-03/wave2/T-15/r1_dispatch_gate: 87 passed in 219.11s; lint OK (167); codegen OK. Demo: award ticket vendor $1,294,350 / adders $24,000 / leveled $1,318,350, PO effect `amount_usd=1294350` with terms, 9 receipts CONSUMED. Opus review: 1 must-fix + 4 should-fix fixed; mutation check confirms the in-flight invalidation test. |
| [#23](https://github.com/manyakaistha/amber-computer/issues/23) R1-M1c escalations, call-start records, R-08 | Done | `408bcb5`, `bbc9957`, `20bd7aa`, merged at `2af4240`, `873698f`, `37c09e8` | Wave2 + T-01/T-03/dispatch gate/R-08/containment/economics/contracts: 61 passed; `evals/test_r1_call_trace.py` 1 passed ×2 on the coordinator host (×3 by the worker). Demo: V-A $54k discrepancy escalation with citations opened before "Approve V-B Rev B"; verdicts list V-A..V-D. |
| [#24](https://github.com/manyakaistha/amber-computer/issues/24) extractor guards slice | Merged (intake and dates slices in progress) | `b787f05`, merged at `00571bf`, blueprint sync `5fd6a65` | Three specialist servers + T-05/T-06/T-09 oracles + wave2 e2e + contracts: 164 passed (+ contracts 21 passed after blueprint sync); lint OK (171); codegen OK. |
| [#24](https://github.com/manyakaistha/amber-computer/issues/24) R1-M2 honest intake + dates + guards | Done | guards `b787f05`; intake `9e65aaa`, `ae1ad97`; dates `6972008`; merged at `00571bf`, `aa8a256`, `9261530` | Intake merge: 10 files incl. wave2/T-12/inbound/job2 → 112 passed in 333s. Final merged tree: dates_award + intake + dispatch gate + T-03/T-09/T-12 + wave2 + inbound + call_trace + engine + contracts → 114 passed in 352s; lint OK (171); demo completes. Both official sentences plan or open per-field tickets; unknown → 1 capability-gap ticket, 0 ledger rows; past order_by and $1 cap → tickets, 0 PO rows, no FAILED node. |
| [#29](https://github.com/manyakaistha/amber-computer/issues/29) R1-M5 CLI subscription providers (owner request) | Done (live smoke tests left to the owner) | `7209547`, `0b6fcbc`, merged at `bd12eb5` | Offline only (fake CLI, zero live spend): specialist_common + cli_providers + engine + contracts + economics + interrogate + extractor providers → 106 passed, 4 deselected; T-12 + dispatch gate + wave2 + dates_award → 33 passed in 215.65s; lint OK (174); codegen OK. 2 live tests collected, not run. |
| [#25](https://github.com/manyakaistha/amber-computer/issues/25) R1-M3 days-long proof | Done | `ee500e6`, `41c42da`, `f23716f`, merged at `7894f2c` | Merged tree: days scenario + wave2 + T-01/T-03/T-12 + dispatch gate + dates_award + intake + engine (incl. rate-limit) + contracts → 123 passed in 366.53s; lint OK (176); codegen OK. Scenario: day 0 RFQs; day 3 exactly 1 approved reminder; day 5 exactly 1 escalation; late Rev B re-runs the frozen dirty set once; ERP outage parks; kill -9; restart → SUCCEEDED + COMPLETED_WITH_HANDOFF, 1 PO, 0 repeated logical sends, proof export present. Receipt expiry → fresh approval → exactly 1 send. Coordinator live demo: `/demo/advance` {days:3} moved the engine clock 3 days; `/demo/proof` and `/demo/proof.md` served. |
| [#26](https://github.com/manyakaistha/amber-computer/issues/26) R1-M4 README, deck, demo-script truth sync | Done | `5603b9c`, `43bab8c`, `4b483de`, merged at `25080b8`, `bdd672a` | Marp render: 10 `<section>`; `git grep TBD docs/deck`: team names only; no `R1-FINALIZE` left; Haiku citation check of ~85 claims: 3 issues found and fixed. Challenge 1.3 declared. |
| Full non-live gate #1 (after #21–#25) | Green after one fix | gate on `9647dfe`, fix `9fab642` | `pytest -m "not live"`: 464 passed, 1 failed, 7 deselected in 1212.54s; the failure was a Windows post-kill `disk I/O error` read in `test_r1_days_scenario.py`, fixed with `evals/sqlite_after_kill.py`; that file then 5 passed in 122.80s. |
| [#27](https://github.com/manyakaistha/amber-computer/issues/27) R1-M6 reply loop (A) + catalog planner (B) | Done (live planner recording left to the owner) | A `f4659c1` merged at `441ad54`; B `1fea687` merged at `e96ed45` | A: affected set 115 passed in 130.19s, lint OK (180), codegen OK; B: 132 passed in 40.49s. Planner off unless `AMBER_CATALOG_PLANNER=1`; replay fixtures hand-authored |
| Full non-live gate #2 (final, after #27) | Green | gate on `b1ce931` | `uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider -q`: 506 passed, 7 deselected in 1194.78s (Windows 11, single run, no reruns) |
| [#31](https://github.com/manyakaistha/amber-computer/issues/31) R1-M6 post-audit fixes (13 items) | Done | merges `f78351b`, `b16d479`, `4bf4086`, `e5b61ef`, `45e6409` | New tests fail on pre-fix code for #1, #2, #3, #4, #5, #7, #10; superseded receipts kept via FAILED tombstone ledger row (EXPIRED status needs a contract change) |
| Full non-live gate #3 (after #31) | Green | gate on `45e6409` | `uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider -q`: 567 passed, 7 deselected in 1182.47s; lint OK (181); codegen OK (Windows 11, single run, no reruns) |

## Enterprise queue (issue #32)

Integration branch `integration/enterprise-wave-a` (not merged to `main`; the owner merges). Draft PRs target it.

| Issue | PR | Status | Head | Verify evidence |
|---|---|---|---|---|
| [#34](https://github.com/manyakaistha/amber-computer/issues/34) E0 proof export, trace, cost | #44 | Draft, integrated | `9132194` | e0 16 passed; C-06/C-07 tests fail on pre-fix code |
| [#35](https://github.com/manyakaistha/amber-computer/issues/35) E1 identity, RBAC, vault, mandates | #47 | Draft, integrated | `45c52fd` | e1+w4+inbound 26 passed; opt-in via `AMBER_IDENTITY_DB` |
| [#36](https://github.com/manyakaistha/amber-computer/issues/36) E2 Gmail remote MCP ingest | #48 | Draft, integrated | `da9e210` | e2+mcp_email+contracts+inbound 73 passed; mock Streamable-HTTP Gmail MCP |
| [#37](https://github.com/manyakaistha/amber-computer/issues/37) E3 MCP interop, `remote_mcp.py` | #45 | Draft, integrated | `2ac9fab` + fix `48474d8` | e3 37 passed; no failover after a write may have been sent |
| [#38](https://github.com/manyakaistha/amber-computer/issues/38) E4 backup/restore, retention, migrations | #46 | Draft, integrated | `8d839d7` | e4 18 passed; restore after kill sends exactly once |
| [#39](https://github.com/manyakaistha/amber-computer/issues/39) E5 outbound, UNKNOWN_OUTCOME | #52 | Draft, integrated | `0f38c4d` | e5 34 passed; ledger CHECK + migration v1 |
| [#40](https://github.com/manyakaistha/amber-computer/issues/40) E6 construction workflows | #53 | Draft, integrated | `67586e7` | e6 44 passed; 6 PO lifecycle tools in contract (61 tools / 12 servers), optional behind `--enable-lifecycle` |
| [#41](https://github.com/manyakaistha/amber-computer/issues/41) E7 adaptive planning | #51 | Draft, integrated | `001b104` | e7 35 passed; held-out live run is the owner's |
| [#42](https://github.com/manyakaistha/amber-computer/issues/42) E8 Mission Control workspace | #49 | Draft, integrated | `c99579c` | e8+w4+e1+e3 46 passed; `npm run typecheck && npm run build` OK; local browser path checked |
| [#43](https://github.com/manyakaistha/amber-computer/issues/43) E9 remote MCP adapters | #50 | Draft, integrated | `7486087` | e9 23 passed; tool names are public-doc defaults |
| Full non-live gate on integration | — | Green after two integration fixes | `1a9de5c` | `uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider -q`: 850 passed, 8 deselected in 1741.87s (Windows 11, single run). Earlier runs: 36 failed on `8d5f27b`, 21 failed on `05ef1e9` (optional PO tools), fixed in `05ef1e9` and `1a9de5c` |
| Full non-live gate, README record | — | Recorded 2026-12-07; superseded by the later gate run | `e591a9e` | `uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider -q`: 1020 passed, 8 deselected in 389 s (Mac mini, Apple silicon, macOS 27, single run). Historical row: the README quoted this number before the connectors and Unrestricted-mode merge. |
| Full non-live gate, baseline for integrity fixes | — | Recorded 2026-12-08 | `0582dfd` | Same command: 1058 passed, 8 deselected in 393.54 s (`var/integrity-audit/baseline-gate-0582dfd.log`). Fresh gate after the integrity fixes (f0069c8 tree): 1058 passed, 8 deselected in 424.75 s. |
