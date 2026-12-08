## Inspiration

Most AI agent demos are a ten-second magic trick. You type a prompt, a spinner turns for a bit, and the answer comes back in the same HTTP request.

Construction procurement doesn't work that way.

We picked Track 01: buying one 480V main switchgear package (`SWG-480V-DC02`, UL 1558, $1.45M budget cap, order has to go in by 2027-03-15). Writing a polite RFQ email turned out to be the easy part. The hard part is the three weeks after you send it.

Vendors reply days apart, in PDFs, Excel workbooks and quick cover emails that don't match each other. One vendor's printed grand total is $54,000 off from the sum of its own line items. Another writes "per plans and specs" in the email, while cell `Clarifications!B4` of their spreadsheet offers 65 kAIC against a spec that requires 100 kA. Right before you award, someone sends a Revision B quote. And if your agent crashes, restarts or retries blindly at any point in those weeks, the damage isn't just a bad chat reply. Real suppliers can get duplicate RFQs, or a million-dollar purchase order can get committed twice.

We kept asking ourselves one question. Say **Amber** is the AI assistant a project manager talks to every day. What happens when a job runs for weeks, survives process restarts and touches real money? Amber shouldn't be nursing a fragile retry loop in memory. It needs a dependable crew it can call over standard MCP and hand the heavy lifting to.

We called that crew **Tern**, after the Arctic tern, a seabird that flies thousands of miles over several weeks without losing its way.

---

## What it does

**Tern** is a durable MCP harness for specialist AI agents, built for construction procurement jobs that run for weeks.

Amber, or any standard MCP client, sends Tern one procurement goal in plain English through our inbound MCP server. It exposes 9 tools: `create_procurement_job`, `get_job_state`, `steer_job`, `resolve_hitl_approval`, `cancel_job`, `submit_external_event`, `get_verified_report`, `replay_audit_trace` and `list_capabilities`. Tern handles the rest of the job from there:

- **It plans a typed execution DAG and saves it** to a single-owner SQLite WAL event store, so state survives a `kill -9` or a server reboot.
- **It hands work to four specialist MCP servers.** One parses documents (pdfplumber, pypdfium2, openpyxl, Tesseract OCR), one levels bids, one checks spec compliance and one runs seeded Monte Carlo schedule risk. Every dollar and date calculation runs in plain Python, never in an LLM.
- **Every number has a citation.** It points to the exact file, page and bounding box, or to a spreadsheet cell or email span, so a PM can click a figure and see where it came from.
- **Revisions only redo what they affect.** When Tarnhollow Power Systems sends Revision B, Tern invalidates only the steps whose inputs changed. It rejects approvals from before the revision (`STALE_NONCE`) and leaves completed sends and unrelated branches alone.
- **Nothing goes out twice.** Every external side effect needs a single-use approval receipt and an entry in an idempotency ledger, so emails, ERP writes and vault writes happen at most once. Tern prepares a `DRAFT` PO ($1,294,350). It never issues a final one by itself.
- **People can stay in control without babysitting it.** Amber can run Tern over MCP on its own. A PM can also open **Mission Control**, read a plain-English **Activity** summary across 6 saved phases, or talk to it hands-free by voice. Saying "confirm" out loud will never approve spending. There's also a real one-tap **Stop** that cancels in-flight work immediately and reports `CANCELLED` + `KILLED_BY_USER` back to Amber.

---

## How we built it

