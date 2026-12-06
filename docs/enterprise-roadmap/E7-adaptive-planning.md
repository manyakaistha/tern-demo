# E7: Adaptive planning, typed waits/loops, structural replanning, context discovery, and held-out evals

Wave: **B (Starts after E1 + E3 land)**
Dependencies: **E1** (server-enforced authorization on generated/revised plans), **E3** (capability catalog)
Features covered: **37, 38, 39, 40, 41, 42, 43, 44, 45, 46** (closes **C-03**, **C-12** harness)

## Owned files

- `packages/amber_harness/src/amber_harness/planner/`
- `packages/amber_harness/src/amber_harness/graph.py`
- `packages/amber_harness/src/amber_harness/engine.py`
- `evals/test_e7_adaptive_planning.py` (new)
- `evals/held_out/` (new frozen held-out evaluation suite harness)

## Problem statement

The current opt-in catalog planner cannot compose durable waits, bounded fan-out/loops, or structurally revise an active plan when evidence, deadlines, or instructions change (`C-03`). Context discovery is still largely caller-directed, and unfamiliar-job claims lack a frozen held-out evaluation harness (`C-12`).

## Implementation plan

1. **Capability catalog (Feature 37):**
   - Load tool/specialist capabilities from the E3 registry including inputs, outputs, side-effect class, required permissions, and declared limitations.
2. **Bounded unfamiliar-job planning with typed waits and controlled loops (Features 38, 39):**
   - Extend the planner IR and `plan_validator.py` to support typed `WAIT` nodes (deadlines, reminders, event triggers) and bounded fan-out / retry loops with strict iteration caps.
   - Validate every generated node against current actor authority and project mandates (E1). A model can never expand its own authority.
3. **Versioned plans, structural replanning, and approval invalidation (Features 40, 41):**
   - Support immutable `plan_version` transitions when new evidence, changed dates, or operator steering arrive.
   - Compute affected downstream nodes, preserve unaffected completed work, supersede/invalidate any pending approval whose packet or supporting evidence changed, and forbid cancelled/superseded nodes from dispatching.
4. **Safe cancellation & truthful compensation status (Feature 42):**
   - Cancel active jobs cleanly, prevent in-flight/queued nodes from dispatching, and report truthful compensation status for already-committed external effects (`REVERSED`, `MANUAL_COMPENSATION_REQUIRED`, `NO_EXTERNAL_EFFECTS`).
5. **Authorized context discovery, missing-info resume, and capability-gap handoffs (Features 43, 44, 45):**
   - Discover relevant project documents, email threads, and ERP/schedule records within the actor's tenant/project scope.
   - When required data is missing, pause with a structured `MISSING_INFO` ticket that resumes the original job cleanly once answered.
   - When a required capability is unavailable or unauthorized, emit an explicit `CAPABILITY_GAP` handoff rather than silently failing or fabricating a step.
6. **Held-out unfamiliar-job evaluation harness (Feature 46):**
   - Build a frozen held-out evaluation suite covering: (a) a new construction job outside shipped templates, (b) a missing capability refusal/handoff, (c) contradictory specialist outputs, (d) a mid-flight deadline change triggering structural replanning, and (e) restart mid-revised-plan. Run deterministic replay in CI; keep live LLM held-out runs as an explicit owner gate.

## Acceptance criteria

- Planner generates valid plans with typed waits and bounded loops for unfamiliar jobs without template edits.
- Structural replanning invalidates stale approvals, preserves unaffected completed nodes, and survives process restart.
- Cancelled jobs never dispatch; already-committed effects report honest compensation status.
- Missing-info requests resume the same `job_id`; missing capabilities produce structured `CAPABILITY_GAP` handoffs.
- Held-out deterministic evaluation suite passes with zero template edits.
- **Owner gate:** live LLM held-out run and cost recording.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e7_adaptive_planning.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
