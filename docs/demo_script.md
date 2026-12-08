# Demo script (5:00 maximum)

This script follows blueprint section 14.1. It was first checked against a live run of `scripts/demo.py --fresh --manual-rev-b --ui dev` on `main` (2026-11-24, Windows 11, Tesseract 5.4, deterministic replay, no API key) and then updated for Round 1 (dispatch gate, escalation tickets, three-figure award packet, simulated clock). The Round 1 figures below are asserted by the tests named in the evidence table; the on-screen details (node counts, exact legend text) of the post-Round-1 demo have not been re-recorded, so check them on your take before you narrate them. The planned running time is 4:55. No take has been timed yet; if you run long, cut narration from the 1:05 and 2:45 beats first.

Scripted versus human: the demo driver acknowledges plan, escalation and (with `--finish`) award tickets under a script identity (`script:alpha-reviewer`). Say "scripted approval" on camera when it applies. A click in the HITL inbox is the only human approval in the take (`evals/test_r1_containment.py::test_script_approvals_are_labelled_script_and_people_stay_human`).

Abbreviations: RFQ is request for quotation, PO is purchase order, ERP is enterprise resource planning system, HITL is human in the loop, P80 is the 80th percentile delivery date, and kAIC is kilo-amperes interrupting capacity.

## What the runner does before the first frame