Tern is a Python workspace monorepo (Python 3.12 or 3.13, managed with `uv`) plus a React 19 / TypeScript / Vite frontend in `apps/mission_control`. Everything talks through the official `mcp==2.3.0` SDK over Streamable HTTP and stdio. We wrote the contracts as frozen JSON Schemas and generated Pydantic models from them. That covers the harness, its 9 inbound tools and a registry of 61 tools on 12 entries (amberd's 9 inbound tools plus 52 tools on 11 MCP servers: email, ERP, Gmail, doc-parser, vault, schedule, notify and others). The demo starts 9 of those servers. Gmail, Outlook, Slack, Jira, Linear, Procore and SAP connectors are verified only against local mock servers and sandbox systems of record. No live Gmail, Jira, Linear or other external endpoint is exercised in tests or in the demo, and no production Procore or SAP adapter exists.

Three small pieces of math keep the system honest.

### 1. Deterministic bid leveling and catching arithmetic errors

LLMs are good at reading messy vendor wording. We don't trust them with $1.45M of arithmetic. So in `mcp-bid-leveler`, the model only pulls out structured line items and scope flags. Python then computes each vendor $v$'s leveled total $L(v)$ and arithmetic discrepancy $\Delta_{\text{arith}}(v)$:

$$L(v) = \sum_{i \in \mathcal{I}_v} c_i + \sum_{s \in \mathcal{S}_{\text{req}} :\, \sigma_v(s) \in \{\text{EXCLUDED},\, \text{MISSING}\}} A(s), \qquad \Delta_{\text{arith}}(v) = \sum_{i \in \mathcal{I}_v} c_i - P_v$$

$c_i$ are the parsed line items. $A(s)$ is the owner allowance added for any required scope item $s \in \mathcal{S}_{\text{req}}$ that the vendor excluded or left out. $P_v$ is the vendor's printed total. If a scope status $\sigma_v(s)$ is `AMBIGUOUS`, or an allowance $A(s)$ is missing, Tern won't guess. It marks the bid `INCOMPLETE`. When $\Delta_{\text{arith}}(v) \neq 0$, Tern raises `VENDOR_ARITHMETIC_DISCREPANCY` and levels on the actual line-item sum. Vendor V-A is the example in our fixture: its lines add up to $1,182,400 but it printed $1,128,400, a $54,000 gap.

### 2. Side effects that happen at most once

Every outbound email, ERP write and vault change goes through a two-phase ledger in SQLite WAL (`PREPARED` → `IN_FLIGHT` → `COMMITTED` or `UNKNOWN_OUTCOME`). Each entry is keyed by a canonical hash of the exact request:

$$k = H\!\left(\text{job\_id} \parallel \text{node\_id} \parallel \text{action} \parallel \operatorname{canon}(\text{args})\right), \qquad h_{\text{req}} = H\!\left(\operatorname{canon}(\text{connector}, \text{action}, \text{args}, \text{mode})\right)$$

A connector can only fire after the dispatch gate claims a single-use human approval receipt. The receipt is bound to $(h_{\text{req}}, \text{evidence\_revision}, \text{expires\_at})$, and the claim happens in the same SQLite transaction that writes `PREPARED`, with a unique constraint on `consumed_idem_key`. The process might get `SIGKILL`ed mid-send, restart, or get cancelled a microsecond too early. In every case the ledger guarantees:

$$\operatorname{Sends}(k) \le 1$$

If a remote provider times out with a 504 after dispatch, Tern doesn't retry blindly. It moves to `UNKNOWN_OUTCOME` and gives an operator a reconciliation flow to check whether the message actually went out.

### 3. Re-running only what Revision B touches

When a revised quote lands mid-job, starting over would waste work and could disturb approvals that are already done. Instead, every DAG node records its read set $\operatorname{reads}(n)$ as `(key, kind)` artifact pairs. Let $\Delta_{\text{changed}}$ be the set of changed artifacts. The directly affected nodes are $\mathcal{S} = \{n : \exists (k,\kappa) \in \Delta_{\text{changed}},\, (k,\kappa) \in \operatorname{reads}(n)\}$. From the dependency graph, Tern computes the satisfied closure $\mathcal{C}$ and the stale/pending subgraph $\mathcal{A}$:

$$\mathcal{C} = \big(\{\text{req}\} \cup \operatorname{desc}(\text{req}) \cup \operatorname{parents}_{\text{hitl}}(\text{req})\big) \setminus \mathcal{P}_{\text{quorum}}, \qquad \mathcal{A} = \big(\mathcal{S} \cup \operatorname{desc}(\mathcal{S})\big) \setminus (\mathcal{C} \cup \mathcal{P}_{\text{quorum}})$$

Protected quorum waits $\mathcal{P}_{\text{quorum}}$ are left as they are. Unaffected branches aren't touched. Only $\mathcal{A}$ runs again.

### The human side and voice

On the frontend we used React 19 with `@xyflow/react` for the graph and `pdfjs-dist` so you can click a number and land on its box in the PDF. The voice orb (`VoiceBead.tsx`) is a custom WebGL fragment shader, with reduced-motion and CSS fallbacks. Speech input runs on local `faster-whisper`, or Groq / xAI transcription. Output streams from ElevenLabs Flash v2.5 (`eleven_flash_v2_5`). If that's unavailable it falls back to macOS `say` or `kokoro-onnx`, and then to the browser's `speechSynthesis`.

---

## Challenges we ran into

Going back through our 44 GitHub issues and about 372 commits as of 2026-12-08, nearly every real step forward started with a bug that humbled us.

1. **Green unit tests, broken on real documents (#8).** Every specialist passed its unit tests against hand-built `ParsedDocument` dicts. Then we ran the first cross-server probe on real rendered PDFs and Excel files, and everything fell over. `VB_pricing.xlsx` counted every line item twice (once as a table row, once as loose cell blocks). Compliance raised false `CRITICAL` alerts. `level_bids` excluded all three vendors and returned an empty bid tab. After that day we stopped trusting mock-heavy unit tests.
2. **A dry-run cancel that sent real emails, and a PO at the wrong price (#21, #22).** Our first cross-model adversarial audit found two bad ones back to back. Cancelling a `dry_run` RFQ job ran retraction compensation with `mode="COMMIT"` hardcoded, which sent two emails that never hit the ledger. Separately, the draft PO used the leveled comparison total ($1,318,350, which includes a $24,000 owner-side allowance) instead of the vendor's actual quote ($1,294,350). On top of that, approval tickets were hashing `"{}"` instead of the real canonical packet.
3. **A sign bug that turned a discount into a surcharge (#5, #31).** Early LLM extraction tried to read "Total $500,700" as line item 3. A sneakier one: our `parse_money` helper ignored signs, so accounting credits like `($12,000)` and `-$12,000` came out as +$12,000, and `$4,500.25` came out as `None`. In the same audit (#31) we found that a `status_only` vendor email could mark `await_quotes` as satisfied with zero quotes on file.
4. **Microsecond races between `cancel_job`, `kill -9` and outbound mail (#25, #31).** The idempotency ledger wasn't enough by itself. A `cancel_job` that committed in the tiny gap between receipt verification and `connector.act` could still let an email through. An expired receipt on a `PREPARED` row could also authorize a first send if a lookup missed during crash recovery. Adding explicit `IN_FLIGHT` transitions and re-checking receipts right at the gate closed those gaps. Later we added a real user-facing `POST /api/jobs/{id}/kill` handler.
5. **Voice UX traps, and stopping the assistant from bluffing.** Hands-free voice brought a funny but nasty pointer bug. Clicking Cancel/Edit unmounted the button right under the cursor, which left a hover latch stuck and froze the next spoken turn. The bigger job was two hard safety rules on the server. A spoken "confirm" can never approve spending; only a typed or tapped action tied to the exact staged packet can. And a claim guard checks the evidence, so the assistant can't say an email or PO went out unless SQLite has a saved receipt for it.
6. **Scrapping our own UI in the final sprint (#56).** The first Mission Control worked, but it looked like an engineer's debug console: lots of tabs, lots of jargon, nothing calm about it. We took the criticism, threw the layout away and rebuilt it around three things. A plain-English **Activity** view. A clean review brief with quotes side by side and clickable evidence excerpts. And a focused space for chat and voice.

---

## Accomplishments that we're proud of

Every number here comes from our synthetic Project Alpha DC02 fixture and is checked by our committed eval gates.

- **The math is right, and it catches the hidden problems.** Tern caught Vendor V-A's $54,000 printed-total error. It leveled all 3 bids to within $1 of the oracle: $1,318,350 leveled for Tarnhollow Rev B, a $1,294,350 draft PO, and 0 unapproved PO commits. It also flagged Vendor V-B Rev A's 65 kAIC vs. 100 kA critical spec failure, plus the contradiction between that vendor's email and spreadsheet.
- **Zero duplicate sends under a real `SIGKILL`.** Gate T-01 kills the worker with `kill -9` mid-send at different points in the ledger. It passes 10/10 runs with exactly 1 send per vendor. Our simulated multi-day scenario, with an outage and a `kill -9`, finishes with 0 repeated logical sends.
- **Revision B re-runs only what it should.** Gate T-03 matches the oracle exactly: 8 steps re-run, 3 satisfied, 3 pending, 20 untouched. Approvals from before the revision get rejected with `STALE_NONCE` (409).
- **Non-live test gate: 1058 passed, 8 deselected in 425 s (`uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider -q`, one run on 2026-12-08, Mac mini, macOS).** Also 44 issues tracked (32 closed), 15 merged PRs, and 61 registered tools on 12 registry entries (the demo starts 9 servers). Those include RBAC, Gmail quarantine, backup/restore, `UNKNOWN_OUTCOME` reconciliation and PO lifecycle support.
- **Fast voice and an instant Stop.** 11/11 checks in `scripts/verify_voice_session.py` pass. First audio byte from live ElevenLabs Flash v2.5 (`eleven_flash_v2_5`) was 248–310 ms over 5 requests (3 from `scripts/voice_sim.py`, 2 from `scripts/verify_talkback.py`), on a local Mac with `AMBER_VOICE_SIMULATE=1` (source: `docs/deck/assets/screens/integrated/E2E_REPORT.md`). Tap-to-stop was 37 ms in a single run. That report rates voice talkback PARTIAL: `verify_talkback.py` passed 16/17 checks with STT configured, with one known console error (duplicate React suggestion chip keys), and its first run found the speaking pill disabled when STT is not configured. Spoken PO approvals: 0. The one-tap Stop receipt is built from SQLite receipts, not written by an LLM.
- **Replay that's cheap and doesn't overclaim.** The default deterministic replay runs both demo jobs end to end in roughly 70 s (one recorded run of 72.5 s, `scripts/demo.py --fresh --no-hold --ui none`, `PROGRESS.md` issue #16) at $0.00 with 0 paid model calls. We haven't done a live billing sweep with production keys, so live measured cost per run is `INCONCLUSIVE`. The only live figure is an ESTIMATE of about $1.09 per flagship run, from `kaya-track01-blueprint/tools/estimate_cost.py` at the list prices in `config/pricing.yaml` (`anthropic-2026-11-03`). It is not measured.

---

## Models and cost per run

- **Models named in code:** `claude-sonnet-5-5` (specialist LLM router default), `gpt-6.1-terra` (Ask Tern via the Codex CLI), `gpt-5.4-mini` (OpenAI provider standard), `claude-opus-5-5` and `gpt-5.4` (Ask Tern Unrestricted mode only), `openai/gpt-oss-120b` (Groq, test-only), local faster-whisper `tiny.en` for speech-to-text, and ElevenLabs Flash v2.5 for talkback. `claude-haiku-5-5` is priced for the estimate but not routed in code. The full table with where each is configured is in the README.
- **Cost per run:** replay is $0.00 (0 paid model calls, `scripts/demo.py`). Live is an ESTIMATE of about $1.09 per flagship run (`python3 kaya-track01-blueprint/tools/estimate_cost.py`, list prices in `config/pricing.yaml`), not measured. Live measured cost is `INCONCLUSIVE`; no production-key run is recorded.
- **Lead times:** Fixture lead times (28 to 38 weeks after approved submittals) are synthetic. Our planning band of roughly 30 to 80 weeks for UL 1558 low-voltage switchgear is an assumption, not a cited public statistic.

---

## What we learned

- **A green unit test that only sees clean mocks doesn't tell you much.** Real procurement documents fight back: merged spreadsheet cells, negatives in parentheses, cover emails that contradict the attachment, OCR quirks. Our most useful debugging hour was always the first time we ran real files end to end.
- **Keep LLMs away from arithmetic and state changes.** Models do the extraction and the plain-English explanations. Python does the sums, dates, receipt checks, DAG invalidation and Stop receipts. That split turned an unpredictable agent into something you can audit.
- **A retry loop isn't durability.** Retrying a side effect without an idempotency ledger and an explicit `UNKNOWN_OUTCOME` state doesn't make an agent resilient. It makes it dangerous.
- **Good enterprise UI is mostly deleting things.** It clicked once we stopped showing every internal node. Now the screen shows one sentence ("Waiting on you: approve the award to Cobalt Switchgear Co.") and two buttons: *Review and decide* and *Stop*.

---

## What's next for Tern

- **A held-out eval suite.** Go past the single Project Alpha DC02 fixture to more equipment packages (transformers, chillers, generators, addenda in other currencies), so we can measure extraction and leveling accuracy without overfitting to one case.
- **Real cost and latency numbers.** Run a full sweep with production keys on `claude-sonnet-5-5` and `gpt-5.4-mini`, and replace the `INCONCLUSIVE` cost-per-run with real p50/p95 cost per award.
- **Field pilots over Remote MCP.** Build the production Gmail, Procore and SAP adapters (today they are mock servers and sandbox systems of record), then hook Tern's Gmail quarantine and RBAC approval rules up to real preconstruction teams, and keep the same promise: one goal in, a cited packet out, nothing sent twice.

---

*Built by **Team Terner.** (Manya Kaistha & P J Vishal). MCP-compatible, built independently, and not connected to or endorsed by Kaya's Amber / Amber Computer product. We didn't use any Kaya API, SDK or credentials, and all the procurement data is synthetic. All vendors, people, projects, prices and quotes in this demo are fictional. Any resemblance to real companies is coincidental.*
