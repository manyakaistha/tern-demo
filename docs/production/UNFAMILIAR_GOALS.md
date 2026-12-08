# Unfamiliar goals (no job template)

A goal that no shipped job template covers goes to the **adaptive planner by default** whenever a planner model is
configured. It is never a silent failure: with no model, or with a model that cannot produce a valid plan, the job opens
a typed intake ticket and nothing is planned, sent, ordered or recorded.

## Routing

`create_procurement_job` classifies the goal. This is the MCP `amber-computer` tool; REST `POST /api/jobs` calls the
same registered tool, though the connected proof below drives MCP only. If the
job type has no template, the route is chosen in `apps/amberd/src/amberd/server.py` using
`adaptive_planner_routes()` in `packages/amber_harness/src/amber_harness/planner/adaptive.py`.

| `AMBER_ADAPTIVE_PLANNER` | `AMBER_CATALOG_PLANNER` | Planner model (`AMBER_LLM_PROVIDERS`) | Result for a goal with no template |
|---|---|---|---|
| unset | unset | configured | **Adaptive planner (default).** Validated plan, or a typed `CAPABILITY_GAP` / `MISSING_INFO` ticket. |
| unset | unset | not configured | Ticket `Capability gap: no template and no planner model configured for job type '<type>'`. No plan, nothing sent. |
| unset | `1` | any | The #27 catalog planner, because the operator chose it explicitly. |
| `0` (or `false`/`off`/`no`) | any | any | Opt-out. Template-only intake: a capability-gap ticket, or the catalog planner if `AMBER_CATALOG_PLANNER=1`. |
| `1` (or `true`/`on`/`yes`) | any | any | Adaptive planner. With no model, a `CAPABILITY_GAP` ticket (planner outcome `PLANNER_UNAVAILABLE`). |

"Configured" means `AMBER_LLM_PROVIDERS` is set. If the provider has no live access and no recording for the exact request
(for example an `anthropic` provider with no key, reading a replay directory that does not hold the key), the planner
call misses. The job then opens `CAPABILITY_GAP: Amber cannot plan this job safely` with the reason
`no recorded response for request ...`. A missing answer is never fabricated.

Free-text **steering** replans of an existing job still need an explicit `AMBER_ADAPTIVE_PLANNER=1`. A template job is
never re-planned by the model by default.

Production admission (`amberd.production.validate`) does not depend on these flags. A valid production config is
accepted with the default, with the opt-out and with `=1`
(`evals/test_unfamiliar_goal_connected.py::test_production_admission_accepts_the_new_default`).

## Bounds and safety (all deterministic, after the model call)

| Bound | Where |
|---|---|
| At most 60 plan nodes after expansion; fan-out at most 8; loops at most 5 iterations, with optional `until_event` early exit; every wait at most 90 days | `plan_validator.MAX_NODES_ADAPTIVE`, `ir.MAX_FANOUT`, `ir.MAX_LOOP`, `plan_validator.MAX_WAIT_MINUTES` |
| Only read tools from the E3 capability catalog, filtered by enabled servers and the actor's permissions | `capabilities.CapabilityCatalog`, validator V2 |
| Unknown node types, tools, arguments or invented literals are rejected, never repaired | `plan_validator` V1-V3, V8, V11 |
| Every `effect.email` sits behind a `hitl.approval` whose packet shows the real recipients; recipients must exist in the live ERP directory | V4, V7 |
| Authority: RBAC plus project mandates re-checked for every effect (a model never expands its own authority) | V9 `authority.check_plan_authority`, and the mandate gate again at dispatch when `AMBER_IDENTITY_DB` is set |
| Budget guard before every planner call (goal classification, adaptive plan, steering replan), against the job cap, the project budget and the pricing table | `budget_guard.GuardedLLM` wraps the router in `create_procurement_job` and `steering._steer_revision` |
| At most `MAX_PLAN_REVISIONS` (8) applied replans per job; past it, steering refuses before any model call | `adaptive.MAX_PLAN_REVISIONS`, `steering._steer_revision` |
| The planner never runs inside a scheduler wake. A create makes at most 2 model calls (classify and plan); each steering request makes at most 1 | `server.create_procurement_job`, `steering.steer` |

