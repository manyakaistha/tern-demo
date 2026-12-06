# 04 - Durable runtime options, document parsing with citations, schedule-risk tooling

Date of research: 2026-11-24. Team: 2-4 people, 7 days.

Legend:
- (V) = verified this session: version/date/license/requires_python pulled from the PyPI JSON API (https://pypi.org/pypi/<pkg>/json) on 2026-11-24, or from the vendor doc page cited.
- [Inferred] = my inference or prior knowledge NOT re-verified this session. Treat as a hypothesis, check before betting the architecture on it.
- Versions below are only those I actually read from PyPI. No other version numbers are asserted.

---------------------------------------------------------------------
## PART A - Durable execution

### A.0 Version / license snapshot (PyPI, queried 2026-11-24) (V)

| Package | Latest | Uploaded | License (PyPI) | Python |
|---|---|---|---|---|
| temporalio | 1.36.1 | 2026-11-14 | MIT | >=3.11 |
| dbos | 3.6.0 | 2026-11-17 | MIT | >=3.10 |
| restate-sdk | 1.5.4 | 2026-11-17 | not declared in PyPI metadata (check repo) | >=3.11 |
| inngest | 0.5.20 | 2026-11-02 | not declared in PyPI metadata | >=3.10 |
| hatchet-sdk | 1.46.0 | 2026-11-13 | MIT | >=3.10,<4 |
| prefect | 3.9.4 | 2026-11-19 | Apache-2.0 | >=3.11,<3.16 |
| langgraph | 1.2.24 | 2026-11-20 | MIT | >=3.10 |
| langgraph-checkpoint-sqlite | 3.1.3 | 2026-10-30 | MIT | >=3.10 |
| langgraph-checkpoint-postgres | 3.2.1 | 2026-11-14 | MIT | >=3.10 |
| pydantic-ai(-slim) | 2.71.0 | 2026-11-19 | MIT | >=3.11 |

Note: numpy 2.5.5 and networkx 3.7 require Python >=3.12; pin the project to 3.12+ to avoid resolver surprises (V).

### A.1 Per-option detail

#### Temporal (Python SDK `temporalio` 1.36.1, MIT)
- Footprint: needs a Temporal Service. For dev, `temporal server start-dev` runs a single local process (embedded SQLite, optional `--db-filename`) plus Web UI. Production = multi-service cluster + Cassandra/Postgres/MySQL (+ optional Elasticsearch for visibility). [Inferred - prior knowledge; not re-fetched]
- Crash recovery: event history replay. Workers are stateless; on restart (or after kill -9) the workflow is replayed deterministically from history on any worker. Activity timeouts + retry policies cover crashed workers. [Inferred, widely documented behaviour]
- Durable sleep / wait: `workflow.sleep()`, timers, `workflow.wait_condition()`, Signals (`@workflow.signal`), Updates, Queries. Multi-day/month waits are first class. Time-skipping test env exists in SDK. [Inferred]
- Side effects: activities are at-least-once; idempotency is the user's job (activity id / workflow id + your own idempotency key). Workflow ID uniqueness gives workflow-level dedupe. [Inferred]
- Versioning: `workflow.patched()` / Worker Versioning / replay testing (`Replayer`). Powerful but the most conceptually heavy item. [Inferred]
- Observability: Web UI with full event history (best-in-class "time travel" inspection of what happened), OpenTelemetry interceptors, Prometheus metrics. [Inferred]
- Selective DAG invalidation: none built in. You model a DAG as child workflows/activities yourself; "reset" workflow to an event ID exists (re-runs from a point) but not "only dirty nodes". [Inferred]
- Learning curve: steep (determinism sandbox, replay, workflow/activity split, sandbox import restrictions). Highest ceiling, highest risk for 7 days.

#### DBOS Transact (Python `dbos` 3.6.0, MIT)
- Footprint: a library, no server. State lives in Postgres (production) or SQLite (dev/test; docs say SQLite is not recommended for production). (V for SQLite note: https://www.mintlify.com/dbos-inc/dbos-transact-py/installation, third-party mirror of the docs; DBOS GitHub: https://github.com/dbos-inc/dbos-transact-py)
- Crash recovery: workflows checkpoint each step's result in the DB; on restart, incomplete workflows are recovered and resume from the last completed step. "Workflows always run to completion"; uncaught exceptions put it in `ERROR` and it is NOT recovered. (V: https://docs.dbos.dev/python/tutorials/workflow-tutorial)
- Durable sleep / wait: `DBOS.sleep` stores the wakeup time in the DB so it survives restarts; `suspend=True` (needs `suspend_mode` config) frees memory/queue capacity during long waits. `DBOS.recv` is referenced in the same page; `DBOS.send`/`DBOS.recv` (messaging) and `set_event`/`get_event` exist in the communication tutorial. (V partially - the tutorial page names recv; send/set_event I did not read the page for, [Inferred] from prior knowledge)
- Side effects: steps are at-least-once; a completed step is never re-executed; DB transactions (`@DBOS.transaction`) commit exactly once. Workflow ID acts as idempotency key: starting with `SetWorkflowID` a second time returns the existing workflow (or raises `DBOSWorkflowIDInUseError` with `workflow_id_reuse_policy="reject"`). (V, same page)
- Determinism: workflow function must call same steps with same inputs in same order; non-determinism (random, time, I/O) belongs in steps; mismatch raises `DBOSStepNondeterminismError`. (V)
- Versioning: workflows are tagged with `application_version`; recovery only runs workflows of the matching version; `auto_upgrade` of old-version workflows is Enterprise-only per a search snippet (UNVERIFIED, check). (partly V via search result)
- Time travel / selective re-execution: `DBOS.fork_workflow(workflow_id, start_step, application_version=None)` creates a new workflow that re-uses recorded results for steps < start_step and re-runs from `start_step`. Signature from a third-party mirror and the repo README; verify against installed 3.6.0. Fork-from-step is the closest off-the-shelf "re-run from here" primitive, but it is linear (step index), not dirty-node-subset DAG invalidation. (V-ish)
- Observability: `list_workflows`, `list_workflow_steps`, built-in OpenTelemetry traces, optional Conductor/console (commercial). [Inferred]
- Queues: `Queue` with concurrency / rate limits, `DBOS.enqueue_workflow_async`. (V)
- Learning curve: lowest of the real durable-execution engines. Decorators `@DBOS.workflow()`, `@DBOS.step()`. 1 day to productive.

#### Restate (`restate-sdk` 1.5.4)
- Footprint: needs the Restate server (pre-built binary for macOS/Linux, Docker image `docker.restate.dev/restatedev/restate:latest`, Homebrew, npx). Your Python code is an HTTP service the server calls. (V: https://github.com/restatedev/restate)
- Durable promises and timers are core primitives (V, same page). Awakeables (external completion by id), durable `ctx.sleep`, virtual objects with per-key serialized state. [Inferred]
- Side effects: `ctx.run` journals results; at-least-once with journaled outcome, so effectively-once when completed; user adds idempotency keys on invocation (idempotency-key header). [Inferred]
- License: GitHub page did not state it. My recollection: server is BUSL-1.1, SDKs MIT. UNVERIFIED - check LICENSE files.
- Versioning: immutable deployments; in-flight invocations stay pinned to their deployment version. [Inferred]
- Observability: built-in UI/CLI, journal introspection via SQL (`restate sql`). [Inferred]
- Learning curve: moderate; extra process; Python SDK is younger than TS/Java.

#### Inngest (`inngest` 0.5.20 Python SDK)
- Footprint: Inngest Dev Server (`npx inngest-cli dev`) for local; Inngest Cloud or self-hosted server for prod. Self-hosting supported as of Inngest 1.0, with no guaranteed support for self-hosters. (V: https://www.inngest.com/docs/self-hosting.md via search snippets)
- License: server/CLI under SSPL with delayed open-source (Apache-2.0) publication; SDKs Apache-2.0 (V via search snippet of README; one third-party page said BSL, conflicting, treat as outdated).
- Event-driven model: `step.run`, `step.sleep`, `step.wait_for_event` exist in TS; I did NOT confirm the Python equivalents - [Inferred] `step.wait_for_event` exists in Python SDK.
- Side effects: steps retried individually; at-least-once; idempotency via event id / function idempotency config. [Inferred]
- Python SDK is pre-1.0 (0.5.x) -> API churn risk. Selective DAG: no.

#### Hatchet (`hatchet-sdk` 1.46.0, MIT)
- Footprint: Hatchet engine + Postgres ("uses Postgres as a durability layer for both the task runtime and the observability system"); local via Hatchet CLI `hatchet server start` which needs Docker. (V: https://github.com/hatchet-dev/hatchet) A RabbitMQ-less deployment is plausible but not confirmed.
- Durable tasks are advertised as a drop-in for Temporal/DBOS style workflows; durable sleep + event waits listed. (V, same page). DAG workflows are first-class (tasks with `parents=`). [Inferred]
- Side effects: at-least-once, retries; user-provided idempotency. [Inferred]
- Selective DAG re-run: has replay/"reset" of failed runs in UI; no input-hash-based dirty tracking. [Inferred]

#### Prefect 3 (`prefect` 3.9.4, Apache-2.0)
- Footprint: runs flows in-process; server/UI via `prefect server start` (SQLite default, Postgres for prod). [Inferred]
- Durability: task result persistence + caching (`cache_key_fn`, `persist_result`), retries, transactions with rollback hooks (`transaction()` context -> saga-like). Flows are NOT event-sourced; a hard kill mid-flow generally leaves the flow "Crashed" and rerun re-executes using cached results where cache keys match. [Inferred]
- Waits: `pause_flow_run` / `suspend_flow_run` with `wait_for_input`; automations. [Inferred]
- Notable for this project: cache keys derived from inputs give an input-hash style "only re-run dirty tasks" behaviour for free (same `cache_key_fn` + `persist_result`). That is the closest off-the-shelf match to selective DAG invalidation. [Inferred - validate in a spike]
- Python-only, good UI; heavyweight for the task, and Prefect is workflow orchestration, not a durable-execution engine with exactly-once step semantics.

#### LangGraph (`langgraph` 1.2.24, MIT; checkpointers `langgraph-checkpoint-sqlite` 3.1.3, `langgraph-checkpoint-postgres` 3.2.1)
- Footprint: library only; compile with `checkpointer=`; pass `{"configurable": {"thread_id": ...}}`. Postgres via `PostgresSaver.from_conn_string(...)` + `.setup()`. `InMemorySaver` is non-durable. (V: https://docs.langchain.com/oss/python/langgraph/persistence)
- Durability modes: `durability=` argument on stream/invoke: `"exit"` (persist only when graph exits, incl. error or interrupt), `"async"` (default; persists while next step runs; small risk checkpoint is lost if process crashes), `"sync"` (persist before next step starts). (V: https://reference.langchain.com/python/langgraph/types/Durability and search snippet) -> use `"sync"` for kill -9 safety.
- `interrupt()` pauses and saves state, waits indefinitely; resume with `Command(resume=value)` and the same `thread_id`; node restarts from its beginning on resume, so code before `interrupt()` re-runs; multiple parallel interrupts resumed with a dict keyed by interrupt id; do not wrap in bare try/except; make pre-interrupt side effects idempotent. (V: https://docs.langchain.com/oss/python/langgraph/interrupts.md)
- Time travel: checkpoint history per thread (`get_state_history`, `update_state`, replay/fork from a checkpoint id). [Inferred - the persistence page I fetched only names time travel as a use case]
- Side effects: at-least-once at node granularity; no idempotency-key mechanism; you add your own ledger. Pending-writes mechanism saves successful sibling-node results within a superstep [Inferred].
- Waiting for days: `interrupt()` is fine but NOTHING wakes the graph: you must build the email poller/webhook that calls `Command(resume=...)`. No timers, no durable sleep.
- Versioning: none; changing graph topology with existing checkpoints is fragile. [Inferred]
- Selective DAG invalidation: no; fork from a checkpoint re-runs everything after it.

#### Pydantic AI durable execution (`pydantic-ai` 2.71.0, MIT)
- Integrations wrap agents for Temporal (`TemporalAgent`), DBOS (`DBOSAgent`), Prefect (`PrefectAgent`) so model calls and tool calls become activities/steps. [Inferred from prior knowledge of the feature - NOT re-fetched this session; confirm class names in https://ai.pydantic.dev/durable_execution/overview/]
- It adds no durability of its own: all semantics (replay, sleeps, signals) come from the underlying engine. Choose it only if the agent logic is Pydantic AI; otherwise use DBOS directly.

#### Hand-rolled event-sourced engine (SQLite WAL or Postgres)
- Footprint: a single file (SQLite) or the Postgres you already have. No new infrastructure, full control over exactly the features asked (selective invalidation, time travel, cost telemetry).
- Primitives (all [Inferred], standard Postgres/SQLite features):
  - `events(seq PK autoinc, run_id, node_id, type, payload JSON, ts, idempotency_key UNIQUE NULLABLE)` append-only. State = fold(events).
  - SQLite: `PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL` (NORMAL can lose last commits on power loss, but not on process kill -9; FULL is safest), `BEGIN IMMEDIATE` for writers, `busy_timeout`.
  - Postgres: `SELECT ... FOR UPDATE SKIP LOCKED` to claim tasks/outbox rows; `LISTEN/NOTIFY` as a wake-up hint only (not durable: always also poll); advisory locks `pg_try_advisory_xact_lock(hash(run_id))` to serialize per-run decisions.
  - Timers table `(wake_at, run_id)` polled by a scheduler loop = durable sleep. `waits(run_id, correlation_key, status)` + inbound-event dedupe table = wait-for-signal.
- Cost: you must write and test replay, timers, leases/heartbeats, retries, migrations. Realistically 2-3 engineer-days for a solid core. Highest control, highest risk of subtle bugs (lost wakeups, double-fire).

### A.2 Recommendation matrix (1 = poor, 5 = excellent; judgments are [Inferred])

| Option | Demo reliability | kill -9 recovery | Selective DAG invalidation | Time-travel inspection | Effort (5 = least work) | Infra to run |
|---|---|---|---|---|---|---|
| DBOS (SQLite/Postgres) | 4 | 5 (step-level, built in) | 2 (fork_workflow from step; DAG logic is yours) | 3 (list steps, fork) | 5 | none (a DB file) |
| Hand-rolled event store (+ pure-function DAG) | 3 | 4 if tested | 5 (you design hashing of inputs) | 5 (the log is the history) | 2 | none |
| DBOS + thin own DAG/invalidation layer | 4 | 5 | 5 | 4 | 4 | none |
| Temporal | 4 (once running) | 5 | 1 | 5 (UI) | 2 | dev server binary (cluster for prod) |
| Restate | 3 | 5 | 1 | 3 | 3 | server binary |
| Hatchet | 3 | 4 | 2 | 3 | 3 | engine + Postgres + Docker |
| Inngest | 3 | 4 | 1 | 3 | 3 | dev server; Python SDK pre-1.0 |
| Prefect 3 | 4 | 2 (crashed run, rerun w/ cache) | 4 (cache keys) | 3 | 4 | optional server |
| LangGraph + SqliteSaver/PostgresSaver | 4 | 3-4 with `durability="sync"` | 1 | 4 (checkpoint history) | 4 | none, but you build waker/timers |
| Pydantic AI + DBOS/Temporal | = underlying engine | = underlying | = underlying | = underlying | +1 day | = underlying |

Who supports re-running only dirty nodes? Nobody gives it off the shelf as an event-sourced engine. Closest: Prefect (input-keyed task cache), DBOS fork-from-step (linear), Temporal reset (linear). Build it yourself: node result key = hash(node_code_version, canonical(input_artifact_hashes)); on input change, diff hashes along the DAG topologically, mark dirty = changed inputs plus transitive descendants whose input hash changed; re-run only those, others reuse stored output event (early cutoff when a recomputed node yields an identical output hash). [Inferred design, standard build-system approach]

### A.3 Recommendation

1. Top: **DBOS Transact on Postgres (SQLite for dev) as the durability substrate, plus a small hand-written DAG/invalidation layer and an append-only domain event table for audit/time-travel.** Rationale: zero servers, step-level checkpointing with kill -9 recovery, durable sleep, send/recv, workflow-ID idempotency, MIT, easiest learning curve; the pieces it lacks (dirty-node selection, cost telemetry, domain event log) are small and exactly the differentiators for the project. Risk: SQLite is not recommended for production; use Postgres for the final demo if concurrency matters. Spike first: kill -9 mid-step test and a 1-minute `DBOS.sleep`/`recv` test in the first half day.
2. Runner-up: **fully hand-rolled event-sourced engine on Postgres (or SQLite WAL)** if the team wants the event log to be the product and has an engineer comfortable with concurrency; or **Temporal** if a reviewer values a proven engine and the team can tolerate a heavier learning curve and the local dev server.
3. Not recommended as the core: LangGraph (no timers/wakeups, node-granularity at-least-once), Prefect (not an event-sourced durable engine), Inngest/Hatchet/Restate (extra server, younger Python SDKs). LangGraph is fine as an inner "agent step" inside a DBOS step.

### A.4 Patterns (all [Inferred] standard practice unless cited)

- Transactional outbox: in the SAME DB transaction that appends the domain event, insert a row into `outbox(id, run_id, effect_type, payload, idempotency_key, status, attempts, next_attempt_at)`. A relay claims rows with `SELECT ... FOR UPDATE SKIP LOCKED LIMIT n`, performs the side effect, marks `sent`. Guarantees: effect at-least-once; dedupe via idempotency key at the receiver or in your own ledger. SQLite equivalent: single writer with `BEGIN IMMEDIATE` and a lease column (`claimed_by`, `lease_until`).
- Idempotency key design: deterministic, derived not random: `sha256(run_id | node_id | attempt-independent-logical-step | canonical(inputs))`. Do not include attempt number or timestamp. Persist `(key -> request_hash, response, status)` BEFORE and AFTER the call. Same key + different request hash = hard error (Stripe behaviour).
- Stripe-style idempotency keys: client sends `Idempotency-Key`; server stores first response (including failures) for the key for 24h and replays it. Pass the key to vendors that support it; for vendors that do not (SMTP email), check your own ledger first and use the vendor's own dedupe field (e.g., Message-ID you generate deterministically) so a retry sends the same Message-ID. [Inferred: Stripe docs https://docs.stripe.com/api/idempotent_requests - not fetched]
- Saga / compensation: each side-effecting node declares a `compensate()`; on failure of a later node run compensations in reverse order as their own durable steps (they must be idempotent). Record `Compensated` events. Emails cannot be unsent: model as "send correction" compensations.
- Postgres advisory locks: `pg_try_advisory_xact_lock(bigint)` keyed on hash(run_id) to ensure one decider per run; auto-released at txn end (safer than session-level locks with pooled connections).
- At-least-once webhooks + dedupe: verify signature, then `INSERT INTO inbox(provider, event_id, payload) ON CONFLICT DO NOTHING`; respond 2xx immediately; process asynchronously from the inbox; for vendor emails without ids, dedupe on RFC 5322 `Message-ID` (fall back to hash of normalized headers+body). Correlate replies to waits via `In-Reply-To`/`References` or a plus-address token (`approvals+<run>.<nonce>@...`).
- Wait-for-signal race: always write the wait record and check for an already-arrived event in the same transaction (otherwise lost wakeup if the email lands between "check" and "wait").
- Heartbeats/leases for long steps; recover orphaned `claimed` rows whose lease expired.
- Cost telemetry: emit `LLMCall` events `(run_id, node_id, model, input_tokens, output_tokens, cache_read/write tokens, latency, cost_usd computed from a pinned price table with effective date)`; the usage block from each Messages API response is the source of truth. Mark cost for retried/replayed calls as separate events so re-executions are visible and replayed (cached) results cost 0.

---------------------------------------------------------------------
## PART B - Document parsing with citations

### B.1 Library table (versions V from PyPI 2026-11-24)

| Tool | Latest | License | Gives | Notes |
|---|---|---|---|---|
| PyMuPDF (fitz) | 2.1 (2026-11-02) | **AGPL-3.0 or commercial (Artifex)** | words/blocks/spans with bboxes (`page.get_text("words"/"dict")`), `page.find_tables()`, rendering, OCR hook | Very fast. AGPL: if you distribute or expose over a network a combined work you must release source or buy commercial. Fine for a private hackathon demo; do NOT make it a hard dependency of a product you plan to close-source. [license text from PyPI classifier; legal interpretation Inferred] |
| pymupdf4llm | 2.1 | (not declared in PyPI JSON; same Artifex family, treat as AGPL) | Markdown extraction | page chunks with bboxes available [Inferred] |
| pypdfium2 | 5.15.2 | BSD-3 / Apache-2.0 | rendering, text with char boxes (PDFium) | Permissive alternative to PyMuPDF for rasterizing and char/rect extraction |
| pdfplumber | 0.11.11 (2026-11-21) | MIT (upstream; PyPI JSON field blank) | chars/words/lines/rects with coordinates, `extract_tables()` w/ `table.bbox`, `.cells` | Built on pdfminer.six; slower than PyMuPDF; excellent for ruled and text-aligned tables; origin top-left in `top/bottom/x0/x1`. |
| Camelot (camelot-py) | 2.2.0 (2026-11-21) | MIT | lattice/stream tables as pandas with `table._bbox`, `.cells`, parsing_report accuracy | Needs text PDFs; split tables across pages not merged -> you stitch. Verify 2.x requires Python >=3.11 (V). |
| Docling (IBM) | 2.152.0 (2026-11-23) | MIT | layout model + TableFormer table structure + reading order + OCR; `DoclingDocument` items each carry provenance (page_no, bbox, charspan) | Best open-source "layout-aware with provenance" option. Model downloads on first run (internet / pre-warm cache; do this before the demo). GPU optional; CPU is slow-ish (seconds/page) [Inferred]. Field names `prov[].page_no`, `prov[].bbox` (l,t,r,b,coord_origin), `charspan` are [Inferred] - the concept page confirms layout bboxes + provenance exist and items live in `texts`, `tables`, `pictures` (V: https://docling-project.github.io/docling/concepts/docling_document/). Docling bboxes often use BOTTOMLEFT origin: convert before drawing. |
| Unstructured | 0.27.37 (2026-11-06) | Apache-2.0 | elements with `metadata.coordinates`, `page_number`; `hi_res` strategy uses layout detection + OCR | Heavier dependency tree; table HTML via `text_as_html`; open-source core is the less accurate tier [Inferred]. |
| LlamaParse (llama-parse / llama-cloud-services 0.6.94, 2026-02-13) | client MIT; service is paid SaaS | cloud | markdown/JSON with page + bbox "items" (premium modes) [Inferred]. The `llama-parse` package last released 2026-02 - likely superseded/deprecated; check before using. Sends documents to a third party. |
| Azure Document Intelligence (azure-ai-documentintelligence 1.0.2, 2025-03-27) | SDK MIT; paid service | cloud | `prebuilt-layout`: paragraphs/tables/cells with `polygon`/`boundingRegions` in inches or pixels, page numbers, markdown output; handles tables spanning pages by emitting separate tables (user merges) [Inferred]. |
| AWS Textract (boto3 1.44.9) | Apache-2.0 SDK; paid service | cloud | `AnalyzeDocument` w/ TABLES/FORMS/LAYOUT; normalized (0-1) `Geometry.BoundingBox` per block; async APIs for multi-page. [Inferred] |
| Reducto (`reducto` 0.27.0) | proprietary SaaS, SDK license not declared in PyPI JSON | cloud | parse with block-level bboxes and page numbers, table extraction, advertises multi-page table merging [Inferred - vendor claims, unverified] |
| Tesseract via pytesseract 0.3.13 (2024-08-16, Apache-2.0) | Tesseract Apache-2.0 | local OCR | `image_to_data` gives word bboxes + confidences |
| ocrmypdf | 17.14.2 (2026-11-16) | MPL-2.0 | adds invisible text layer to scanned PDFs (Tesseract by default), `--sidecar`, `--deskew`, `--force-ocr` | Output PDF then flows through PyMuPDF/pdfplumber for coordinates. |
| pikepdf | 10.18.2 | MPL-2.0 | structural PDF manipulation |
| Docling OCR | (part of Docling) | MIT + engine licenses | engines: EasyOCR, Tesseract, RapidOCR, ocrmac [Inferred] - good enough for scanned pages and keeps provenance bboxes. |

Accuracy on multi-page split tables (all [Inferred]; test with your own samples before trusting): no open-source parser reliably merges a table that continues on the next page. Expect to implement your own stitching: detect continuation by (a) table touching page bottom/top margin, (b) same column x-positions (within tolerance), (c) repeated header row or missing header on continuation, (d) subtotal/"continued" markers; then concatenate rows keeping each row's `(page, bbox)` so every cell still has a coordinate.

Speed (relative, [Inferred] - NOT benchmarked here; per CLAUDE.md rule 4, any numbers you put in the demo must come from your own run): PyMuPDF >> pypdfium2 > pdfplumber/Camelot > Docling (neural layout, CPU) > OCR paths.

### B.2 Recommended stack and licensing posture
- Text layer docs: **Docling (MIT)** as primary for layout + tables + provenance; **pdfplumber (MIT)** as second-opinion for table cell geometry and char-level boxes; **pypdfium2 (BSD/Apache)** for rendering page PNGs (overlay highlight of citations). Use **PyMuPDF** only if the team accepts AGPL (hackathon-only) - its word/block bboxes and `search_for` are the fastest path to coordinates. Keep it behind an interface so it is swappable.
- Scanned: **ocrmypdf (MPL-2.0)** -> then treat as text PDF; or Docling OCR. Cloud fallbacks (Azure/Textract/Reducto) send documents off-box; check data-handling constraints with the hackathon rules.
- Citation record: `{doc_id, doc_sha256, page (1-based), bbox [x0,y0,x1,y1], coord_origin, page_width, page_height, units, text_span, extractor, extractor_version, confidence}`. Normalize every extractor to one coordinate system (e.g., PDF points, top-left origin) at ingestion; store page dimensions for rotation/crop-box issues. Persist the quote text and a hash of it so a citation can be re-verified.

### B.3 Anthropic Claude PDF support, Citations, Structured outputs (V from platform.claude.com docs, fetched 2026-11-24)

PDF support (https://platform.claude.com/docs/en/build-with-claude/pdf-support):
- PDF pages are processed as both text and images; each page typically uses 1,500-3,000 text tokens (plus image tokens); standard pricing, no extra PDF fee. Max pages per request 600 (100 when the context window is under 1M tokens). Dense PDFs can exhaust context before page limit. Upload via Files API and reference `file_id` for large/reused PDFs. Binary formats like .xlsx/.docx are NOT supported in document blocks - convert to text/PDF first.
- Supported models listed on the page include claude-sonnet-5-5, claude-opus-5-5, claude-haiku-5-5 and others.

Citations API (https://platform.claude.com/docs/en/build-with-claude/citations, status stable):
- Enable per document: `{"type":"document","source":{...},"title":..., "citations":{"enabled":true}}`.
- Citation types in response `text` blocks' `citations` list:
  - `char_location` (plain text docs): `cited_text`, `document_index`, `start_char_index` (0-indexed), `end_char_index` (exclusive).
  - `page_location` (PDFs): `start_page_number` (1-indexed), `end_page_number` (exclusive), `cited_text`, `document_index`.
  - `content_block_location` (custom content documents, you supply the block list): `start_block_index` (0-indexed), `end_block_index` (exclusive).
  - `search_result_location` for Search Result content blocks [Inferred from the feature; the page's grep did not display it - verify field names].
- PDFs are chunked by sentence; citations give PAGE granularity only, no bounding boxes. `cited_text` is not counted toward output tokens. Document indices are 0-indexed across all document blocks in the request.
- Streaming: citations arrive as `citations_delta` inside `content_block_delta`, one citation per delta.
- **Citations and structured outputs are incompatible**: enabling citations on any user-provided document/`search_result` block together with `output_config.format` returns a 400. (V)
- Implication for coordinates: use Claude's `page_location` + `cited_text` to select the page, then locate `cited_text` in your own extracted layer (fuzzy match on the page's words/spans from Docling/pdfplumber/PyMuPDF) to obtain bbox. Cleaner alternative that gets exact coordinates: give Claude your own extraction as `content_block_location` custom-content blocks (one block per layout element / table row, each carrying an id you can map back to `(page, bbox)`), or as Search Result blocks; cited block indices then map straight to your stored bboxes. [Inferred design; confirm chunking behaviour with a spike]

Structured outputs (https://platform.claude.com/docs/en/build-with-claude/structured-outputs, status stable):
- Request: `output_config={"format":{"type":"json_schema","schema":{...}}}`; or strict tool use (`strict: true` on a tool). Python SDK: `client.messages.parse(..., output_format=PydanticModel)` -> `response.parsed_output` (anthropic 2.12.0 on PyPI, V version).
- Schema limits: `additionalProperties:false` required on objects; no recursive schemas, no `oneOf` (use `anyOf`), no numeric min/max, no string min/maxLength, array `minItems` only 0 or 1; unsupported features 400. Use nested models, not bare `dict` (sent as empty properties -> `{}`).
- Pipeline pattern given the incompatibility: Stage 1 (citations on, free text) = grounded Q&A/evidence; Stage 2 (structured output on, NO citation docs) = convert the evidence + quoted spans into JSON, carrying the citation objects through your own code rather than asking the model to re-emit them. Or do extraction with structured outputs over your own parsed blocks (each with a block id the model must echo) and look up bboxes by id - no citations feature needed.

### B.4 Excel and email
- Excel (openpyxl 3.1.5, MIT; last release 2024-06-28 - stable, no recent releases): `load_workbook(path, data_only=False)` for formulas and `data_only=True` for cached values (open twice; cached values are None if the file was never calculated by Excel/LibreOffice). Cell citation = `{sheet, cell_coordinate ("C14"), value, formula, number_format}`; `ws.merged_cells.ranges` to resolve merged cells; `ws.defined_names`; read_only mode for large sheets (loses some metadata). Citation = `file#Sheet1!C14`; also hash the workbook. [Inferred API from prior knowledge; version V]
- Email: stdlib `email` with `policy=email.policy.default`, `email.message_from_binary_file`. `msg.walk()` for MIME parts, `part.get_filename()`, `part.get_content()` for decoded body, `msg.get_body(preferencelist=('plain','html'))`; `msg.iter_attachments()`. Threading per RFC 5322: `Message-ID`, `In-Reply-To`, `References` (list; root = first id); fall back to normalized Subject + participants when headers absent (some clients strip them). Store raw `.eml` bytes + sha256 as the evidence; cite as `{message_id, part_index, char range}`. Parse forwarded messages (`message/rfc822`) recursively. [Inferred]

### B.5 Generating synthetic test PDFs
- reportlab 5.1.0 (BSD): Platypus `SimpleDocTemplate`, `Table` with `repeatRows=1` produces a table that splits across pages with repeated header (test case for stitching) and `splitByRow`; `Table` without repeatRows tests the headerless continuation; footnotes via `Paragraph` at page bottom using `onPage` callback or `<super>` markers. Pure Python, deterministic, no system deps. Recommended generator. [Inferred API; version V]
- WeasyPrint 70.0: HTML/CSS -> PDF; CSS paged media (`@page`, `thead {display: table-header-group}`, `float: footnote` supported in CSS GCPM) gives real footnotes and split tables easily; requires Pango system libs (macOS: brew install pango) - setup risk. [Inferred]
- fpdf2 2.9.0 (LGPL-3.0): simple, `table()` context manager, `add_page`, footnote text is manual; LGPL ok for dynamic use.
- "Scanned" PDFs: render pages to PNG at 150-300 dpi (pypdfium2), apply `skew` rotation (-1..1 deg), Gaussian blur, additive noise, JPEG compression, contrast change (Pillow/numpy), then assemble to an image-only PDF (Pillow `save(..., "PDF")`, or img2pdf), then `ocrmypdf --deskew --rotate-pages` and check output. Keep the ground-truth bboxes from the generator (reportlab can record cell coordinates via a custom flowable/`afterFlowable` hook) so you can measure citation bbox IoU against truth - a "test behavior, not implementation" check. [Inferred]
- Include test cases: table split across 2-3 pages with and without repeated headers; merged cells; rotated page; footnote markers; two-column layout; stamp/watermark; scanned low-contrast page.

---------------------------------------------------------------------
## PART C - Schedule risk

- Monte Carlo with numpy 2.5.5 (BSD; requires Python >=3.12) (V version):
  - Triangular: `rng.triangular(left, mode, right, size)`.
  - PERT (modified beta, lambda=4): alpha = 1 + 4*(m-a)/(b-a), beta = 1 + 4*(b-m)/(b-a); sample `a + (b-a) * rng.beta(alpha, beta, size)`. (b==a degenerate -> constant.)
  - Lognormal lead times: fit mu, sigma from P50 and P90: `mu = ln(P50)`, `sigma = (ln(P90) - ln(P50)) / 1.2816` (z_{0.9}=1.2816); `rng.lognormal(mu, sigma, size)`. Right-skewed, no negative durations; good for vendor/procurement lead times with a fat tail.
  - Use `np.random.default_rng(seed)` and persist the seed in the run event so risk results are reproducible and cacheable by input hash.
  - Vectorise: sample an array shape (N_sims, N_tasks), then do the forward pass in topological order over the whole N axis at once (early_finish[t] = max(early_finish[preds]) + duration[t]); 10k-100k sims run in seconds. Compute P10/P50/P80/P90 finish, probability of meeting a date, and criticality index (fraction of sims in which a task is on the longest path) + sensitivity (Spearman correlation of task duration with project finish via scipy 1.18.1 `scipy.stats.spearmanr`, V version).
  - Caveat: independence assumption understates variance; add a shared "common-cause" multiplier or correlated sampling (Gaussian copula) if the demo claims realism. [Inferred]
- Critical path with networkx 3.7 (BSD-3; Python >=3.12) (V version): build `DiGraph` with edge for each predecessor; `nx.dag_longest_path(G, weight=...)` works with edge weights only (put task duration on the edge from node, or split-node trick: node-in -> node-out with weight=duration); `nx.dag_longest_path_length`; `nx.topological_sort`; `nx.is_directed_acyclic_graph` to catch P6 logic loops. Compute total float via forward + backward pass yourself for per-task slack (networkx has no CPM helper). Lag and non-FS relationship types (SS/FF/SF) need extra handling beyond plain longest-path.
- P6 XER parsing (version V from PyPI):
  - **xerparser 0.13.9 (2025-11-19), license GPL-3.0-only**, Python >=3.11. GOTCHA: GPL-3 is strongly copyleft; importing it into a proprietary/closed app has distribution implications. Fine for a hackathon prototype; flag it.
  - **PyP6Xer 2.0 (2026-10-30), license LGPL-2.1-or-later**, Python >=3.8. Friendlier license for linking.
  - Fallback: XER is a tab-delimited text format with `%T` (table), `%F` (field names), `%R` (row), `%E` (end) markers; a ~60-line custom parser of TASK, TASKPRED, PROJECT, CALENDAR, RSRC tables is feasible and license-free (CP1252 encoding by default) [Inferred]. Recommended given the license concerns and 7-day horizon: use PyP6Xer or your own parser, and cross-check against xerparser in a test only.
  - I did not verify either library's API this session (xerparser GitHub URL I guessed returned 404) - spike before committing.

---------------------------------------------------------------------
## Gotchas
1. PyMuPDF is AGPL-3.0 (or paid commercial); xerparser is GPL-3.0-only. Decide early; keep both behind adapter interfaces.
2. Claude Citations + structured outputs in one request = HTTP 400. Two-stage pipeline or own-block citation scheme required.
3. Claude PDF citations are page-level (sentence-chunked), no bboxes: coordinates must come from your own parser and a text-match back-step.
4. Citation indexing conventions differ: pages 1-indexed exclusive end; chars/blocks 0-indexed exclusive end; docling bboxes may be bottom-left origin; pdfplumber top-left; Textract normalized 0-1.
5. LangGraph default durability is `"async"`; for kill -9 safety use `"sync"`. Node re-runs from the top on resume: side effects before `interrupt()` must be idempotent. Nothing wakes a paused graph - you build the poller.
6. DBOS: SQLite not recommended for production; uncaught exceptions are not auto-recovered; steps are at-least-once (not exactly-once); enterprise-only features (e.g., version auto-upgrade, per snippet - unverified).
7. Docling first run downloads models; pre-warm the cache offline before the demo.
8. numpy 2.5.5 and networkx 3.7 need Python >=3.12; prefect needs <3.16; hatchet <4.
9. `llama-parse` package last released 2026-02 (likely superseded by `llama-cloud-services`/new API); azure-ai-documentintelligence last release 2025-03.
10. Items marked [Inferred] or UNVERIFIED (notably Restate/Inngest license details, Pydantic AI integration class names, Temporal/Hatchet/Inngest semantics, Docling provenance field names, Camelot/Unstructured accuracy claims) were not verified from primary sources this session.

## Sources
- PyPI JSON API per package: https://pypi.org/pypi/<package>/json (temporalio, dbos, restate-sdk, inngest, hatchet-sdk, prefect, langgraph, langgraph-checkpoint-sqlite, langgraph-checkpoint-postgres, pydantic-ai, pymupdf, pymupdf4llm, pdfplumber, camelot-py, docling, unstructured, llama-parse, llama-cloud-services, azure-ai-documentintelligence, boto3, reducto, anthropic, ocrmypdf, pytesseract, openpyxl, reportlab, weasyprint, fpdf2, numpy, networkx, xerparser, PyP6Xer, scipy, pypdfium2, pikepdf)
- https://docs.dbos.dev/python/tutorials/workflow-tutorial
- https://github.com/dbos-inc/dbos-transact-py ; https://www.mintlify.com/dbos-inc/dbos-transact-py/installation (third-party mirror)
- https://docs.langchain.com/oss/python/langgraph/persistence ; https://docs.langchain.com/oss/python/langgraph/interrupts.md ; https://reference.langchain.com/python/langgraph/types/Durability
- https://github.com/restatedev/restate ; https://github.com/hatchet-dev/hatchet ; https://www.inngest.com/docs/self-hosting.md
- https://docling-project.github.io/docling/concepts/docling_document/
- https://platform.claude.com/docs/en/build-with-claude/citations ; /structured-outputs ; /pdf-support
