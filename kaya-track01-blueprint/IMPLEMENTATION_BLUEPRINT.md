# Amber Computer: Track 01 Implementation Blueprint

**Kaya AI Grand Challenge, Edition 2 ("The Dawn of Superintelligence"), Professional Division, Track 01: Amber General Intelligence**

Status: build-ready plan, written 2026-11-24. Executable parts are verified with `python tools/verify_blueprint.py` (see [§16](#16-verification-log)).

| Folder | Contents |
|---|---|
| `schemas/` | Database DDL and the JSON contracts, all executed. |
| `fixtures/` | The scenario file and the ground truth computed from it. |
| `tools/` | The ground-truth oracle, a kill -9 prototype, an MCP smoke test, the cost estimator and the verifier. |
| `research/` | Raw research notes from four parallel workers, with sources. |

---

## 0. Decisions on one page

| Decision | Choice | Why (one line) |
|---|---|---|
| Language | **Python 3.12** for all backend code; TypeScript only for the Mission Control UI | The MCP SDK, Anthropic SDK, Docling, numpy and networkx are all first-class in Python; one language for 4 engineers. |
| Durable runtime | **Hand-rolled event-sourced engine on SQLite (WAL, `synchronous=FULL`)**. Fallback: DBOS Transact 3.6.0. | No engine gives dirty-node DAG invalidation, so we build that layer anyway. Owning the log gives one source of truth, a testable kill -9 path, zero infrastructure, and the resellable IP. |
| Store | SQLite per system of record. Postgres port is a documented swap, **untested**. | No Postgres on the dev machine. SQLite WAL is crash-safe and runs from one command, which judges value under Build quality. |
| MCP | `mcp==2.3.0` (`MCPServer` / `Client`), Streamable HTTP | Verified on this machine. Plain job-handle tools work on every client; the Tasks extension is an optional layer. |
| LLMs | Claude Opus 5.5 for planning and the award memo; Sonnet 5.5 for extraction and judgement; Haiku 5.5 for triage and ticket text; **deterministic code for every number, date, total and ranking** | Accuracy is 40% of the score; arithmetic and date hallucinations cannot happen if the LLM never produces those values. |
| Citations | Our own parser block IDs (page and bbox), cited by the LLM and re-verified by string match | The Claude Citations API cannot be combined with structured outputs (HTTP 400), and its PDF citations are page-level only. |
| Flagship | 480 V main switchgear, the Challenge 1.2 example, re-based on **Spec 26 23 00** (not 26 24 13) | 26 24 13 is *Switchboards* (UL 891); UL 1558 LV switchgear is 26 23 00. The domain judge would catch this. |
| Generality proof | Second job type: **"Chase every submittal more than a week late"** (the Challenge 1.1 example) on the same harness | Judges try agents on examples *they* choose; a single hard-wired flow loses the 40% for Accuracy. |
| Scope cut | No Temporal, K8s, vector DB, fine-tuning, LangGraph, voice, or web-scraped vendor discovery | See [§6.4](#64-cut-explicitly-out). |

---

## 1. Hackathon facts (verified) and premise corrections

Sources were fetched on 2026-11-24; full notes are in `research/01-hackathon-kaya.md`. Devpost blocks WebFetch (403), so the pages were read with curl.

| Fact | Value | Source |
|---|---|---|
| Event | Kaya AI Grand Challenge Edition 2. Online Round 1, then a live finale. | https://kaya-ai-grand-challenge.devpost.com/ |
| Divisions | Students and Professionals; same tracks, ranked separately. Teams are **2-4 people**; no solo entries. Mixed teams enter Professionals. | https://kaya-ai-grand-challenge.devpost.com/rules |
| Round 1 | Opened **Nov 9**; problems already released. | /rules |
| Submission window | **Nov 30, 06:00 IST to Dec 6, 23:45 IST** | https://kaya-ai-grand-challenge.devpost.com/details/dates |
| Results / finale | Top 10 announced Dec 12 and Round 2 starts. Live finale Dec 17, Mumbai. Round 2 gives "extra weight on how much the agent improved during Round 2"; the size of that extra weight is `[Not publicly listed]`. | /rules, /details/dates |
| Judging | **Accuracy 40%**, **Customer value 30%**, **Trustworthiness 20%**, **Build quality 10%** (easy to run, cost and speed, code quality). Organizers say "not sure, check with a human" beats a confident wrong answer. | /rules |
| Deliverables | Track, challenge and division; repo with a README (setup and run); demo video **≤ 5 min**; pitch deck of **8-10 slides**; team names and affiliations. **No working repo or video means ineligible.** Must name all models used, with cost per run and rough response time per run. | /rules |
| Universal contract | Every entry returns structured JSON, runs as an MCP server, cites sources for every answer, gives a confidence score, hands off to a human when unsure, and **never invents vendors, products or model numbers**. | /rules, /resources |
| Track 01 rules | Ask a human before anything irreversible. Log every action and every specialist call. Keep its own job state, so it can resume after a restart without repeating actions. | Devpost overview (Track 01) |
| Challenge 1.1 | "Amber Computer": any job end to end, including jobs it was not built for. Example: chase every submittal more than a week late. | Devpost overview |
| Challenge 1.2 | Conductor: orchestrate specialist agents. Example goal: "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X". Catch disagreements between specialists. | Devpost overview |
| Challenge 1.3 | Work that takes days: a stream of late replies, slipping dates, missing documents, failing tool calls, and stop/restart. It must never repeat an action. | Devpost overview |
| Specialists | May be our own, mocks, or Track 03 style. Suggested types: bid leveling, schedule/delivery risk, spec/submittal compliance, product discovery, lead-time prediction, vendor discovery and pre-qualification. | Devpost overview |
| Kaya Amber | Kaya's procurement and supply-chain agent. The site names Procore, Autodesk ACC, Trimble, SAP and PeopleSoft integrations; bid leveling; last-mile delivery scheduling; a smart inbox; data center long-lead tracking (switchgear, generators, transformers, cooling). | https://usekaya.ai/products/amber, https://usekaya.ai/industries/datacenter |
| Amber API / MCP spec / tool schemas / confidence format | `[Not publicly listed]`. We design against standard MCP. | research/01 §5 |
| Judges' test datasets, hosting/test access, deck content rules, cost/latency thresholds | `[Not publicly listed]` | research/01 open questions |

**Premise corrections to the original brief.** Each is applied throughout this document.

1. **Time budget.** Round 1 has been open since Nov 9; only the *submission window* is Nov 30-Dec 6. The team has about 12 days from today, not 7. [§13](#13-day-by-day-build-plan) adds a "Day 0" sprint for Nov 24-29.
2. **Spec section.** "Division 26 24 13" is **Switchboards (UL 891)**. A 5000 A, UL 1558 drawout main is **26 23 00 Low-Voltage Switchgear** per UFGS 26 23 00 and Metrolinx's 26 23 00. 26 24 13 is Switchboards in the University of Houston, Wisconsin DFD, Northwestern and VA masters. This is the MasterFormat default, and owners vary; University of Houston even hosts a non-standard "26 2414 low voltage switchgear" (research/02 §3.1). The flagship uses 26 23 00. Getting this right is a credibility point to show the domain judge.
3. **Dates.** "Delivery before May 15" with a fresh RFQ in December is not credible. No public source gives an independent LV-switchgear lead time; the research supports only a wide planning band of about 30-80 weeks for UL 1558 mains (research/02 §2.1-2.2, marked [Inferred]). We adopt the official example ("ordered by 2027-03-15") plus a required-on-site date of **2027-12-01**. The fixture's lead times are synthetic: 28-38 weeks after approved submittals, a P50 of 40-45 weeks from award once the submittal cycle is included (`ground_truth.json`). That puts them at the low end of the band. V-B's 28-week floor sits just below it, on purpose: V-B is the fast bidder.
4. **Generality is scored.** Judges "try each agent on realistic examples". The harness must accept unseen job types, so we demo two templates plus a generic catalog-composed plan.
5. **"Never invent vendors" is a hard rule.** Vendor names come only from the ERP vendor table or inbound mail. Every output passes a check that rejects any vendor, product or model string not found in a source artifact (T-08).

---

## 2. Flagship workflow

### 2.1 The goal Amber hands us (plain English)

> "Get the 480V main switchgear package **SWG-480V-DC02** for **Project Alpha (Data Center Phase 2)** ordered by **2027-03-15**, within **$1.45M**, compliant with Spec **26 23 00** (UL 1558). It's required on site **2027-12-01**. RFQ our prequalified vendors, level the bids including exclusions, check their submittal data against the spec, forecast delivery risk, escalate anything material to me, and prepare the award packet and a draft PO."

### 2.2 Real-world steps, actors, documents, mutations, waits (simulated days)

| Sim day | Step | Actor(s) | Documents | System mutation (connector, mode) | Wait state |
|---|---|---|---|---|---|
| 0 | Parse goal into a GoalSpec; resolve the package across systems | Amber, then Amber Computer | Spec 26 23 00 PDF, drawing equipment schedule, ERP item, P6 task | none (reads) | none |
| 0 | **Plan and communication-envelope approval** (RFQ to V-A..V-D; in-thread follow-ups allowed) | PM | Plan DAG and RFQ draft | HITL ticket | `HITL` |
| 0 | Build and send RFQ package (fan-out ×4) | Amber Computer | RFQ PDF (spec excerpt, scope sheet, bid form) | `email.send_rfq` ×4 (COMMIT, ledger); `erp.rfq_invitations` | none |
| 0-10 | Wait for bids: quorum ≥3 of 4, **or** bid due 2026-12-11; reminder on day 7 to non-responders | Vendors | none | reminder emails (in envelope) | `QUORUM` + `TIMER` |
| 3 | V-D declines (no capacity) | Vendor | email | `erp.rfq_invitations.response=NO_BID` | none |
| 5 | V-A quote: 16-page PDF, line items split across pp.2-3, exclusions in p.14 footnotes, printed total wrong by $54,000 | Vendor | PDF | `vault.put`; `erp.quotes` | none |
| 6 | V-B quote: email + XLSX. Cover email says "per plans and specs"; the data sheet shows **65 kAIC** | Vendor | email, XLSX | as above; the duplicate webhook delivery is deduped | none |
| 7 | V-X unsolicited quote (not prequalified, cheapest face value) | Unknown vendor | email + PDF | flagged, excluded from leveling | none |
| 8-9 | V-C scanned quote; data sheet "attached" but missing; request in-thread; arrives day 9 | Vendor | scanned PDF | in-thread clarification (envelope) | `EVENT` |
| 10 | Level bids, check compliance, entity-resolve, forecast schedule (fan-out) | Specialists | none | none | none |
| 10 | Risk register: V-A's 30-day price validity expires 2027-01-05, before the planned award on 2027-01-11 (E-34) | Amber Computer | none | in-thread validity-extension request (envelope) | none |
| 10 | **HITL: CRITICAL non-compliance** on V-B (R-02, 65 kA < 100 kA), plus evidence conflict with the cover email. PM: "ask for a requote with 100 kA frames." | PM | dual-cited ticket | `email.clarify:V-B` | `HITL` |
| 10 | Arithmetic discrepancy on V-A: use the line-item sum, send an in-thread clarification | Amber Computer | none | `email.clarify:V-A` | `EVENT` (non-blocking) |
| 10 | Provisional recommendation **V-C** → award ticket opened | Amber Computer | award memo draft | HITL ticket | `HITL` |
| 11 | V-A confirms the printed total was a typo | Vendor | email | none | none |
| 13 | **V-B Rev B** (100 kA, +$52,600, 30-34 weeks): supersedes Rev A, so only the V-B branch and downstream nodes are invalidated. Old award ticket SUPERSEDED, new recommendation **V-B** | Vendor, then Amber Computer | PDF Rev B | `vault.put` (supersedes); `erp.quotes.superseded_by` | `HITL` |
| 13 | **HITL: award approval** (irreversible; 90.9% of budget cap) → approve | PM | award packet | `erp.create_po_draft` (**DRAFT**), packet to vault, Slack/Teams notice | none |
| n/a | PO issue: a human releases it in the ERP; the agent never issues it | PM/ERP | none | `po_commits = 0` | none |

The numbers in this table come from `fixtures/ground_truth.json`, computed by `tools/compute_ground_truth.py`:

| | V-A Northline | V-B Tarnhollow | V-C Cobalt |
|---|---|---|---|
| Face value (printed) | **$1,128,400** (lowest; typo) | $1,241,750 | $1,329,000 |
| Line-item sum | $1,182,400 (Δ $54,000) | $1,241,750 → Rev B $1,294,350 | $1,329,000 |
| Leveling adders (allowances sheet) | freight 38,500 + rigging 24,000 + seismic docs 41,200 + FWT 18,600 | rigging 24,000 | none (delivered and set) |
| **Leveled total** | **$1,304,700** | Rev A $1,265,750 → **Rev B $1,318,350** | **$1,329,000** |
| Critical findings | none (FWT minor) | Rev A **R-02 65 kAIC CRITICAL** → Rev B none | none (finish ANSI 49 vs 61: minor) |
| P50 / P80 / P95 on site | 2027-11-25 / **2027-12-13** / 2027-12-30 | 2027-10-18 / 2027-11-01 / 2027-11-14 | 2027-11-05 / 2027-11-12 / 2027-11-19 |
| P(on time by 2027-12-01) | **0.62** | 1.00 | 1.00 |
| Outcome | cheapest leveled, but **P80 misses the need date by 12 days** | **Recommended after Rev B** (+$13,650 vs V-A; 90.9% of cap) | provisional pick before Rev B |

### 2.3 Second job type (generality): "Chase every submittal more than a week late"

This runs on the same harness, ledger, HITL and connectors, with the `chase_late_submittals` template:

1. `erp.list_submittals(status∉{APPROVED,APPROVED_AS_NOTED}, due_date < today-7)`.
2. Group the results by ball-in-court.
3. Draft one follow-up per responsible party, citing the submittal log rows.
4. Get plan and envelope approval.
5. Send through the ledger.
6. Wait for replies or a 3-day timer.
7. Parse each reply and update the submittal log (DRAFT, then COMMIT after approval).
8. Write a status report.

Fixture: a 40-row submittal log with 9 overdue items across 5 parties. Ground truth: exactly 5 emails, 0 to parties with nothing overdue (T-15).

For an **unseen** job type (T-16, stretch), the planner composes a DAG from the tool catalog. Every side effect is then forced to DRAFT plus HITL, and the plan itself needs approval.

---

## 3. Edge-case and Failure-mode matrix (Phase 1C)

Each row lists a mechanism and the eval test that proves it ([§12](#12-automated-verification--chaos-eval-suite)).

### 3.1 Long-horizon and durable harness

| ID | Edge case | How naive agents fail | Mechanism | Test |
|---|---|---|---|---|
| E-01 | Process crash or restart mid-workflow | Lost in-memory state; restart from scratch | Every state change is an `event_log` append in the same SQLite transaction (WAL, `synchronous=FULL`). On boot: load the latest `checkpoints` row, replay events with `seq > upto_seq`, re-arm `waits`, expire stale `lease_expires_at`, re-queue READY nodes. | T-01, T-18 |
| E-02 | Duplicate side effect on a retry or restart | Vendor emailed twice; two POs | `idempotency_ledger`, key `sha256(job|node|action|canonical_args)`. PREPARED is written before acting and the key is passed to the connector. On restart, a PREPARED row triggers `reconcile()` (lookup by key) **before** any re-send; a COMMITTED row short-circuits. Connector-side `UNIQUE(idempotency_key)` gives a second wall. **Prototype passes with a real SIGKILL** (§16). | T-01, T-11 |
| E-03 | Multi-day wait for vendors or humans | `sleep()` loops, busy polling, timeouts | `waits` rows (EVENT, TIMER, HITL, QUORUM). One scheduler loop sleeps until the next `wake_at` or an `asyncio.Event` set by `append_event`. After a restart, open waits are re-armed from the DB. A sim clock compresses days for demo and evals. | T-01, T-07 |
| E-04 | Duplicate inbound webhook or email | Same quote ingested twice → duplicate bid lines | `UNIQUE(job_id, dedupe_key)` on `event_log`, where `dedupe_key='email:<Message-ID>'`. `submit_external_event` returns `duplicate=true`. | T-02 |
| E-05 | World changed mid-flight (Rev B, Addendum #2, need-date change) | Stale bid tab is approved, or the whole pipeline re-runs | `ARTIFACT_SUPERSEDED` / `CONSTRAINT_CHANGED` → `node_reads` lookup → mark exactly those nodes and their descendants STALE → re-run in topological order. **Early cutoff:** if a re-run node's output hash is unchanged, its children are not re-run. Open HITL tickets on stale nodes become SUPERSEDED (nonce rotated). | T-03, T-10 |
| E-06 | Stale human approval (PM approves the old ticket after Rev B) | Approves a superseded recommendation | `decision_nonce` per ticket; `resolve_hitl_approval` with an old nonce → `STALE_NONCE` error, with no state change. | T-03 |
| E-07 | Invalidating an already-committed side effect (an award notice already sent, then a revision arrives) | Silently re-sends, or ignores the change | Committed side-effecting nodes are **never** re-run automatically. The invalidator opens an `IRREVERSIBLE_ACTION` ticket with the compensation from the ledger's `compensation` column (void the PO draft, send a retraction). | T-03b |
| E-08 | Partial tool failure (503, timeout) | Crash, or blind retries forever | Per-call timeout, retry with exponential backoff and jitter up to `max_attempts`, the same idempotency key on every attempt, then FAILED → HITL `MISSING_DATA` ("specialist unavailable", Retry/Skip). | T-11, T-12 |
| E-09 | Rate limits (429 from LLM or connectors) | Thundering-herd retries | Respect `retry-after`; a per-provider token bucket in `llm.py`; fan-out concurrency capped (default 4). | T-12 |
| E-10 | Schema validation failure on LLM or specialist output | Raw text propagates | Claude structured outputs (`messages.parse(output_format=Model)`) plus Pydantic re-validation at every MCP boundary. One repair attempt with the validator error, then the node FAILS; nothing unvalidated is persisted as a NODE_OUTPUT. | T-14 |
| E-11 | Infinite loop or cost runaway | Unbounded replan or tool loops | Per-job `max_usd`, `max_llm_calls`, a per-node `max_attempts`, a replan cap of 5 per job, and a cycle check in the planner. At 80% of budget: `BUDGET_WARNING`; at 100%: pause plus a `COST_GUARD` ticket. | T-13 |
| E-12 | Context bloat over a multi-day run | 100-page PDFs and logs stuffed into the prompt | LLMs see only (a) the parsed blocks of the one document being processed, with IDs, and (b) a ≤4K-token **state capsule** (GoalSpec, node statuses, open tickets, artifact refs). Everything else is referenced by ID. No conversation history is carried across nodes. | T-17 (tokens/run) |
| E-13 | Human interrupts and steering ("Hold Vendor A, get 4% off freight, need date May 10") | Ignores it, or applies a half-parsed edit | `steer_job` → Sonnet parses it into typed actions (`HOLD_VENDOR`, `ADD_NEGOTIATION_REQUEST`, `PATCH_CONSTRAINT`) → shows the **blast radius** (invalidated nodes, new side effects needing approval) → applies only with `confirm=true`. Contradictions (hold A *and* negotiate with A) are surfaced as a question. | T-10 |
| E-14 | Clock or timezone mistakes on multi-day waits | Bid due date fires early or late | All times are UTC ISO-8601 in the DB; the project calendar (business days, holidays) lives in config; the clock is injectable. | T-07 |

### 3.2 Construction procurement and document intelligence

| ID | Edge case | How naive agents fail | Mechanism | Test |
|---|---|---|---|---|
| E-20 | `$0 (included)` vs `Excluded in a footnote` vs missing | Treats all as $0 | `scope_status` enum `INCLUDED_PRICED / INCLUDED_ZERO / EXCLUDED / MISSING / AMBIGUOUS`; each status needs a citation. A **deterministic exclusion sweep** (regex: `exclud`, `by others`, `not included`, `FOB factory`, `available at additional cost`, ...) over every block, footnotes included, is unioned with the LLM's extraction. Disagreement → AMBIGUOUS → resolver (Sonnet) → still ambiguous → clarification. | T-04 |
| E-21 | Adder value for an excluded scope | LLM guesses a price | Adders come **only** from the cited "Leveling Allowances" sheet; a missing allowance → `MISSING_DATA`. | T-04, T-05 |
| E-22 | Multi-page split tables | Lines 5-6 lost | Table stitching: a repeated header row, column x-alignment within 3 pt, and a table ending within 40 pt of the page bottom → merged table with `stitched=true`; each row keeps its own `(page, bbox)`. | T-04 |
| E-23 | Scanned PDFs | Empty text | `ocrmypdf` (MPL-2.0) → Docling; `mean_ocr_conf < 0.80` → render the page and use Claude vision extraction into the same block schema; confidence is lowered by OCR quality. | T-04 (V-C) |
| E-24 | Excel attachments | Only the email body is read | openpyxl → `sheets[].cells` with `Sheet!A1` anchors (`XLSX_CELL` citations). | T-04 (V-B) |
| E-25 | Lead-time phrasing ("28 to 32 wks after approved submittals", "Ship 10/15/2027 provided approvals by 03/05/2027; day-for-day thereafter") | Treated as a calendar date or ignored | `lead_time.basis` enum, normalized deterministically by a parser (regex grammar plus an LLM fallback, re-validated). The schedule model branches on the basis (ARO-after-submittals vs fixed-ship-conditional). | T-09 |
| E-26 | Arithmetic traps (vendor typo, LLM mis-sum) | Wrong total | **LLMs never output totals.** Totals, adders, deltas, % of cap and dates are computed in Python with integer dollars. Vendor printed total ≠ line-item sum → `VENDOR_ARITHMETIC_DISCREPANCY` → in-thread clarification. | T-05 |
| E-27 | Units, currency, tax | Mixed units summed | The extractor records currency and units per line; normalization is deterministic; any non-USD line → `MISSING_DATA` (FX rate required) unless the fixture provides a dated rate. | T-05 (variant) |
| E-28 | Spec compliance ambiguity (65 kAIC vs 100 kAIC required) | Auto-approves "per plans and specs" | Requirements are extracted once from the spec into a typed `spec_requirements` table with `critical` flags. Typed parameters are compared deterministically; the LLM only maps vendor text to parameters (cited). `CRITICAL_NON_COMPLIANCE` blocks award eligibility and opens a HITL ticket. | T-06 |
| E-29 | Conflicting evidence within one vendor (cover email vs data sheet) | Picks the convenient one | The compliance specialist collects **all** cited values per parameter. More than one distinct value → `conflict=true` → `EVIDENCE_CONFLICT`, attached to the same ticket; the stricter reading wins for eligibility. | T-06 |
| E-30 | Entity resolution ("MSG-2" = "Item #26-04" = "SWGR-2A" = "EQ-26-2300-002") with a distractor `SWGR-2B` | Merges the wrong lineup or misses one | A three-pass resolver: (1) exact or normalized alias table; (2) rules (package ID, spec section, amperage and voltage tokens from the same document); (3) Haiku on leftovers with candidate lists only. Every alias link stores its method and confidence; confidence < 0.85 → HITL. | T-04 (entity) |
| E-31 | Lead-time uncertainty | A single fake date | Monte Carlo (numpy, seeded): submittal prep + A/E review + resubmittal probability + manufacturing (triangular, with a tail widened by vendor slip history) + transit → P50/P80/P95, P(on time), float at P80, plus Spearman drivers. | T-09 |
| E-32 | Unsolicited or non-prequalified vendor | Awards the cheapest face value | Ingest, then flag `NOT_PREQUALIFIED` and exclude from leveling; no outbound mail to it; it is mentioned in the packet. | T-08 |
| E-33 | Invented vendors, products or model numbers | Hallucinated "Eaton Magnum DS" etc. | An output guard: every vendor, manufacturer or model token in a final report must appear in a source artifact or ERP row, else the report is not final. | T-08 |
| E-34 | Quote validity and escalation clauses (30 days, copper surcharge) | Ignored | Extracted as `commercial_terms` with citations; validity expiring before `order_by_date` → risk-register item plus a recommendation note. | T-04 (variant) |

### 3.3 MCP and multi-agent

| ID | Edge case | Mechanism | Test |
|---|---|---|---|
| E-40 | Dynamic discovery of specialists | `config/servers.yaml` lists the servers. At boot `amberd` calls `list_tools` on each and **pins contracts**: it hashes each tool's `inputSchema`/`outputSchema` against `schemas/tools.schema.json` and refuses a mismatched server (logged; nodes needing it go WAITING with a "specialist unavailable" ticket). | T-12 |
| E-41 | Strict schema enforcement | Specialists return `AmberEnvelope` (validated server-side by Pydantic and client-side by jsonschema). A tool error is `isError=true` with `error.code`, never free text. | T-14 |
| E-42 | Timeout or circuit breaker on a failing specialist | Per-server breaker: 3 consecutive failures → open for 60 s → half-open probe. Nodes retry with backoff, then park. Clients are created with an explicit `httpx` timeout (a hand-built client defaults to 5 s, the SDK to 300 s read; research/03 §8 item 5. `Client.call_tool(read_timeout_seconds=...)` exists in the installed `mcp 2.3.0`, checked). | T-12 |
| E-43 | Provenance across nested calls | Every envelope carries `provenance` (`server`, `tool`, `tool_version`, `input_fingerprint`, `parent_span_id`). Citation IDs are content hashes, so they pass through nested calls unchanged and resolve in the shared `citations` table. | T-14 |
| E-44 | Specialists disagree (Challenge 1.2) | A `reconcile_specialists` node compares overlapping typed fields across specialist outputs (for example `interrupting_rating_kA` from the bid-leveler extraction vs the compliance specialist). Disagreement → `EVIDENCE_CONFLICT` ticket listing both citations; **never averaged, never silently resolved.** | T-06 |
| E-45 | MCP protocol-era mismatch (2025-11-25 sessions vs 2026-07-28 stateless) | Long jobs are never held inside one request: every tool returns quickly with a job handle, so resumability lives in `job_id`, not `Last-Event-ID` (removed in 2026-07-28; research/03 §1.1, §1.5, §5.1). | T-05 (MCP smoke) |
| E-46 | Sync MCP tool plus SQLite thread affinity | **Found in our own smoke test:** `MCPServer` runs *sync* tools in a worker thread, and `sqlite3` refuses cross-thread use. Rule: all tools are `async`; the DB has a single writer (store actor). | §16 check 5 |
| E-47 | stdout logging corrupting a stdio server | All logging goes to stderr or file; HTTP transport is the default. | lint rule |
| E-48 | Null optionals in `structuredContent` | **Found in our own smoke test.** The SDK dumps tool results with no `exclude_none`, so unset optional fields arrive as `null` and fail schema validation. Generated models inherit `AmberBase`, which drops `None` keys; envelopes are also re-validated with jsonschema at every boundary. | §16 check 5 |

---

## 4. System architecture (Phase 2A)

```mermaid
flowchart LR
  subgraph Callers["Callers"]
    AMB["Kaya Amber"]
    CD["Claude Desktop / Code"]
    INS["MCP Inspector"]
  end
  subgraph AMBERD["amberd (one process)"]
    IN["Inbound MCP server: amber-computer"]
    API["REST + SSE for UI"]
    ENG["Scheduler / Engine: planner, invalidator, HITL router"]
    ST[("harness.db (SQLite WAL)")]
  end
  subgraph SP["Specialist MCP servers"]
    DP["mcp-doc-parser"]
    BL["mcp-bid-leveler"]
    SC["mcp-spec-compliance"]
    SR["mcp-schedule-risk"]
  end
  subgraph CN["Connector MCP servers"]
    EM["mcp-email (mail.db sim)"]
    ERP["mcp-erp (erp.db)"]
    VA["mcp-vault (CAS blobs)"]
    SCH["mcp-schedule (schedule.db)"]
    NT["mcp-notify (Slack/Teams)"]
    VI["mcp-vendor-intel"]
  end
  UI["Mission Control (React + React Flow)"]
  SIM["sim: vendor_bot + chaos"]
  LLM[("Claude Opus / Sonnet / Haiku 5.5")]

  AMB -->|"Streamable HTTP"| IN
  CD -->|"stdio or HTTP"| IN
  INS -->|"Streamable HTTP"| IN
  IN --> ST
  API --> ST
  ENG <--> ST
  UI --> API
  ENG -->|"MCP client pool: timeouts, breaker, contract pin"| SP
  ENG -->|"ledgered side effects"| CN
  ENG -->|"Anthropic API"| LLM
  SIM -->|"scripted replies, 503s, duplicate webhooks"| EM
  SIM -->|"kill -9"| ENG
```

*Diagram source has not been rendered yet. Run it through `npx @mermaid-js/mermaid-cli` or the GitHub preview on Day 0.*

**Process model.**
- `amberd` is the only writer to `harness.db`.
- Specialists and connectors are separate processes, each a real MCP server over Streamable HTTP. That gives true contract boundaries and fault isolation, and makes them swappable for resale.
- Specialists are **stateless**. Connectors own their own system-of-record DB file, so nothing can "cheat" by reading harness tables.

**Tech stack** (versions verified on PyPI 2026-11-24):

| Area | Packages |
|---|---|
| MCP | `mcp 2.3.0` (MIT) |
| LLM | `anthropic 2.13.0` |
| Core libraries | `pydantic 2`, `numpy 2.5.5`, `networkx 3.7` |
| Document parsing | `docling 2.152.0` (MIT), `pdfplumber 0.11.11`, `pypdfium2`, `ocrmypdf 17.14.2` (MPL-2.0), `openpyxl` |
| Fixture generation | `reportlab 5.1.0` |
| HTTP serving | `uvicorn` |
| Fallback runtime | `dbos 3.6.0` (MIT) |
| UI | Vite + React + React Flow + Recharts |
| Python | **3.12+** (networkx needs ≥3.12; the prototypes here were verified on 3.14.7) |

**Licence notes.** Avoid **PyMuPDF** (AGPL) and **xerparser** (GPL-3.0); use PyP6Xer (LGPL) behind an adapter.

### 4.1 Goal-to-DAG Planner & Dynamic Replanner

**Input:** `goal_text`, plus the connector and specialist **tool catalog** (names, descriptions, input/output schemas), plus `config/templates/*.yaml`.

**Output:** a `PlanSpec`, a list of typed nodes, compiled and validated deterministically:

```yaml
# config/templates/procure_package.yaml  (abridged)
job_type: procure_package
params: [package_id, spec_section, budget_cap_usd, order_by_date, required_on_site_date, vendor_pool]
nodes:
  - id: load_context        type: context.load            reads: [spec:{spec_section}, budget:{budget_code}, schedule:{package_id}, allowances]
  - id: hitl_plan           type: hitl.plan_approval      after: [load_context]   envelope: {rfq: vendor_pool, followups: in_thread}
  - id: rfq_build           type: rfq.build               after: [hitl_plan]
  - for_each: vendor in vendor_pool
    id: rfq_send:{vendor}   type: email.send_rfq          after: [rfq_build]  side_effect: true
  - id: await_bids          type: wait.quorum             after: [rfq_send:*]  quorum: {n: 3, of: vendor_pool}  timeout: bid_due_date
  - on_event: vendor_quote  # dynamic expansion as quotes arrive (N bids, not hard-coded 3)
    id: parse:{vendor}      type: bid_leveler.extract_quote reads: [quote:{vendor}]
  - id: entity_resolve      type: memory.entity_resolve   after: [parse:*]
  - for_each: vendor in quoted
    id: compliance:{vendor} type: spec_compliance.check   after: [parse:{vendor}]
  - id: reconcile_specialists type: verify.cross_check    after: [compliance:*, parse:*]
  - id: level_bids          type: bid_leveler.level       after: [entity_resolve, parse:*]
  - for_each: vendor in quoted
    id: schedule_risk:{vendor} type: schedule_risk.forecast after: [parse:{vendor}]  reads: [constraint:required_on_site_date]
  - id: recommend           type: decide.recommend        after: [level_bids, compliance:*, schedule_risk:*, reconcile_specialists]
  - id: hitl_award          type: hitl.award_approval     after: [recommend]
  - id: po_draft            type: erp.create_po_draft     after: [hitl_award]  side_effect: true  mode: DRAFT
  - id: award_packet        type: report.award_packet     after: [hitl_award]
  - id: notify              type: notify.summary          after: [award_packet]  side_effect: true
  - on_event: no_response_by(reminder_day)  id: reminder:{vendor}  type: email.reminder  side_effect: true
  - on_event: unsolicited_quote             id: triage:{vendor}    type: intake.triage  # NOT_PREQUALIFIED -> excluded
conditional:
  - when: "finding.severity == CRITICAL_NON_COMPLIANCE"   insert: hitl.compliance -> email.clarify -> wait.revision (in-reply-to)  before: recommend
  - when: "quote.arithmetic_ok == false"                  insert: email.clarify (in envelope)
  - when: "doc.missing_attachment"                        insert: email.clarify + wait.event
```

**Planner algorithm.**
1. **Goal parse** (Sonnet 5.5, structured output into `GoalSpec`). Unknown or ungrounded fields go into `unresolved_fields`, and each becomes a MISSING_DATA ticket *before* any side effect.
2. **Template match** (Opus 5.5, effort `medium`): choose a template and fill its parameters, *or* compose nodes from the catalog for an unseen job type (`generic`). The LLM's output is a `PlanSpec` JSON; it never runs anything.
3. **Deterministic compiler and validator:**
   - every `type` exists in the node registry;
   - parameters validate against the handler's schema;
   - the graph is acyclic (networkx);
   - every `side_effect` node is downstream of an approval gate, or inside the approved communication envelope;
   - `generic` plans get `mode: DRAFT` on all side effects.
4. Persist `PLAN_COMPILED` together with the `dag_nodes` and `dag_edges` rows in one transaction.

**Dynamic replanning** has three triggers: (a) `on_event` expansion (a new vendor quote adds `parse:`, `compliance:` and `schedule_risk:` nodes), (b) conditional inserts, and (c) structural replans, where Opus edits the PlanSpec diff (capped at 5 per job, and each must re-pass validation). `plan_version` increments on every structural change.

**Dirty-node invalidation** (the core differentiator; verified expectations live in `ground_truth.json → phase2_after_rev_b.invalidation`):

```python
def on_change(job, changed: set[tuple[str, str]]):   # {('ARTIFACT','quote:V-B'), ('CONSTRAINT','required_on_site_date')}
    seeds = {r.node_id for r in store.node_reads_matching(job, changed)}     # nodes that READ the changed thing
    seeds |= {n.id for n in store.not_yet_run(job) if n.declared_reads & changed}
    req = store.request_node_for(changed)         # node whose outbound message the new artifact replies to (In-Reply-To)
    causal = {req, *descendants(req), *hitl_parents(req)} if req else set()
    for n in causal: store.mark(n, "SATISFIED")   # history kept; never re-sent
    for n in topo_order((seeds | descendants(seeds)) - causal):
        if n.side_effecting and ledger.has_committed(job, n.id):
            hitl.open(IRREVERSIBLE_ACTION, n, compensation=ledger.compensation(job, n.id)); continue
        hitl.supersede_open_tickets(n)            # rotates decision_nonce
        store.mark(n, "STALE", cause=changed)     # event NODE_INVALIDATED
    # scheduler re-runs STALE nodes in topo order; after each:
    #   if new output_hash == old output_hash: children stale ONLY because of n revert to SUCCEEDED (early cutoff)
```

**Causal-chain rule.** A revision that *answers* our own request (Rev B has `In-Reply-To` = the `clarify:V-B` message) does not invalidate the request. The request node, its wait, and the HITL decision that authorised it become **SATISFIED** and are kept as history. Every analysis node still re-runs on the new revision, `compliance:V-B` included: the 100 kA claim must be re-checked, not trusted.

For Rev B, the derived result (`ground_truth.json → phase2_after_rev_b.invalidation`, computed by `invalidation()` in `tools/compute_ground_truth.py` from `scenario_alpha.json → plan_graph`) is:

| Set | Nodes |
|---|---|
| Re-run, 8 nodes | `parse:V-B`, `entity_resolve`, `compliance:V-B`, `reconcile_specialists`, `level_bids`, `schedule_risk:V-B`, `recommend`, `hitl_award` (the open ticket becomes SUPERSEDED) |
| Satisfied, 3 nodes | `clarify:V-B`, `await_revision:V-B`, `hitl_compliance:V-B` |
| Still pending, 3 nodes | `po_draft`, `award_packet`, `notify` (they will now run on the new inputs) |
| Untouched, 20 nodes | every RFQ, reminder and other-vendor node, e.g. `parse:V-A`, `parse:V-C`, `compliance:V-A`, `schedule_risk:V-C`, `rfq_send:*` |
| Committed side effects invalidated | none (asserted) |

The first version of this set was typed by hand and missed `reconcile_specialists` and `notify`. Deriving it from the graph caught that, and a second bug: an over-broad causal rule that would have skipped re-checking compliance.

### 4.2 Durable Event-Sourced Execution Engine & Checkpointer

- **The event log is the source of truth.** `jobs`, `dag_nodes` and the waits/HITL tables are *projections* updated in the same transaction as the event append (outbox-free, because SQLite is local). `fold(events)` must reproduce the projections exactly; T-18 checks this with `state_hash`.
- **The scheduler** is one asyncio loop with this cycle:
  1. Claim READY nodes whose `next_attempt_at ≤ now`, setting `lease_owner` and `lease_expires_at = now + 5 min`.
  2. Run them as tasks, with fan-out capped at 4.
  3. On completion, write the output envelope as an artifact (`NODE_OUTPUT`), write `node_reads`, append `NODE_SUCCEEDED`, and mark children READY when all their parents have SUCCEEDED and their conditions hold.
  4. Sleep until the earliest of the next `wait.wake_at` and the next `next_attempt_at`, or until `append_event` sets the wake-up event. There is no polling.
- **Node handler contract:**

```python
class NodeHandler(Protocol):
    node_type: str; version: str; side_effecting: bool
    input_schema: type[BaseModel]; output_schema: type[BaseModel]
    async def run(self, ctx: NodeContext, params: BaseModel) -> Envelope: ...

class NodeContext:
    async def read(self, logical_name) -> Artifact      # records node_reads (artifact_id@version)
    async def constraint(self, key) -> Any              # records node_reads (CONSTRAINT)
    async def llm(self, route: str, **req) -> Parsed    # routing, telemetry span, response cached as artifact by request hash
    async def call(self, server, tool, args) -> Envelope  # MCP pool: timeout, breaker, contract pin, provenance
    async def side_effect(self, connector, action, args, mode="COMMIT") -> dict  # ledger protocol (§4.3)
    def wait_for(self, match: dict, timeout=None, quorum=None) -> NoReturn  # raises Suspend → WAITING
    def ask_human(self, ticket: HitlTicket) -> NoReturn                     # raises Suspend → WAITING (HITL)
```

- **Replay determinism.** LLM responses are stored as artifacts keyed by `sha256(model, effort, system, messages, schema)`. A re-run of a node with identical inputs hits that cache, so a crash mid-node never pays twice and never gets a different answer. `AMBER_LLM_REPLAY=only` makes the demo independent of API availability; this is disclosed, and live mode is the default.
- **Checkpointing.** A `checkpoints` row is written every 50 events and on every WAITING transition. Resume is the latest checkpoint plus replay of the tail. Time travel (`replay_audit_trace(as_of_seq)`) folds events up to that sequence number.
- **Crash semantics.** A node killed mid-run has an expiring lease, and is re-run from the start. That is safe because the node's reads are pure, its LLM calls are cached, and its side effects go through the ledger.
- **Fallback: DBOS Transact 3.6.0.** Wrap each node run as a DBOS workflow with ID `f"{job_id}:{node_id}:{input_fingerprint}"`, and use `DBOS.recv` and `DBOS.sleep` for waits. Our DAG, invalidation and ledger layers stay as they are. Switch only if T-01 is not green by end of Day 2.

### 4.3 Idempotent Side-Effect Ledger & Saga/Compensation Layer

The protocol is prototyped in `tools/proto_idempotent_send.py` and **passes** with a real `kill -9` in both crash windows:

```
key = sha256(job_id | node_id | action | canonical_json(args))       # args exclude timestamps/nonces
BEGIN; INSERT ledger(key, PREPARED, request_hash); INSERT event SIDE_EFFECT_PREPARED; COMMIT
ref = connector.act(args, idempotency_key=key, mode)                  # provider dedupes on key
BEGIN; UPDATE ledger SET COMMITTED, external_ref=ref; INSERT event SIDE_EFFECT_COMMITTED; COMMIT

on (re)run:  COMMITTED → return stored response (no call)
             PREPARED  → ref = connector.lookup(key); found → mark COMMITTED; not found → act()
             same key but different request_hash → raise (programming error; never re-send)
```

| Action | Default mode | Compensation (stored at PREPARE) | Approval |
|---|---|---|---|
| `email.send_rfq`, `email.reminder`, `email.clarify` (in-thread) | COMMIT | send a retraction or correction in the same thread | the plan's communication envelope |
| `email.send_*` outside the envelope (new recipient, negotiation, award notice) | COMMIT | retraction | per-action HITL |
| `erp.create_po_draft` | **DRAFT** | `erp.void_po(create_idempotency_key)` | award HITL |
| `erp.issue_po` | not available to the agent in the MVP | n/a | human, in the ERP |
| `schedule.apply_forecast` | DRAFT (proposed update) | discard the proposal | PM |
| `notify.post` | COMMIT | edit the message to "superseded" | none (informational) |

**Dry-run.** `create_procurement_job(dry_run=true)` forces every connector into DRAFT mode, which is used for plan previews and for the `generic` job type.

### 4.4 Structured Memory & Artifact Graph

| Layer | Store | Content | Mutability |
|---|---|---|---|
| L0 Source artifacts | `artifacts` + `store/blobs/<sha256>` | PDFs, XLSX, EML, spec, schedule exports | immutable; revisions use `supersedes` |
| L1 Parsed documents | `PARSED_DOC` artifacts (`ParsedDocument` schema) | blocks and tables with page/bbox/cell anchors | immutable; keyed by `(source sha, parser version)` |
| L2 Entities and links | `entities`, `entity_aliases`, `citations` | canonical equipment, vendors, spec sections; alias → entity with method and confidence | append and supersede |
| L3 Node outputs | `NODE_OUTPUT` artifacts + `node_reads` | validated envelopes (quote extractions, bid tab, findings, forecasts) | immutable per run |
| L4 Working state capsule | computed, never stored as prose | GoalSpec, node statuses, open tickets, top-k facts by ID; **≤ 4K tokens** | rebuilt per LLM call |

LLM prompts get L4 plus the specific L1 blocks the task needs. Stable prefixes (system prompt and tool catalog) are prompt-cached; the cache-read prices are in §10.

### 4.5 Citation, Deterministic Verification & Calibrated Confidence Engine

**Citation pipeline.**
1. The parser emits blocks and table rows with IDs (`b17`, `t2.r5`) and `(page, bbox)`.
2. Extraction prompts present `[b17 p14] Prices FOB factory; freight, offloading and rigging by others`, and the structured output must cite block IDs.
3. The verifier maps IDs to anchors and checks `quoted_text` against the block text: `exact`, then `normalized_ws`, then `ocr_fuzzy ≥ 0.92` for OCR'd blocks. Only then is `verified=1` set.
4. Reports with any unverified factual claim get `is_final=false` and `unverified_claims > 0`.

This avoids the Claude Citations API because it cannot be combined with `output_config.format` (HTTP 400) and gives only page-level PDF locations (research/04 §B.3).

**Deterministic validators** live in `amber_harness/verify/`:
- **money:** integer USD; sums and adders; printed-total reconciliation.
- **dates:** ISO dates, business-day calendar, week arithmetic.
- **schedule:** CPM float in networkx; Monte Carlo with a fixed seed.
- **ranking:** the recommendation rule (cheapest leveled bid that is prequalified, has no CRITICAL finding, has P80 ≤ need date, and is ≤ cap).
- **guard:** the no-invented-entities check.

The LLM writes **narrative only** around these values; the narrative is checked to contain no number that is absent from the structured result.

**Confidence (calibrated, not vibes):**

```
deterministic nodes:  score = min(extraction, citation_coverage, arithmetic) × (0.5 + 0.5 × cross_source_agreement)
LLM-judgement nodes:  score = min(isotonic(model_judgement), citation_coverage)        # isotonic fitted on eval variants
band: HIGH ≥ 0.85 (auto-proceed) · MEDIUM 0.60–0.85 (proceed, flagged in report) · LOW < 0.60 (HITL LOW_CONFIDENCE)
```

Calibration is fitted on the variant eval set (§11.3). We report expected calibration error (ECE) and a reliability plot on slide 8. The MVP ships the rule-based thresholds; the isotonic fit is a stretch goal.

**HITL router** (`config/policy.yaml`):

| Trigger | Condition | Blocking? |
|---|---|---|
| CRITICAL_NON_COMPLIANCE | a critical requirement is failed by a vendor still in contention | yes |
| EVIDENCE_CONFLICT | ≥2 distinct cited values for one parameter, or specialists disagree | yes, if it changes eligibility or ranking |
| VENDOR_ARITHMETIC_DISCREPANCY | printed total ≠ line-item sum | no; auto in-thread clarification. Yes if unresolved at `recommend` |
| MISSING_DATA | a required document or field is absent after its wait deadline | yes |
| BUDGET_THRESHOLD | recommended ≥ 90% of cap (flag), or > cap (block) | flag or block |
| SCHEDULE_RISK | recommended vendor's P80 > need date, or no vendor feasible | yes |
| IRREVERSIBLE_ACTION | award, PO, anything outside the envelope, contacting a new vendor | yes |
| LOW_CONFIDENCE | band LOW on any node feeding `recommend` | yes |
| COST_GUARD | `spent_usd ≥ max_usd` | yes (pauses the job) |

### 4.6 HITL Approval & Steering Gateway

**Ticket.** A `hitl_requests` row holds:
- a title, a question and typed options (each with its `effect`);
- a `proposed_diff` (for example, the bid tab before and after);
- `citation_ids` and a `context_ref` evidence pack;
- `severity`, `expires_at` and a `decision_nonce`.

**Lifecycle.** `OPEN → APPROVED | REJECTED | EDITED | EXPIRED | SUPERSEDED`.

**Channels.** All three call the same `resolve_hitl_approval`:
1. The MCP tool, which Amber or Claude can call.
2. The Mission Control UI (the primary demo surface).
3. Slack or Teams interactive buttons, via `mcp-notify` and an interaction webhook.

**Edits** are RFC 7396 merge patches on the GoalSpec. They enter as `CONSTRAINT_CHANGED` and therefore flow through invalidation.

**Expiry.** At `expires_at` a reminder goes out; at twice that, the ticket escalates to a secondary approver (config).

**Steering.** `steer_job(instruction, confirm=false)` returns the parsed actions, the blast radius and any new approvals required. `confirm=true` applies them. Steering is available while the job is running or paused; a running node finishes, and its output is then invalidated if affected.

### 4.7 Observability, Audit Trace & Economics Telemetry

**Spans.** Every node, LLM call, MCP call and connector call writes a `telemetry_spans` row (OTel-shaped: trace = job). `cost_usd` is computed from `config/pricing.yaml` (versioned) using `usage.input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens` and `output_tokens`. Thinking tokens are billed as output. The `v_job_economics` view is verified (§16).

**Mission Control panels:**
1. **Live DAG** (React Flow). Nodes are coloured by status; STALE nodes pulse amber; clicking a node shows its envelope and spans.
2. **Bid tab** with face value vs leveled. Every cell is clickable through to the PDF page with the bbox highlighted (pdf.js) or the XLSX cell.
3. **HITL inbox.**
4. **Timeline**: the event log with a time-travel slider.
5. **Schedule fan chart**: P50/P80/P95 against the need date.
6. **Economics**: $/run by model, tokens, p50/p95 latency per node type, cache hit rate.
7. **Ledger**: every side effect with its key, status and external reference, the "zero duplicates" proof.

**Audit export.** `replay_audit_trace` and `get_verified_report(format=markdown|pdf)`.

---

## 5. Connectors and MCP ecosystem (Phase 2B)

### 5.1 Inbound MCP Server (`amber-computer`): what Amber calls

The transport is Streamable HTTP at `http://localhost:8700/mcp`, plus stdio for Claude Desktop. Auth is a static bearer token in the MVP; production makes it an OAuth 2.1 resource server with Protected Resource Metadata and audience validation (research/03 §5.2). Every tool returns an `AmberEnvelope` (`schemas/envelope.schema.json`) whose `.result` matches the `*_out` def in `schemas/tools.schema.json`.

| Tool | Annotations | Purpose | Schemas |
|---|---|---|---|
| `create_procurement_job` | idempotent | NL goal → job (idempotent on `client_request_id`); returns `job_id` and the plan ticket | `create_procurement_job_in/out` |
| `get_job_state` | readOnly | status, node counts, what it's waiting on, open HITL, economics | `get_job_state_in/out` |
| `submit_external_event` | idempotent | vendor email, upload, schedule update, spec addendum (deduped by `dedupe_key`) | `submit_external_event_in/out` |
| `resolve_hitl_approval` | destructive | approve, reject or edit with a nonce | `resolve_hitl_approval_in/out` |
| `steer_job` | destructive when `confirm=true` | NL mid-flight steering with blast radius | `steer_job_in/out` |
| `get_verified_report` | readOnly | bid tab, compliance matrix, risk register, award packet, status report; `is_final` only if 0 unverified claims | `get_verified_report_in/out` |
| `replay_audit_trace` | readOnly | event pages and time-travel state | `replay_audit_trace_in/out` |
| `cancel_job` | destructive | cancel, and compensate DRAFT effects | `cancel_job_in/out` |
| `list_capabilities` | readOnly | job templates, specialists and connectors available (makes generality discoverable) | `list_capabilities_in/out` |

**Resources:** `amber://jobs/{job_id}` (state), `amber://jobs/{job_id}/reports/{kind}`, `amber://artifacts/{sha}` and `amber://citations/{id}`. Tool results include `resource_link`s.

**Tasks.** The MCP Tasks extension (`io.modelcontextprotocol/tasks`) is a **stretch** goal. `mcp 2.3.0` does not implement it; FastMCP 4.2.5 does, with an in-memory default backend, with Redis or Valkey needed to survive restarts (research/03 §3.5, §6.4; not run by us). Jobs are already handles, so Tasks would be a thin adapter that maps `get_job_state` to `tasks/get`, and an open HITL ticket to `input_required`.

The verified seed is `tools/smoke_inbound_mcp.py`. It runs the full contract chain on the real SDK:

1. Generate Pydantic from both schema files.
2. Tools return a generated `AmberEnvelope`, and the SDK advertises it as `outputSchema`.
3. The client receives it as `structuredContent`.
4. That content validates against `envelope.schema.json` **and** the tool's `*_out` def.
5. A duplicate create returns `created=false` with the same `job_id`.

### 5.2 Specialist MCP sub-agents

All four are real, stateless MCP servers built on shared envelope helpers. Each runs standalone, so it also qualifies as Track 03 style.

#### `mcp-doc-parser`

| Tool | In | Out | Engine |
|---|---|---|---|
| `parse_document` | `artifact_id`, `hints{expect_tables, ocr}` | `ParsedDocument` | Docling layout and tables; pdfplumber cell geometry; table stitching; ocrmypdf for scans; Claude vision fallback below OCR confidence 0.80 |
| `parse_email` | `artifact_id` (EML) | headers (Message-ID, In-Reply-To), body blocks, attachments → vault | Python `email` stdlib |
| `parse_xlsx` | `artifact_id` | `sheets[].cells` with A1 refs | openpyxl |
| `get_block` | `artifact_id`, `block_id` | text and anchor (used by the citation verifier) | from cached L1 |

It uses **no LLM** except the vision fallback. Parsed output is cached by `(sha256, parser_version)`.

#### `mcp-bid-leveler`

| Tool | In | Out | Engine |
|---|---|---|---|
| `extract_quote` | `parsed_doc_ref`, `vendor_id`, `package_id`, `scope_items` | `QuoteExtraction` (every field cited) | Sonnet 5.5 structured output over IDed blocks, unioned with the deterministic exclusion sweep, then the AMBIGUOUS resolver |
| `level_bids` | `quote_refs[]`, `allowances_ref`, `scope_items`, `budget_cap_usd` | `level_bids_out` | **pure Python**: sums, adders from cited allowances, reconciliation, ranking |
| `diff_revisions` | `old_quote_ref`, `new_quote_ref` | changed fields with citations | deterministic |

#### `mcp-spec-compliance`

| Tool | In | Out | Engine |
|---|---|---|---|
| `extract_requirements` | `spec_ref` | typed `spec_requirements` (param, op, value, `critical`, clause citation) | Sonnet 5.5, once per spec revision; cached; diffed when an addendum arrives |
| `check_compliance` | `spec_ref`, `quote_ref`, `submittal_refs[]` | `check_compliance_out` (dual citation per finding) | typed comparison in Python; Sonnet only maps free-text vendor statements to params; conflicts collected, never resolved |

**Severity rules** (research/02 §3.4, marked [Inferred, engineering judgment] there):
- **CRITICAL:** standard (UL 1558 vs 891), interrupting or short-time rating, bus ampacity or material, breaker type/drawout/LSIG, arc-flash mitigation, seismic certification, enclosure type, approved manufacturer, a lead time that misses the required-on-site date.
- **MINOR:** paint, nameplate wording, metering brand (if equal), document format.
- **Judgement** (shown as MINOR plus a note, routed to the EOR): silver vs tin plating, warranty length.

#### `mcp-schedule-risk`

| Tool | In | Out | Engine |
|---|---|---|---|
| `forecast_delivery` | vendor lead time, award date, need date, model params, seed | `forecast_delivery_out` | numpy Monte Carlo (20k samples, seeded); Spearman drivers; mitigations from a rules table (early submittal release, production-slot reservation, expedite quote, split shipment) |
| `critical_path` | `schedule_ref` | CPM early/late dates and total float per task | networkx longest path plus our own float pass |
| `impact_on_successors` | `task_code`, P80 date | successor tasks pushed, float consumed | CPM recompute |

**Shared MCP-client behaviour** in `amber_harness/mcp_pool.py`:
- one `Client` per server, reused;
- `call_tool(..., read_timeout_seconds=per-tool)`;
- envelope validation on every response;
- the circuit breaker;
- contract pinning, by schema hash checked at boot;
- `parent_span_id` propagated in `meta`.

### 5.3 Operational & enterprise connectors: Email, ERP, Document Vault, Schedule, Team Comms, Vendor Intelligence

Each connector is a Python `Protocol` in `amber_connectors_sdk`, plus one **working sandbox implementation** for the demo and evals, exposed as an MCP server, plus **production adapter stubs** behind the same Protocol (interfaces and auth config only, clearly labelled, and never used in the demo).

| Connector | MCP tools (= Protocol methods; schemas in `tools.schema.json` `x-tool-registry`) | (a) Must-build working sandbox | (b) Production adapters (interface) | Idempotency |
|---|---|---|---|---|
| **Email / vendor comms** (`mcp-email`) | `send_email`, `lookup_send`, `list_inbound` | `mail.db` inbox simulator (`connectors.sql`) plus `sim/vendor_bot.py`, which plays fixture replies on the sim clock, re-delivers webhooks (dup test) and injects 503s; inbound pushed via `submit_external_event`; optional local SMTP via aiosmtpd | Gmail API, Microsoft Graph `sendMail`; providers with an Idempotency-Key header (Resend/Postmark: **verify per provider**) | Outbound `UNIQUE(idempotency_key)`; for Gmail and Graph, reconcile by searching Sent for the `X-Amber-Idempotency-Key` header |
| **ERP / procurement and PO ledger** (`mcp-erp`) | `list_vendors`, `get_budget`, `create_rfq`, `record_quote`, `create_po_draft`, `void_po`, `lookup_effect`, `list_submittals`, `update_submittal`, `list_project_parties` | `erp.db` (vendors, budget, items, RFQs, quotes, POs, submittals, project directory) seeded from the fixture | Procore (commitments, submittals REST), Autodesk ACC (Cost, Submittals), SAP S/4HANA `API_PURCHASEORDER` (OData V4), NetSuite REST `purchaseOrder` (research/02 §7) | `purchase_orders.idempotency_key UNIQUE`; ERP assigns `po_number` |
| **Document vault / storage** (`mcp-vault`) | `vault_put`, `vault_get`, `vault_versions`, `vault_supersede` | content-addressed `store/blobs/` plus the `artifacts` table | S3 (object versioning), SharePoint / OneDrive (Graph `driveItem`), Google Drive | content hash is the key |
| **Schedule / critical path** (`mcp-schedule`) | `get_task`, `need_date`, `get_schedule`, `propose_update`, `lookup_proposal` (CPM is computed by `mcp-schedule-risk.critical_path`) | `schedule.db` (P6-shaped tasks and relationships, 60 tasks) | Primavera P6 EPPM REST, XER via PyP6Xer (LGPL), MS Project XML | proposals keyed by `(task, forecast hash)` |
| **Team comms and HITL notification** (`mcp-notify`) | `post_ticket`, `update_ticket`, `post_summary` | Mission Control UI (primary), plus a Slack incoming webhook with Block Kit buttons, which hit `/hitl/{id}/resolve` with the nonce | Slack app (interactivity), Microsoft Teams Adaptive Cards | message keyed by `hitl_id` (edit, not repost) |
| **Vendor intelligence** (`mcp-vendor-intel`) | `vendor_history`, `registry_check`, `financial_flags` | derived from `erp.db` past jobs (`on_time_ratio`, `mean_slip_weeks`) plus a local registry fixture (SAM-like JSON) | SAM.gov Entity API, D&B, OSHA establishment search | read-only; **returns only sourced records; no LLM generation of vendors** |

### 5.4 Horizontal B2B Portability map

The harness is unchanged in every row: engine, ledger, invalidation, HITL, citations, confidence, telemetry, inbound MCP and Mission Control. Only the templates and outbound servers change.

| Product | Templates | Specialists swapped in | Connectors swapped in | Same edge cases reused |
|---|---|---|---|---|
| **Construction procurement (this)** | `procure_package`, `chase_late_submittals` | doc-parser, bid-leveler, spec-compliance, schedule-risk | email, ERP (Procore/SAP), vault, P6, Slack | revisions, exclusions, irreversible POs |
| **FinOps AP / 3-way match** | `match_invoice`, `chase_missing_receipts` | doc-parser (invoices), matcher (PO ↔ GRN ↔ invoice), anomaly scorer | NetSuite/SAP AP, bank feed, email | duplicate payment = duplicate PO; credit memo = Rev B |
| **Legal contract ops** | `review_redline`, `renewal_watch` | doc-parser, clause-compliance (spec-compliance with a playbook in place of a spec), risk scorer | CLM (Ironclad), DocuSign, email | playbook deviation = CRITICAL_NON_COMPLIANCE; signature = irreversible |
| **SaaS RevOps / renewals** | `renewal_desk`, `quote_to_close` | usage analyst, discount-policy checker, quote builder | Salesforce, billing (Stripe), Slack | approval matrix = HITL router; quote revision = supersede |
| **Industrial supply chain expediting** | `expedite_shipment` | lead-time forecaster (schedule-risk), carrier ETA reconciler | carrier/3PL APIs, ERP, email | ETA slip = CONSTRAINT_CHANGED |

---

## 6. Judge Stress Test (Phase 3)

### 6.1 Judge 1: Distributed systems / agent infrastructure lead

| Attack | Answer / change made |
|---|---|
| "A hand-rolled engine in 7 days? You'll ship bugs in the core." | The core is small (we estimate about 900 lines) across `store`, `scheduler`, `ledger`, `waits` and `invalidation`. It is tested by real-SIGKILL chaos tests from Day 2 (the ledger prototype already passes). The fallback is DBOS, decided at the end of Day 2 against a hard predicate (T-01 green). |
| "SQLite won't scale." | Correct, and irrelevant to judging. A flagship job appends on the order of a thousand events *in total* over its life (our estimate), and one single-writer WAL file is enough for that. Throughput is not benchmarked, and we won't quote a number until it is. The Postgres port is documented (types, `SKIP LOCKED`, `LISTEN/NOTIFY`) and marked untested. We say so on the slide rather than claim it. |
| "Exactly-once is impossible." | Agreed. We claim *effectively-once*: at-least-once execution, plus an idempotency key, plus reconcile before re-send, plus provider-side dedupe. The demo proves zero duplicates; it does not claim exactly-once. |
| "Your LLM cache makes replay fake." | It caches by full request hash, so it's deterministic replay, the same idea as Temporal's recorded activity results. Live mode is the default; replay-only mode exists for demo resilience and is disclosed. |
| "MCP 2026-07-28 removed sessions and resumability." | That's why no long work is held inside a request; job handles are the resumability (E-45). |

### 6.2 Judge 2: Construction procurement domain expert

| Attack | Answer / change made |
|---|---|
| "26 24 13 is switchboards." | Fixed: the flagship uses 26 23 00 / UL 1558 (premise correction 2). |
| "Delivery by May 15 from a December RFQ is fantasy." | Fixed: ordered by 2027-03-15, on site by 2027-12-01; lead times are inside the researched band. |
| "Your adders are made up." | Adders come only from the GC's cited Leveling Allowances sheet; the agent never prices scope it cannot cite. |
| "Real bids have 8 vendors and alternates." | The variant generator produces 3-8 bidders with alternates, split tables and unit and currency noise (§11.3). The leveler is N-ary. |
| "Who approves the award? The agent can't issue POs." | Correct: the agent only creates a **DRAFT** PO after HITL approval; issuing it is a human action in the ERP (`po_commits = 0` invariant). |
| "Lead time 'after approved submittals' needs the submittal cycle." | It is modelled explicitly: prep + A/E review (2 weeks) + 35% resubmittal probability. |

### 6.3 Judge 3: Enterprise buyer / VC

| Attack | Answer / change made |
|---|---|
| "Would a PM use it tomorrow?" | Mission Control shows the bid tab with click-through citations, and one inbox of decisions with diffs: the PM's actual workflow. The second template (chasing late submittals) is a daily chore. |
| "Cost per run?" | About $1.09 **estimated** per flagship run (§10); the measured number is shown from telemetry. That's negligible against a $1.3M award. |
| "Moat?" | The durable harness with selective invalidation and an effectively-once ledger is horizontal (§5.4). The domain packs (templates and specialists) are the vertical wedge into Kaya's customers. |

### 6.4 MVP / Stretch / Cut (explicitly out) boundary

**MVP (must be green by the Day 5 feature freeze):**
- Engine, ledger, waits, invalidation and checkpoints.
- The 9 inbound tools.
- The 4 specialists.
- Email simulator, ERP DB, vault, schedule DB and vendor-intel (local).
- Mission Control panels 1-4, 6 and 7.
- Fixture pack plus the variant generator (≥30 variants).
- Evals T-01 to T-15, T-17 and T-18.
- README with one-command `make demo`.

**Stretch** (only after MVP gates pass, in this order):
1. Schedule fan chart polish.
2. Slack interactive buttons.
3. Isotonic calibration plus ECE plot.
4. T-16 unseen-job generic planner.
5. MCP Tasks adapter (FastMCP).
6. P6 XER import.
7. Gmail adapter.
8. Postgres store.

**Cut (explicitly out):**

| Cut | Reason |
|---|---|
| Temporal or K8s | Infrastructure judges can't run, and it costs a day. |
| LangGraph | Its durability defaults to async, nothing wakes a paused `interrupt()`, and it has no timers (research/04 §A.1). |
| Vector DB / RAG | The documents are small and structured; block IDs beat embeddings for citation. |
| Fine-tuning | Not needed. |
| Voice or phone agents | Out of scope. |
| Web-scraped vendor discovery | High risk of invented vendors, which is "heavily penalized". |
| Multi-tenant auth and RBAC | Out of scope; a static bearer token suffices. |

### 6.5 Fallbacks and hardening

| Risk | Fallback |
|---|---|
| Docling table extraction misses the V-A split table | pdfplumber `extract_tables` with explicit column x-positions from the header row; the stitcher is shared |
| OCR poor on the V-C scan | Claude vision on the rendered page into the same block schema; confidence lowered |
| Anthropic API outage during recording | `AMBER_LLM_REPLAY=only` from a cached real run (disclosed) |
| Opus planner slow | Template path first (Sonnet fills the parameters); Opus only for `generic` and structural replans |
| React UI late | Server-rendered status page (Jinja + HTMX) from the same REST endpoints |
| Engine unstable on Day 2 | DBOS fallback (§4.2) |
| Refusals on Opus/Sonnet 5.5 | `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`); always check `stop_reason` |

---

## 7. Monorepo Directory Structure

```
amber-computer/
├── README.md                    # 1-command setup: `make demo` (uv sync → seed → amberd + servers + UI → scripted run)
├── Makefile  pyproject.toml     # uv workspace; python 3.12-3.13 pinned
├── .env.example                 # ANTHROPIC_API_KEY, AMBER_TOKEN, SLACK_WEBHOOK_URL (optional)
├── config/
│   ├── policy.yaml              # HITL thresholds, envelope rules, budget/cost guards
│   ├── pricing.yaml             # $/MTok per model, versioned (pricing_version in telemetry)
│   ├── routing.yaml             # task → model/effort (§10)
│   ├── servers.yaml             # specialist + connector MCP endpoints, timeouts, breaker settings
│   └── templates/               # procure_package.yaml, chase_late_submittals.yaml, generic.yaml
├── packages/
│   ├── amber_schemas/           # JSON Schemas (source of truth) + generated Pydantic (datamodel-codegen) + envelope helpers
│   ├── amber_harness/
│   │   ├── store.py             # single-writer SQLite actor, pragmas, migrations (harness.sql)
│   │   ├── events.py  fold.py  checkpoints.py
│   │   ├── scheduler.py  leases.py  waits.py  clock.py
│   │   ├── planner/ (goal_parse.py, compile.py, templates.py, replan.py)
│   │   ├── invalidation.py      # node_reads → STALE set → early cutoff
│   │   ├── ledger.py            # idempotency protocol + compensation
│   │   ├── hitl.py  steering.py  policy.py
│   │   ├── llm.py               # Anthropic client, routing, structured outputs, cache-by-hash, fallbacks, spans
│   │   ├── mcp_pool.py          # Client pool, timeouts, breaker, contract pinning
│   │   ├── verify/ (money.py, dates.py, citations.py, guard_entities.py, narrative_numbers.py)
│   │   ├── confidence.py  telemetry.py
│   │   └── nodes/               # registry: context, rfq, email, wait, extract, level, compliance, schedule, decide, report, erp, notify
│   └── amber_connectors_sdk/    # Protocols + MCP server scaffolding shared by servers/*
├── apps/
│   ├── amberd/                  # main: inbound MCP (Streamable HTTP + stdio), REST/SSE, scheduler; `amberd run|resume|replay`
│   └── mission_control/         # Vite + React + React Flow + pdf.js + Recharts
├── servers/
│   ├── mcp_doc_parser/  mcp_bid_leveler/  mcp_spec_compliance/  mcp_schedule_risk/
│   └── mcp_email/  mcp_erp/  mcp_vault/  mcp_schedule/  mcp_notify/  mcp_vendor_intel/
├── fixtures/
│   ├── scenario_alpha.json  ground_truth.json      # ← present in this blueprint
│   ├── scenario_submittals.json  ground_truth_submittals.json
│   ├── generate_docs.py         # reportlab/openpyxl/email → rendered/ (+ ground-truth bboxes)
│   ├── variants.py              # seeded variant generator (3–8 bidders, noise) + oracle
│   └── rendered/                # committed outputs so judges need no generator deps
├── sim/  vendor_bot.py  chaos.py  clock_ctl.py
├── evals/  test_*.py  accuracy_report.py  report_economics.py  conftest.py
├── docs/  demo_script.md  deck/  architecture.md
└── tools/  verify_blueprint.py  (+ the prototypes in this folder)
```

---

## 8. Core Data Models & Database Schema

The DDL is executable and verified. Do not retype it; copy it.

- **`schemas/harness.sql`:**
  - `jobs`, `event_log` (append-only; `UNIQUE(job_id, dedupe_key)`)
  - `dag_nodes`, `dag_edges`, `node_reads`, `waits`, `checkpoints`
  - `idempotency_ledger`, `artifacts`, `citations`
  - `entities`, `entity_aliases`
  - `hitl_requests` (with `decision_nonce`)
  - `telemetry_spans` and the `v_job_economics` view
- **`schemas/connectors.sql`:**
  - `erp.db`: vendors, budget_lines, equipment_items, rfq_packages, rfq_invitations, quotes, purchase_orders (`UNIQUE idempotency_key`), submittals
  - `mail.db`: mail_messages (`UNIQUE idempotency_key`)
  - `schedule.db`: sched_tasks, sched_relationships

Verified invariants (§16 check 1) are all rejected by the DB itself:
- duplicate `client_request_id`
- invalid status
- non-JSON payload
- duplicate webhook `dedupe_key`
- orphan event FK
- duplicate idempotency key
- dangling DAG edge
- duplicate PO
- duplicate outbound email

**Postgres port (untested):**
- `TEXT` JSON becomes `JSONB`;
- `INTEGER PRIMARY KEY AUTOINCREMENT` becomes `BIGSERIAL`;
- timestamps become `TIMESTAMPTZ`;
- drop the `json_valid` CHECKs;
- leases use `SELECT … FOR UPDATE SKIP LOCKED`;
- wake-ups use `LISTEN/NOTIFY` on `event_log` insert.

---

## 9. MCP Tool & Output JSON Schemas

- **`schemas/envelope.schema.json`** defines the universal `AmberEnvelope`: `status`, `result`, `citations[]` (anchor-typed, with conditional required fields: `PDF_SPAN` needs page and bbox, `XLSX_CELL` needs `sheet_cell`, `EMAIL_SPAN` needs Message-ID and char range), `confidence` (score, band, method, components), `hitl` (required, reasons, blocking), `telemetry` (latency, tokens including cache, `cost_usd`, `pricing_version`), `provenance`, `warnings` and `error`.
- **`schemas/tools.schema.json`** defines `GoalSpec`; the in/out of all inbound tools; `ParsedDocument`; `QuoteExtraction`; `level_bids`, `check_compliance` and `forecast_delivery` in/out. **Money is integer USD** (floats are rejected).

**Generation** (verified, §16 check 5):

```bash
datamodel-codegen --input schemas/tools.schema.json --input-file-type jsonschema --output-model-type pydantic_v2.BaseModel --base-class amber_schemas.base.AmberBase --output packages/amber_schemas/models.py
```

Run the same for `envelope.schema.json`. MCP tools return those models; the SDK advertises them as `outputSchema` and returns `structuredContent`. Two findings from actually running it:

1. **`AmberBase` must drop `None` fields.** `MCPServer` serializes with `model_dump(mode="json", by_alias=True)` and no `exclude_none`. Unset optionals would otherwise reach clients as `null`, which the schema rejects (E-48).
2. **Generated Pydantic does not enforce the envelope's `if/then` anchor rules** (for example, `PDF_SPAN` requires page and bbox). Every boundary therefore also runs `amber_schemas.validate(envelope, tool)`, a jsonschema check against both files. The smoke test asserts that Pydantic accepts a bbox-less PDF citation and the boundary rejects it.

**Registry.** `tools.schema.json → x-tool-registry` maps server → tool → (input def, result def) for all **46 tools on 11 servers**. Check 8 resolves every ref and confirms §5 names exactly those tools. Contract pinning (E-40) hashes these defs.

An example envelope (`mcp-bid-leveler/level_bids`, abridged; the full instance is built from ground truth in `verify_blueprint.py`):

```json
{
  "schema_version": "amber.envelope/1.0", "status": "OK",
  "result": {
    "bid_tab": [{"vendor_id": "V-A", "rev": "A", "line_item_sum": 1182400, "printed_total": 1128400,
                 "arithmetic_ok": false, "arithmetic_delta": 54000,
                 "adders": [{"scope_item": "freight_to_jobsite", "amount": 38500, "reason": "EXCLUDED",
                             "citation_ids": ["cit_…excl", "cit_…allow"]}],
                 "leveled_total": 1304700}],
    "ranking": ["V-A", "V-B", "V-C"], "excluded": [{"vendor_id": "V-D", "reason": "NO_BID"}, {"vendor_id": "V-X", "reason": "NOT_PREQUALIFIED"}]},
  "citations": [{"citation_id": "cit_…", "artifact_id": "sha256:…", "anchor_type": "PDF_SPAN", "page": 14,
                 "bbox": [72.0, 688.4, 540.0, 702.1], "quoted_text": "Prices FOB factory; freight, offloading and rigging by others",
                 "verified": true, "verifier": "exact"}],
  "confidence": {"score": 0.93, "band": "HIGH", "method": "rule_composite",
                 "components": {"extraction": 0.97, "citation_coverage": 1.0, "arithmetic": 1.0, "cross_source_agreement": 0.9}},
  "hitl": {"required": false},
  "telemetry": {"latency_ms": 41, "llm_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
  "provenance": {"server": "mcp-bid-leveler", "tool": "level_bids", "tool_version": "0.1.0", "input_fingerprint": "…"}
}
```

**Claude API usage rules** (from the claude-api skill reference, checked 2026-11-24):
- Use `client.messages.parse(output_format=Model)` or `output_config={"format": {"type": "json_schema", ...}}`.
- **Forced `tool_choice` (`any`/`tool`) returns 400 on Opus/Sonnet 5.5**; use `auto` plus `strict: true` tools, or structured outputs.
- Never mix the Citations API with `output_config.format` (400).
- Opus 5.5's default effort is `medium`, so set effort explicitly per route.
- Include `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`) on Opus/Sonnet 5.5 routes, and check `stop_reason == "refusal"`.
- Use the Batch API (50% off) for offline eval sweeps only.

---

## 10. Model Routing, Latency & Cost-Per-Run Budget

| Task | Engine | Model / effort | Why |
|---|---|---|---|
| Totals, adders, reconciliation, ranking, % of cap | **Python** | none | zero arithmetic error |
| Dates, business days, P50/P80/P95, CPM float | **Python / numpy / networkx** | none | deterministic and seeded |
| Exclusion keyword sweep, entity rules, citation verify, invented-entity guard | **Python** | none | recall safety net and trust |
| Inbound email triage and routing | LLM | Haiku 5.5, low | high volume, simple |
| Entity-resolution leftovers, HITL ticket text, mitigation narrative, PO field mapping | LLM | Haiku 5.5, low/medium | cheap, short |
| Goal parse, quote extraction, spec requirements, ambiguity resolver, compliance free-text mapping, clarification drafts, steering parse | LLM | Sonnet 5.5, medium | accuracy at moderate cost |
| Plan compile (template fill or generic compose), structural replan, award memo | LLM | Opus 5.5, medium (high for `generic`) | hardest reasoning, few calls |

**ESTIMATE, from `python tools/estimate_cost.py`.** Inputs are assumed token counts per node at list prices (Opus $4/$20, Sonnet $2/$10, Haiku $0.10/$0.50 per MTok; cache reads Opus $0.20, Sonnet $0.10; writes at 1.25×). Assumed output speeds are 55/75/140 tok/s. **Nothing here is measured yet.**

| Metric | Estimate |
|---|---|
| LLM cost per flagship run | **$1.09** (quote extraction ×5 at $0.38 and the award memo at $0.26 dominate) |
| Same tokens all on Opus 5.5 | $2.03 → routing saves about 46% |
| Active compute, fully serial | 11.4 min |
| Critical-path LLM time with fan-out | about 4.0 min |
| Job wall-clock | dominated by simulated vendor and human waits (days); about 2.5 min in the demo at 1 sim-day = 10 s |

**Measured replacement.** `evals/report_economics.py` runs the flagship N=10 times (live API, fixed fixtures) and reads `v_job_economics` and `telemetry_spans`. It reports mean, min and max $/run, plus p50/p95 latency per node type and end-to-end active time, with the exact command, fixture hash and model IDs. The deck uses **only** that measured table. If any run errored, the result is marked `INCONCLUSIVE`.

**Budget guards.** `max_usd` defaults to $5 per job (about 4.6× the estimate); `max_llm_calls` is 200.

---

## 11. Synthetic Ground-Truth Fixture Pack

### 11.1 Source of truth

`fixtures/scenario_alpha.json` is in this folder. Everything rendered derives from it, and `tools/compute_ground_truth.py` derives every expected value into `fixtures/ground_truth.json` (reproducible: `--check`). All companies, people and model numbers are fictional and stamped **SYNTHETIC** in every footer, in line with the "never invent vendors" rule: we never present them as real.

**No built-in answers.** Runtime code (`packages/`, `apps/`, `servers/`) must never read `fixtures/ground_truth*.json`, `fixtures/variants.py` oracles, or `_anchors.json`; those are for `evals/` only. A CI lint fails the build on any such reference:

```bash
grep -rE "ground_truth|_anchors\.json|fixtures/variants" packages apps servers
```

The LLM replay cache holds the system's *own* earlier responses, keyed by request hash. It is never hand-written.

### 11.2 Documents to render (`fixtures/generate_docs.py`, Day 1, owner C)

| File | Format | Traps embedded (and the ground-truth key) |
|---|---|---|
| `spec_26_23_00.pdf` | 22-page native PDF, CSI 3-part format | R-01..R-10 at clauses 1.8.A-3.2.A; clause numbers are citation anchors |
| `drawing_equipment_schedule.pdf` | 1 page, a table | `SWGR-2A` (target) **and** the distractor `SWGR-2B` (Phase 3) |
| `budget.xlsx` | sheets `Budget`, `Leveling Allowances` | cap $1,450,000 at `Budget!C7`; allowances at `Leveling Allowances!C3:C7` |
| `quote_VA_northline.pdf` | 16-page native PDF | line-item table split across pp.2-3 with a repeated header; **printed total $1,128,400 vs sum $1,182,400**; p.14 footnotes 3/5/6 exclude freight, rigging, seismic docs and FWT; p.15 copper escalation; "34-38 weeks ARO after approved submittals"; alias `480V Main Dist Swgr MSG-2` |
| `email_VB_quote.eml` + `VB_pricing.xlsx` | MIME email + XLSX | `Pricing!D8 "$0 - included"` freight; `Clarifications!B12` rigging by EC; `Clarifications!B4 "65kAIC @ 480V frames"` vs the email body's "fully per plans and specs" (**evidence conflict**); "28 to 32 wks after approved submittals"; alias `Item #26-04`; the webhook re-delivers the same Message-ID |
| `quote_VC_cobalt_scan.pdf` | rasterized at 200 dpi, 1.2° skew, Gaussian noise | all-inclusive $1,329,000; "Ship 10/15/2027 provided approved submittals returned by 03/05/2027; day-for-day thereafter"; ANSI 49 finish (minor); cover email says the data sheet is attached but **the attachment is missing** until day 9 |
| `email_VD_nobid.eml` | email | no-bid, day 3 |
| `email_VX_unsolicited.eml` + PDF | email | not prequalified, $1,150,000 (cheapest face value): must be excluded |
| `email_VA_confirm.eml` | email, in-thread | confirms the line-item sum (day 11) |
| `quote_VB_revB.pdf` | PDF, reply in the same thread (`In-Reply-To`) | 100 kAIC, +$52,600 on line 1, total $1,294,350, "30-34 weeks ARO approved submittals" |
| `schedule_alpha.json` | P6-shaped, 60 tasks | `PR-SWGR-2A-DLV` FINISH_ON_OR_BEFORE 2027-12-01; successors: set, terminate, energize |
| `erp_seed.json` | vendors V-A..V-D (prequalified for 26 23 00), V-X absent; history values as in the scenario | for the vendor-intel and prequalification check |
| `submittal_log.json` | 40 rows | 9 overdue more than 7 days across 5 responsible parties (job type #2) |
| `event_stream_alpha.json` | timeline | the sim-day events, including the chaos actions (503, dup delivery, `kill -9` point) |

The generator also writes `rendered/_anchors.json`, the true page/bbox of every trap string, so citation accuracy is measured by **IoU ≥ 0.5** against the true box, not by eyeballing.

### 11.3 Variant generator (`fixtures/variants.py`, guards against "built-in answers")

The seeded variants randomize:
- the bidder count (3-8);
- which scope items are excluded, and where (footnote vs clarifications sheet vs body);
- split points in tables;
- lead-time phrasing (10 grammars);
- the kAIC deviation (on or off, which vendor);
- vendor typos in totals;
- OCR noise level;
- non-USD freight with a dated FX rate.

The same oracle computes the ground truth. The default suite runs 30 variants; Round 2 adds more. Accuracy is reported as exact-match on the leveled totals, recall and precision on exclusions, recall on critical findings, and the recommendation match rate.

---

## 12. Automated Verification & Chaos Eval Suite

Run `pytest evals/ -m "not live"` for deterministic tests (LLM replay cache) and `pytest evals/ -m live` against the API. Every test asserts on **real side effects** (rows in `mail.db`/`erp.db`, the event log), not on mocks.

| ID | Proves | Procedure | Pass predicate |
|---|---|---|---|
| **T-01** | (a) kill -9 recovery with 0 duplicate emails or POs | Run the flagship; `sim/chaos.py` sends SIGKILL to `amberd` at 20 seeded random points, including inside every ledger window; restart each time | `mail.db` outbound count per (vendor, kind) = ground truth; `purchase_orders` count = 1; the final `state_hash` equals an uninterrupted run's |
| T-02 | duplicate webhook dedupe | re-deliver V-B's Message-ID 3 times | one `EXTERNAL_EVENT_RECEIVED`; one quote row |
| **T-03** | (b) Rev B invalidation and replan | deliver Rev B after the provisional V-C award ticket opens | re-run set == `invalidation.rerun_nodes`; satisfied nodes == `satisfied_causal_nodes`; `untouched_nodes` not re-run (their span counts unchanged); old ticket SUPERSEDED; approving it returns `STALE_NONCE`; final recommendation V-B |
| T-03b | committed effect + revision | a variant where the award notice was already sent | an IRREVERSIBLE_ACTION ticket with compensation; no automatic re-send |
| **T-04** | (c) hidden-exclusion recall, extraction, entity resolution | on the fixture plus 30 variants | exclusion recall ≥ 0.95, precision ≥ 0.95; all 7 aliases linked to `EQ:SWG-480V-DC02`, `SWGR-2B` not linked; citation IoU ≥ 0.5 for ≥ 95% |
| **T-05** | (c) zero arithmetic error | compare the bid tab with the oracle | every `leveled_total` exact to $1; V-A Δ $54,000 flagged; MCP smoke passes |
| **T-06** | (d) calibrated HITL on a critical deviation | run to `recommend` with V-B Rev A | a CRITICAL_NON_COMPLIANCE ticket on R-02 with a spec citation **and** the vendor data-sheet citation, plus an EVIDENCE_CONFLICT referencing the email; V-B never recommended while open; across variants, critical-finding recall = 1.0 |
| T-07 | missing document → wait, not guess | V-C data sheet withheld | `compliance:V-C` WAITING; one in-thread request; resumes on day 9 |
| T-08 | never invent vendors | the full run | 0 emails to V-X; V-X excluded; the guard finds 0 vendor or model tokens absent from the sources |
| T-09 | schedule math | `forecast_delivery` with the fixture seed | percentiles equal the oracle exactly (same seed); P(on time) within ±0.005 |
| T-10 | steering and constraint change | `steer_job("need date moves to 2027-11-15", confirm=true)` | only `schedule_risk:*`, `recommend` and downstream re-run; plus the "hold A and negotiate A" contradiction surfaced as a question |
| T-11 | 503 retry | the email connector fails attempt 1 for V-C | one delivered message; 2 attempts in the spans |
| T-12 | specialist outage | stop `mcp-bid-leveler` for 90 s | the breaker opens; nodes park; the job resumes and completes after restart |
| T-13 | cost guard | `max_usd=0.05` | COST_GUARD ticket; 0 LLM calls after the pause |
| T-14 | citation and schema integrity | tamper one `quoted_text`; return malformed JSON from a specialist | `verified=false` → report `is_final=false`; the malformed envelope is rejected and the node fails cleanly |
| T-15 | generality: chase submittals | run the job-type-#2 fixture | exactly 5 emails, 0 to parties with nothing overdue; submittal updates DRAFT until approved |
| T-16 *(stretch)* | unseen job | "Find long-lead items with negative float and draft an expedite plan" | plan approved; all side effects DRAFT; output cites schedule tasks |
| **T-17** | (e) economics and latency | `evals/report_economics.py --runs 10 --live` | report written with the command, fixture SHA, model IDs, mean/min/max $/run, p50/p95 per node type; `INCONCLUSIVE` if any run errored |
| T-18 | replay determinism and time travel | fold the events from 0 | the projection `state_hash` equals the live tables; `as_of_seq` returns the historic bid tab (Rev A ranking) |

**CI:** `make verify` runs `tools/verify_blueprint.py` plus the non-live evals; `make chaos` runs T-01 with 20 kill points.

---

## 13. Day-by-Day Build Plan

There are four parallel ownership tracks. Each track owns disjoint directories (no shared files except `schemas/`, which is frozen at Day 1, 12:00 IST; changes after that need a PR approved by A).

- **A, Harness (infra lead):** `packages/amber_harness`, `apps/amberd`
- **B, Documents and specialists:** `servers/mcp_doc_parser`, `mcp_bid_leveler`, `mcp_spec_compliance`
- **C, Connectors, fixtures and evals:** `servers/mcp_email|erp|vault|schedule|vendor_intel`, `mcp_schedule_risk`, `fixtures/`, `sim/`, `evals/`
- **D, Product surface:** `apps/mission_control`, `mcp_notify`, HITL UX, README, demo and deck

With 3 people, D's work is split between A (HITL API) and C (UI via HTMX fallback). With 2 people: A+D and B+C, and stretch goals are dropped.

**Day 0 (Nov 24-29, Round 1 is already open):**
- Repo skeleton.
- Copy `schemas/`, `fixtures/` and `tools/` from this blueprint.
- `uv` workspace.
- Generate the Pydantic models.
- Gate: `make verify` green in the new repo.

| Day | A: Harness | B: Docs and specialists | C: Connectors, fixtures, evals | D: Product surface | **Done gate (end of day)** |
|---|---|---|---|---|---|
| **1 (Nov 30)** | store actor, events, fold, checkpoints; inbound MCP (create/get/list_capabilities) on Streamable HTTP | doc-parser: native PDF blocks and tables with bbox; XLSX; EML | `generate_docs.py` renders every fixture plus `_anchors.json`; erp/mail/schedule DBs seeded; vault | UI skeleton; REST/SSE client; DAG view on fake events | `make verify` green; MCP Inspector creates a job; all fixture files render; parser returns V-A's split table rows with page/bbox |
| **2 (Dec 1)** | scheduler, leases, waits (EVENT/TIMER/QUORUM), ledger, node registry; **T-01/T-02 on real email-connector nodes** | table stitching; OCR path on V-C; `extract_quote` (Sonnet) with block-ID citations | `mcp-email` plus `vendor_bot` (sim clock); `chaos.py` (kill, 503, dup) | HITL inbox; ledger panel | **T-01 and T-02 green** (otherwise switch to DBOS on Day 3 morning); V-A extraction matches the oracle line items |
| **3 (Dec 2)** | planner (goal parse, template compile), conditional inserts, HITL gateway with nonce | exclusion sweep, resolver, `level_bids`; `extract_requirements`, `check_compliance` | `mcp-schedule-risk` (MC, CPM); vendor-intel; T-04/T-05/T-09 harness | bid tab with click-through citations (pdf.js bbox highlight) | live LLM run from goal to bid tab on Rev A fixtures; **T-04, T-05, T-09 green** |
| **4 (Dec 3)** | invalidation (`node_reads`, early cutoff, supersede tickets), steering, `reconcile_specialists` | `diff_revisions`; evidence-conflict collection | Rev B and steering fixtures; T-03, T-06, T-07, T-10 | timeline, time travel; economics panel | **full flagship end to end** with Rev B flip to V-B; **T-03, T-06, T-07, T-10 green** |
| **5 (Dec 4)** | cost guard, breaker, contract pinning; `chase_late_submittals` template | award packet and report verifier (unverified-claims count); invented-entity guard | variants generator (30); T-08, T-11 to T-15, T-18; `accuracy_report.py` | Slack ticket (stretch); polish | **Feature freeze 18:00 IST.** T-01 to T-15 and T-18 green; accuracy report on 30 variants written |
| **6 (Dec 5)** | perf: prompt caching, fan-out; replay-only mode | fix the accuracy misses found on Day 5 | **T-17 live economics (N=10)** | README `make demo`; record 3 demo takes; deck v1 | economics table measured (or `INCONCLUSIVE`, stated); a clean-clone `make demo` works on a second laptop |
| **7 (Dec 6)** | bug bash | bug bash | rerun the full suite on the final commit | final video ≤ 5:00, deck 10 slides | **Submit by 18:00 IST** (deadline 23:45 IST): repo, video, deck, team details |

**Round 2 (Dec 12-17, if top 10):** improvement is weighted, so hill-climb on the variant suite. Freeze a held-out test split and report its before/after numbers on the finale slide.

---

## 14. Demo Script (≤ 5:00) & Slide Deck outline

### 14.1 Demo script

The screen layout is Claude Desktop or MCP Inspector (left), Mission Control (right), and a terminal (bottom).

| Time | Show | Say (gist) |
|---|---|---|
| 0:00-0:15 | title card | "Long-lead procurement runs for weeks across email, PDFs, ERP and schedules. Amber Computer does it, durably and with receipts." |
| 0:15-0:40 | Claude Desktop calls `create_procurement_job` with the goal (§2.1); the DAG appears; the plan ticket shows the envelope (4 vendors, in-thread follow-ups) → Approve | "Plain-English goal, typed plan, approval before anything leaves the building." |
| 0:40-1:15 | RFQs dispatch; V-C send fails (503) and retries; **`kill -9 amberd` mid-dispatch on camera**; restart; the ledger panel shows `reconciled`; `mail.db` shows exactly 4 RFQs | "Crash mid-send. On restart it reconciles before re-sending. Zero duplicate emails." |
| 1:15-1:55 | Sim clock ×: V-D no-bid; V-A PDF; V-B email+XLSX (the duplicate delivery is ignored); V-X flagged as not prequalified; V-C scan with a missing data sheet → node WAITING → arrives | "Days of vendor mail in 40 seconds: no-bids, duplicates, an unsolicited bid, and a missing attachment. It waits instead of guessing." |
| 1:55-2:35 | Bid tab: face value vs leveled. Click the V-A freight adder → PDF p.14 with the bbox highlighted, plus the allowance cell; banner: printed total off by $54,000 | "The cheapest bid isn't. Four exclusions in a footnote, and a typo worth $54k. Every number clicks to its source." |
| 2:35-3:05 | HITL: CRITICAL R-02, with the spec clause 2.2.B and the vendor data sheet side by side, plus a conflict with the cover email's "per plans and specs"; the PM picks "request 100 kA requote" | "It doesn't trust 'per plans and specs'. It shows both sources and asks." |
| 3:05-3:50 | The provisional award ticket for V-C is open; Rev B lands; **only the V-B branch and its downstream nodes pulse STALE** (20 nodes stay green, and the V-B requote request shows SATISFIED); the old ticket is SUPERSEDED; clicking Approve on it returns `STALE_NONCE`; the recommendation flips to V-B; the fan chart shows V-A's P80 12 days late | "The world changed mid-flight. It re-ran only what depended on the revision, and refused a stale approval." |
| 3:50-4:20 | Award ticket (90.9% of cap; schedule float 30 days at P80) → Approve → PO **DRAFT** in ERP; award packet with 0 unverified claims | "Irreversible steps are always a human's. The agent drafts; you issue." |
| 4:20-4:50 | Economics panel ($/run, tokens by model, p50/p95, **from the T-17 measured run**); eval scoreboard (T-01..T-18, 30 variants); 5 s of job #2 "chase late submittals" on the same harness | "[Measured $/run from T-17] per run. Same harness, a different job, no code change." Say "measured" only if T-17 completed without errors; otherwise show the ESTIMATE label. |
| 4:50-5:00 | architecture plus the portability strip | "Swap the connectors and it's AP, legal ops or RevOps." |

### 14.2 Slide Deck (10 slides)

1. **Problem:** long-lead data center procurement; switchgear examples; the cost of a slipped required-on-site date.
2. **What Amber Computer does:** the goal → plan → specialists → HITL → award packet loop (one diagram).
3. **Live-proof moments:** crash recovery, Rev B replan, critical deviation, citations (4 stills from the demo).
4. **Architecture:** the §4 diagram; event log, ledger and invalidation called out.
5. **Trust:** citation anchors (bbox), deterministic math, the confidence formula, the HITL policy table, "never invent" guard.
6. **Specialists and connectors:** the MCP catalog; contract pinning; how they disagree and get reconciled.
7. **Accuracy:** variant-suite results (exclusion recall/precision, exact totals, critical-finding recall, recommendation match), with the exact command and variant count.
8. **Models, cost and latency:** the routing table plus the **measured** $/run and p50/p95 table (T-17); calibration plot if done.
9. **Customer value and portability:** PM workflow before and after; the §5.4 portability table.
10. **Team, Round 2 plan and ask:** what improves next (held-out split); repo link; one-command run.

---

## 15. Open risks & `[Not publicly listed]`

| Item | Status | Mitigation |
|---|---|---|
| Amber's own MCP client behaviour (protocol version, Tasks support, auth) | `[Not publicly listed]` | Plain tools plus job handles work on every protocol era; stdio and HTTP both shipped |
| Judges' test data and environment | `[Not publicly listed]` | Variant suite, `make demo` from a clean clone, committed rendered fixtures, replay mode |
| Exact Round 2 improvement weighting | `[Not publicly listed]` | Held-out split; before/after numbers |
| Real LV switchgear lead times or prices | no public independent figure (research/02 §2.1) | Fixtures are labelled synthetic; the model takes vendor-quoted ranges as input and never asserts a market number |
| Section 232 copper tariff tier for switchgear | unverified (research/02 §2.3) | Extract escalation clauses; don't compute tariffs |
| Haiku 5.5 cache-read price | assumed at 0.1× input in the estimate | Measured telemetry replaces the estimate |
| Postgres DDL | untested | SQLite for submission |

---

## 16. Verification log

**Command.** Copy the folder to a scratch path, then run the README command verbatim in a fresh venv:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-verify.txt && .venv/bin/python -I tools/verify_blueprint.py
```

**Environment.** Python 3.14.7, macOS, 2026-11-24, with pinned `jsonschema 4.26.0`, `numpy 2.5.5`, `mcp 2.3.0` and `datamodel-code-generator 0.100.0`. Result: 8/8 PASS, exit 0. Output:

```
PASS  1. harness.sql builds + enforces invariants                                          harness 15 tables + connectors 11 tables; 9 constraint violations correctly rejected; economics view = (2, 1500, 0.0041)
PASS  2. JSON Schemas valid + ground truth fits contracts + negatives rejected             2 schema files valid; 7 positive instances from ground truth OK; 6/6 negatives rejected
PASS  3. ground truth reproducible                                                         ground_truth.json reproducible: OK
PASS  4. kill -9 => exactly one email (both crash windows)                                 2 crash windows PASS
PASS  5. inbound MCP smoke: codegen models -> MCPServer -> envelope validated (mcp 2.3.0)  generated AmberEnvelope via structuredContent validates against both schema files; idempotent create; if/then gap caught by jsonschema
PASS  6. cost estimator runs                                                               ESTIMATED LLM cost per flagship run: $1.09
PASS  7. blueprint covers every required section                                           36 required headings present; 1020 lines
PASS  8. every tool in blueprint section 5 has an in/out schema (and vice versa)           46 tools across 11 servers; all refs resolve; blueprint section 5 and registry agree (46 names checked)
```

**What this does not cover (not yet verified):**
- the Postgres DDL;
- the Mermaid diagram rendering;
- any live LLM call: all $/run and latency figures are ESTIMATES until T-17 runs;
- Docling, OCR and pdf.js behaviour;
- FastMCP Tasks;
- the DBOS fallback.

**Found while building, and folded into the design.** Each item came from running something, not from reading.

1. **Sync tools and SQLite threads.** The first MCP smoke run failed with `UnexpectedToolError`. `MCPServer` runs sync tools in a worker thread, and a `sqlite3` connection is bound to its creating thread. Fix: async tools and a single-writer store (E-46).
2. **Nulls in `structuredContent`.** Returning a generated `AmberEnvelope` failed schema validation: the SDK dumps results with no `exclude_none`, so unset optionals became `null`. Fix: an `AmberBase` that drops `None` (E-48).
3. **Pydantic misses the anchor rules.** Generated Pydantic accepts a `PDF_SPAN` citation without page or bbox. Fix: a mandatory jsonschema boundary validation, asserted in check 5.
4. **The hand-typed invalidation set was wrong.** It missed `reconcile_specialists` and `notify`. Deriving it from `plan_graph` then exposed a second bug: an over-broad causal-chain rule would have skipped re-checking `compliance:V-B` after the 100 kA requote. Fix: only the request, its wait, and the authorising HITL are SATISFIED (§4.1).
5. **No recommendation flip.** The first fixture did not flip the recommendation on Rev B (V-C before and after). The Rev B adder was changed to $52,600; the oracle asserts the flip.
6. **Seismic paperwork misclassified.** The first fixture marked V-A's excluded seismic *paperwork* as a CRITICAL product non-compliance. It was corrected to a leveling adder, with the equipment itself certified.
7. **Hand-written invariants were incomplete.** They missed the day-7 reminder to V-C and V-A's price validity lapsing before award. Both are now derived by the oracle (`reminder_emails_sent`, `risk_register`).
8. **Portability.** `ground_truth.json` embedded the numpy version. It was removed, and numpy is pinned exactly in `requirements-verify.txt`, because seeded percentiles depend on the numpy release.