`make demo` (or `uv run --all-packages python scripts/demo.py --manual-rev-b`) does all of this before it prints the Tern URL, in roughly 70 s (one recorded run, 72.5 s, see `PROGRESS.md` issue #16):

- starts 9 MCP servers, amberd on 8700 and the demo-control service on 8710, then Tern (the web app, formerly Mission Control) on 5173;
- creates Job #1 (procurement) and approves its plan ticket as `script:alpha-reviewer` (scripted);
- sends the four RFQs through the dispatch gate (4 COMMITTED rows in the ledger, each from a single-use receipt) and ingests every vendor reply, including the V-C scan through OCR;
- acknowledges the escalation tickets (V-A $54,000 arithmetic discrepancy, V-B critical non-compliance, V-B evidence conflict) as `script:alpha-reviewer`;
- creates and finishes Job #2 (late-submittal chase);
- with `--manual-rev-b`, stops with Job #1 at `WAITING_HUMAN` on the V-C award ticket and Rev B not yet injected.

So the recording opens on a job whose mail has already arrived. Do not narrate the RFQ send or the vendor replies as if they happen on camera. Show them as history in the ledger and timeline.

## Screen layout

| Region | Content |
|---|---|
| Left two thirds | Tern at `http://127.0.0.1:5173`. Pages: Ask Tern, Inbox, Jobs, Activity. Job tabs: Overview, Workflow (the DAG), Evidence (citations and verified reports), Decisions (approval tickets), and a `···` menu with Execution plan, Activity timeline, Action history (the ledger), Costs & usage (economics), Search evidence and Completion & export. The Demo controls button is in the app. The beat tables below use the older tab names Live DAG, Citations, HITL inbox, Economics and Ledger & timeline; read them as Workflow, Evidence, Decisions, Costs & usage and Action history. |
| Right third | Terminal in the repo root running the runner, font size 16 or larger |

Use 1920x1080, browser zoom 100%, notifications off. Below about 1000 px wide the Demo controls popover is clipped at the left edge, so keep the browser wide.

## Pre-flight checklist

Run this 15 minutes before recording.

- [ ] `uv run --all-packages python .claude/skills/verify-amber/scripts/doctor.py` prints `DOCTOR: OK`. It checks load, Tesseract on PATH, stray processes, a clean tree and line-ending drift. A shell opened before Tesseract was installed does not have it on PATH: open a new shell.
- [ ] Ports 8700, 8710 and 5173 are free. On Windows, `Get-NetTCPConnection -LocalPort 8700,8710,5173 -ErrorAction SilentlyContinue` prints nothing. On macOS or Linux, `lsof -nP -iTCP:8700 -iTCP:8710 -iTCP:5173 -sTCP:LISTEN` prints nothing.
- [ ] Nothing heavy is running. The V-C OCR step times out when the CPU is busy. Do not run the test suite during a take.
- [ ] No API key is exported. Leave `ANTHROPIC_API_KEY` and `GROQ_API_KEY` unset, so the Economics panel shows ESTIMATE.
- [ ] Start the runner with `--fresh --manual-rev-b`, wait for `Ctrl+C to stop.`, open the printed Tern URL and confirm the header reads `WAITING_HUMAN` and `Live`.
- [ ] Recorder: microphone on, system audio off, 30 fps. Keep one spare take.

## Script

Times are cumulative from the first frame. Narration is written for about 150 words per minute.

| Time | Screen action | Narration |
|---|---|---|
| 0:00 to 0:12 | Title card: "Amber Computer: durable, long-horizon procurement". Cut to Tern on the Workflow tab, terminal visible. | "Long-lead procurement runs for weeks across email, PDFs, an ERP and a schedule. Amber Computer does that work, survives crashes and shows its sources." |
| 0:12 to 0:25 | Point at the terminal: the runner's list of 9 MCP servers, amberd, the two job ids. | "One command started the engine, nine specialist and connector servers, and a job that already has its vendor replies in." |
| 0:25 to 0:45 | Live DAG: one node waiting on the award ticket, the rest succeeded. Open HITL inbox: the plan ticket shows APPROVED by `script:alpha-reviewer`, and three `Escalation:` tickets acknowledged by the same scripted identity. | "The demo picks a shipped procurement template and seeds its parameters. Nothing left the building without an approved ticket, and these approvals are scripted. The agent also escalated three concerns before it would propose an award." |
| 0:45 to 1:05 | Ledger & timeline: four `email.send_email` rows, all COMMITTED. Scroll the timeline past `SIDE_EFFECT_PREPARED` and `SIDE_EFFECT_COMMITTED`. | "Each RFQ needed a single-use receipt from an approved ticket bound to the exact packet shown, then went through an idempotency ledger: recorded before the send, committed after it. A plan without an approval sends no mail and writes no ledger rows." |
| 1:05 to 1:25 | Demo controls, Simulate crash. The popover shows `returncode 9`; the header badge turns Offline within about 3 s. | "Now a hard kill of the engine. No handler runs, no cleanup happens." |
| 1:25 to 1:45 | Demo controls, Resume. The badge returns to Live in about 8 s. Ledger still shows 4 rows. | "On restart the engine reconciles the ledger before it does anything. Still four emails, zero duplicates." |
| 1:45 to 2:20 | Citations, Verified report: Bid tab. Point at the amber banner `ARITHMETIC_DELTA: vendor V-A printed total differs from its line-item sum by 54000`. Click a V-A citation; the viewer opens the page with the box drawn. | "The lowest printed bid is not the cheapest. V-A's printed total is fifty-four thousand dollars off its own line items, and its exclusions sit in footnotes. Every number opens its source with the box drawn on the page." |
| 2:20 to 2:45 | Verified report: Compliance matrix (47 citations). Open the R-02 row for V-B: spec 100 kA against the vendor's 65 kAIC data. | "The spec asks for 100 kA. V-B's data sheet says 65. The compliance matrix records it with both citations, and the recommendation keeps V-B Rev A out." |
| 2:45 to 3:00 | HITL inbox: the open award ticket "Approve V-C Rev A", USD 1,329,000. Sandbox demo → Add Revision B. | "The award ticket for V-C is open. While it waits, V-B sends Revision B." |
| 3:00 to 3:25 | Ledger & timeline: five `NODE_INVALIDATED` events (quote:V-B, level_bids, schedule_risk:V-B, recommend, hitl_award), then the re-run. Switch to Live DAG: back to 25 succeeded, 1 waiting, 1 pending. | "It re-ran only what depended on the revision: five nodes. The rest stayed as they were (21 reused in the recorded run)." |
| 3:25 to 3:45 | HITL inbox: the V-C ticket now reads SUPERSEDED · STALE. Click "Approve anyway". The banner reads `STALE_NONCE: refused by the engine`. The new ticket reads "Approve V-B Rev B" and shows three figures: vendor price $1,294,350, owner adders $24,000, leveled total $1,318,350. The V-A discrepancy escalation re-opens before it. | "An approval of the old ticket is refused. The recommendation moves to V-B Rev B: a vendor price of $1,294,350 plus $24,000 of owner adders is a leveled $1,318,350, against $1,329,000 for V-C. The verdicts list all four vendors; V-D is excluded as a no-bid." |
| 3:45 to 4:05 | Live DAG: click `schedule_risk:V-A`. In the drawer point at the P80 date and the negative float against the need date. Tern has no fan chart. | "V-A would be cheaper still, but its 80th percentile delivery lands after the need date, so it is not recommended. For V-B the forecast at the January 11 award date is earlier than the one against the March 15 order-by date, which is shown as a sensitivity only (observed 2027-11-01 versus 2028-01-03)." |
| 4:05 to 4:20 | HITL inbox: Approve the V-B Rev B ticket (this click is a person, not the script). Header turns SUCCEEDED. Live DAG: click `po_draft`; the drawer shows `"status": "DRAFT"` and `amount_usd` 1294350 with terms. Citations: Award packet reads `final · 0 unverified claims`, 9 award citations. | "The award is a human decision. The agent drafts a purchase order at the vendor's quoted price, $1,294,350, and a packet with zero unverified claims. A person issues it in the ERP." |
| 4:20 to 4:35 | Economics tab: the ESTIMATE badge. Terminal or slide: `317 passed, 5 deselected` from the release gate. | "These costs are an ESTIMATE, not a measurement. The live cost run is inconclusive: the free Groq tier caps requests at 8,000 tokens per minute and our quote requests are about 17,000. This is the evidence we do have." |
| 4:35 to 4:42 | Demo controls: `POST http://127.0.0.1:8710/demo/advance` with `{"days": 3}`, then open `http://127.0.0.1:8710/demo/proof.md?job=<id>` (bearer token as printed). | "Work that takes days: the engine clock moves three days and the proof export lists what was sent, approved and handed off. In this demo every quote already arrived, so no reminder fires here. The day-3 reminder and day-5 escalation are proven in a scenario test, with a late revision, an ERP outage, a kill, and one PO at the end." |
| 4:42 to 4:48 | Job switcher: "Job #2 · Chase late submittals · SUCCEEDED". Ledger & timeline. | "Same engine, a different job: chase every late submittal. Five emails, none duplicated, none to anyone with nothing overdue." |
| 4:48 to 4:55 | End card with the repo URL and `make demo`. | "The README has the setup, the run command and the eval commands. Thank you." |

Timing check: the running time of the final take has not been measured. The team times it during the recording rehearsal.

## Evidence for each beat

| Beat | Observed in the live run | Also proven by |
|---|---|---|
| 0:12 runner | 9 servers, amberd, Job #1 at the award ticket, Job #2 SUCCEEDED | `docs/demo_transcript.txt` |
| 0:45 ledger | 4 COMMITTED `email.send_email` rows | `evals/test_t01_kill9_resume.py` |
| 1:05 crash/resume | `{"killed_pid": …, "returncode": 9}`; badge Offline after 2.5 s, Live 8 s after Resume; 4 rows after two crashes | `evals/test_t01_kill9_resume.py` |
| 1:45 V-A delta | Bid tab banner `ARITHMETIC_DELTA … 54000` | `packages/amber_harness/src/amber_harness/reports.py` |
| 2:20 R-02 | Compliance matrix, 47 citations, 100 kA spec text | `evals/test_t06_compliance_oracle.py` |
| 3:00 Rev B | 5 `NODE_INVALIDATED`, old ticket SUPERSEDED, new ticket opened | `evals/test_t03_rev_b_invalidation.py` |
| 3:25 stale approve | `STALE_NONCE: refused by the engine` | `evals/test_wave2_procurement_e2e.py` |
| 3:45 P80 | `schedule_risk:V-A` drawer shows a P80 after the need date (negative float; no test asserts the specific date, so none is claimed); V-B order-by P80 later than award-date P80 | `evals/test_t09_schedule_forecast.py` (P80 equals the oracle), `evals/test_r1_dates_award.py` (order-by P80 later). Observed V-B dates 2027-11-01 and 2028-01-03: `decisions.tsv`, issue-24-dates row |
| 4:05 award | Job SUCCEEDED, `po_draft` status DRAFT with `amount_usd=1294350`, award packet 0 unverified claims; 9 award citations (observed on the merged tree, not asserted by a test) | `evals/test_w3_planner_steer_report.py`, `evals/test_r1_dates_award.py` |
| 4:35 days | `/demo/advance` moves the engine clock; `/demo/proof.md?job=` serves the proof export (no reminder in the default demo) | `evals/test_r1_days_scenario.py::test_days_scenario_reminder_escalation_rev_b_outage_kill9_restart` (day 3: 1 approved reminder; day 5: 1 escalation; restart: SUCCEEDED, `COMPLETED_WITH_HANDOFF`, 1 PO, 0 repeated logical sends) |
| 4:42 Job #2 | Job #2 SUCCEEDED | `evals/test_job2_late_submittals_e2e.py` (5 emails, 5 distinct keys) |
| 0:25 escalations | 3 `Escalation:` tickets before the provisional award; the V-A discrepancy again before "Approve V-B Rev B" | `evals/test_wave2_procurement_e2e.py` (R-22 block) |
| 0:45 gate | ungated plan: 0 mail, 0 ledger rows | `evals/test_r1_dispatch_gate.py::test_a_plan_with_an_email_send_and_no_approval_is_refused_with_no_mail_and_no_ledger_rows` |

What the demo does not show, so do not narrate it: a reminder or escalation firing in the default run (all quotes arrive before the deadline), an "any job" planner (only the shipped templates plan; an unknown goal opens one capability-gap ticket, `evals/test_r1_intake.py`), a measured model cost (the default run makes 0 paid model calls; live cost is INCONCLUSIVE), a 503 retry (no T-11 eval exists), a `compliance:*` DAG node (compliance runs inside the quote branch), a "STALE" pulse you can point at (the re-run converges in seconds), a fan chart, or a requote ticket for V-B.

## Recovery plan if a beat fails live

Keep recording. Restart the take only if the failure happens in the first 60 seconds.

| Failure | Action |
|---|---|
| The runner does not start, or a port is taken | Stop, run the port check, rerun with `--fresh`. |
| Tern shows Offline and no job | Wait 10 s: the page picks the job up once amberd answers. Otherwise reload. |
| Simulate crash or Resume does nothing | Run `uv run --all-packages python -m pytest -q evals/test_t01_kill9_resume.py` off camera and play the output under the same narration. |
| The OCR step times out during the runner | Confirm Tesseract is on PATH and the CPU is idle, then rerun with `--fresh`. |
| Add Revision B does nothing | `POST http://127.0.0.1:8710/demo/inject-rev-b` with the bearer token (start the runner with `--token` so you know it; the log masks it). |
| Citation viewer shows a blank page | Click the next citation. A scanned page has no text layer, and the viewer says so. |
| Economics panel shows MEASURED | Do not say "measured". T-17 is INCONCLUSIVE. Say ESTIMATE. |