## Reminders that stop on confirmation

`loop.params.until_event` names a local `wait.event` in the loop body. The wait must be an entry node.
Every other body node must follow that wait. For example, this body sends at most two reminders, three days apart:

```json
{
  "id": "reminders",
  "type": "loop",
  "after": ["email_pm"],
  "params": {
    "max_iterations": 2,
    "until_event": "confirmation",
    "body": [
      {"id": "confirmation", "type": "wait.event", "after": [], "params": {
        "where": {"kind": "confirmation"}, "reply_to": "email_pm", "timeout_after": {"days": 3}
      }},
      {"id": "approve", "type": "hitl.approval", "after": ["confirmation"], "params": {
        "title": "Approve reminder {iter}", "question": "Send this reminder to the Superintendent?"
      }},
      {"id": "send", "type": "effect.email", "after": ["approve"], "params": {
        "directory": "parties", "party_roles": ["Superintendent"],
        "subject": "Confirmation pending", "body_text": "Please confirm the decision."
      }}
    ]
  }
}
```

The surrounding plan supplies the `parties` directory read, the approved original `email_pm`, and a final `complete.check`.
A timeout advances to the reminder approval. A matching event skips the remaining loop nodes and later iterations.
Confirmation also stops the loop after a timeout while an approval is open or approved but undispatched.
An open approval is superseded, so its old decision nonce cannot release a reminder.
The stop state and event match survive restart. A send already prepared for dispatch retains its actual delivery and reconciliation outcome.

`reply_to` correlates confirmation with the original email's message ID in every iteration.
The event predicate uses the same job-scoped fields as `wait.event`. The event source must supply those fields.
Without `until_event`, a loop runs every iteration, even if a `wait.event` receives its event.
`wait.timer` alone cannot express "only if no confirmation arrives."

## Connected proof (replay, no model key)

```bash
uv run --all-packages pytest -q evals/test_unfamiliar_goal_connected.py
```

`test_connected_unfamiliar_goal_plans_parks_and_sends_only_after_approval` runs the whole path for real:

- It starts `python -m amberd.cli serve` and four MCP server subprocesses (`mcp-erp`, `mcp-email`, `mcp-schedule`,
  `mcp-vendor-intel`) on ports 19700-19799.
- It submits held-out goal A (`evals/held_out/scenarios.py`) through MCP `create_procurement_job`, with no overrides
  and no planner flag.
- The daemon's provider is `anthropic` in replay-only mode, with no key in any process.
  `held_out.harness.stage_frozen_replay` verifies the frozen manifest and copies the unchanged answers to a temporary
  replay directory under current request keys. Prompt changes do not rewrite or re-freeze the held-out answers.
- The test asserts the job planned (14 DAG nodes: 5 real reads, approval, effect, a 2-iteration reminder loop and a
  sink). The first send parked behind `Approve go/no-go request to the Project Manager`, and no mail or ledger row
  existed before approval. After approval, exactly one email went to the Project Manager and its ledger row is
  `COMMITTED`.

Limits of that proof:

- **Unrecorded requests on this path.** These are reported by `test_report_unrecorded_request_keys` and were not
  fabricated.
  - **Goal classification** (`parse_goal`), key `d86ad4b09228fef4b8ffa0ce081b7fa360497ba0747cc584c73ec73de329629b`. The
    replay misses and the deterministic classifier (`generic`) is used.
  - **The adaptive plan when `mcp-schedule-risk` is also enabled**, key
    `846784e12b03f3fd11baa10086e2f144f83235268a5a5846f040e947d214492a`. Enabling another planner server changes the
    catalog in the prompt. Until it is recorded, that configuration opens a `CAPABILITY_GAP` ticket whose reason is
    the replay miss.
