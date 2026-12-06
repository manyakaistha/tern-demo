---
name: swarm
description: "Fan out N parallel flat workers, drain them, and return one consolidated report. Use for /swarm, 'swarm this', or parallel coverage, races, gauntlets, and exploration."
disable-model-invocation: true
---

# Swarm

Track each phase before launching anything: **1. Frame -> 2. Fan out -> 3. Aggregate -> 4. Report**.

## Phase A: Frame

1. State the done predicate and the artifact or report the swarm must return.
2. Choose the shape: partition into disjoint slices, race N workers on identical briefs, or mix both. For a race or mixed shape, declare `first pass`, `rank all`, or `best-of` before spawning.
3. Choose the worker model and mechanism:
   - In T3 Code: use `delegate_task` (calling `orchestrator_capabilities` once first) when targeting another provider/model, custom options, background execution, or `isolation: "worktree"`; use your harness's native parallel subagents when staying on your own model and shared read-only workspace.
   - For a model race, name each arm's model up front.
4. Enforce **flat 1-level fan-out**: workers execute their slice directly and must not spawn nested sub-orchestrators unless explicitly instructed.
5. Give each writing worker its own isolated writable output (`isolation: "worktree"` or a disjoint output file path — never share mutable progress files or registries across workers). When workers verify or measure commits, each brief names the exact SHAs; a measurement brief also names the method (sample count, what one sample is, order). The worker must record both in its result.

## Phase B: Fan out

Spawn all N workers in one batched turn.

Every brief stands alone and includes:
- the goal and exact slice or race arm
- how to verify
- the required output contract: status `PASS`, `ISSUES`, or `BLOCKED` with concrete evidence. A worker that proves a defect reports `ISSUES` and lists every defect it can prove, not only the first.

If a worker drops out, proceed with N-1 and note it. Do not wake up or re-explain the whole project per worker; drain the batch before aggregating.

## Phase C: Aggregate

Read the terminal results. Drop any result that omits the exact SHAs or method required by its brief, and respawn that worker once. After a second miss, record a gap — a gap does not count as a pass. For coverage, every required slice needs a result. For a race, apply the selection rule declared up front (`first pass`, `rank all`, or `best-of`). Do not paste raw worker dumps.

## Phase D: Report

Return one consolidated in-chat report with:
- a result table (`slice/arm`, `status`, `evidence`)
- issue one-liners
- gaps or dropouts
- the race rule when used
