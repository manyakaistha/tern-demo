---
name: interrogate
description: "Use for \"interrogate\", \"adversarial review\", \"multi-model review\", \"challenge this\", \"stress test this code\", \"find blind spots\", or \"tear this apart\". Adversaries try to break a change or design, and only findings proven by a run survive."
disable-model-invocation: true
---

# Interrogate

Adversaries try to break a change or a design. A finding survives only when a run proves it. Report the findings. Do not apply fixes.

## Frame

The scope is what the user names. Otherwise it is the branch diff from its merge base with the base branch, through the working tree. State the intent with the **in-your-own-words** skill, from the user's message, the commits, and the PR description. Ask the user when the intent is unclear.

## Fan out

Spawn 2-3 independent adversaries from distinct model families (in T3 Code: call `orchestrator_capabilities` first and launch parallel `delegate_task` runs with `role: "review"`, `isolation: "worktree"`, and distinct providers/models; outside T3 Code, use parallel subagents in isolated worktrees).

Note on uncommitted changes: `isolation: "worktree"` starts from the parent commit and does not include uncommitted edits. If the scope includes uncommitted working-tree changes, either commit them to a temporary local commit/branch first or pass a patch file path so every adversary applies the exact same diff inside its own worktree before running probes.

Give each adversary the scope, the restated intent, and this brief:

> Break this change. Prove each finding with a run against the real code, such as a failing test, a repro script, or command output that shows the wrong behavior. For a design or plan, run a prototype or probe the current tree. Keep repros in your own worktree. Report each finding with a title, the exact command, the output it printed, and the output the intent requires. Leave out anything you did not run. That covers style, naming, structure, and risks that need a future change to matter. No findings is a valid result.

## Verify

Verify each finding by rerunning its exact command yourself against the real tree. Keep a finding only when the output reproduces the failure and the failure actually breaks the intent. Drop the rest. Merge findings that share a root cause.

Adversaries find different failures, so the verdict keeps every verified finding across all adversaries, not just one adversary's list.

## Output

- **Intent**: the restatement.
- **Findings**: for each verified finding, the command, its output, how it breaks the intent, and the adversaries that found it. Say "no verified findings" when none survive.
- **Dropped**: for each adversary, the count of dropped findings and why.