- **Test directory data.** The test writes two project-party rows (Project Manager and Superintendent) into its temp
  ERP. The seeded ERP has no such roles, and validator V7 correctly refuses to send to a role with no address.
- **No identity store.** The daemon runs without an identity store, so V9 (RBAC and mandates) is not exercised on this
  connected path. It is covered in-process by `test_e7_adaptive_planning.py` and `test_54_actor_context_http.py`.
- **Not a live model.** The replayed answer is hand-authored in replay format (each replay file says so; see
  `evals/held_out/scenarios.py`). `evals/held_out/MANIFEST.json` only pins their hashes. This
  proves the deterministic pipeline and the daemon wiring, not that a live model gives that answer.
- **The frozen reminder answer uses timers.** It proves bounded sends and approvals but does not stop on confirmation.
  The event-stop, reply-correlation, revision, and restart regressions run in `evals/test_e7_adaptive_planning.py`.
  The connected test also runs a hand-authored `until_event` variant in its temporary replay directory.
  That variant submits confirmation through MCP `submit_external_event` and verifies that both reminders skip with no further mail.

## Recording a live answer (owner only, once)

This uses your logged-in subscription CLI (`claude` or `codex`), never a metered API key. The CLI providers strip
`ANTHROPIC_API_KEY` and `OPENAI_API_KEY` from their child environment. Pick a directory that does not exist yet:

```bash
AMBER_UNFAMILIAR_LIVE=claude_code \
AMBER_UNFAMILIAR_RECORD_DIR="$PWD/var/unfamiliar_recordings/$(date +%Y%m%dT%H%M%S)" \
uv run --all-packages pytest -q -s -m live evals/test_unfamiliar_goal_connected.py -k test_live_recording_run
```

The model must have a price in `config/pricing.yaml`. The defaults (`claude-sonnet-5-5` for `claude_code`,
`gpt-5.4-mini` for `codex_cli`) do. An unpriced `AMBER_CLAUDE_MODEL` or `AMBER_CODEX_MODEL` is refused by the budget
guard (`PRICE_UNKNOWN`) before any call, and nothing is recorded.

For Codex, use `AMBER_UNFAMILIAR_LIVE=codex_cli`. `AMBER_CODEX_MODEL`, `AMBER_CODEX_EFFORT`, `AMBER_CODEX_HOME`,
`AMBER_CLAUDE_MODEL` and `AMBER_CLI_LLM_TIMEOUT_S` are passed through.

The run starts the same connected world. It sets `AMBER_LLM_PROVIDERS=<provider>`, `AMBER_LLM_RECORD=1` and
`AMBER_LLM_REPLAY_DIR=<that dir>` on the daemon only, then submits goal A.

It asserts only what must hold for any model answer:

- the job opened a ticket (an approval, or a typed gap or missing-info ticket);
- nothing was sent and no ledger row exists;
- at least one answer was recorded.

The recordings are keyed `<provider>:<model>` (for example `claude_code:claude-sonnet-5-5`), so they can never stand in
for the `anthropic` held-out fixtures.

Recording for this path was checked without a real CLI. In `test_recording_mode_records_this_path_then_replays_it`, the
CLI `_call` is stubbed. That test confirmed:

- `create_procurement_job` writes both requests (classification and plan) into a fresh directory, and the plan file sits
  at its `claude_code:<model>` key;
- the budget guard priced both calls;
- a second job replays the recording without reaching the CLI.

Replaying a live recording later: set the same `AMBER_LLM_PROVIDERS` and `AMBER_LLM_REPLAY_DIR`, and leave
`AMBER_LLM_RECORD` unset. Be aware that a subscription CLI provider calls the CLI live on a replay miss. For a strictly
offline replay, make sure every request is recorded. Do not write live answers into `evals/held_out/replay`: that directory is frozen
by `MANIFEST.json`.
