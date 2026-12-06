# Amber verification map

Maintained source for verifying Amber Computer. Read this index, then the matching feature file. The five features follow the skill's lifecycle; the gate is their composition.

## Baseline preconditions

- Repo root (or worktree root), `uv` on PATH, `uv sync --all-packages` done.
- Windows: `$env:Path += ";C:\Program Files\Tesseract-OCR"` in every new shell.
- Scratch and evidence under `var/verify-<RUN>/` (git-ignored). Never use the shared `var/harness.db` or fixed port 8700 for a proof.
- Doctor passes (`scripts/doctor.py --gate`) before any gate claim. A targeted eval may run under doctor WARN only if the report says so and it makes no gate claim.

## Driving conventions

- No UI: handles are commands, pytest node ids, MCP tool names (`create_procurement_job`, `get_job_state`, `submit_external_event`, `resolve_hitl_approval`, `steer_job`, `get_verified_report`, `replay_audit_trace`, `list_capabilities`), and SQLite rows.
- Prefer the evals' real-subprocess harness over hand-rolled calls.
- Never kill by process name; never touch another worker's processes.

## Proof and skip reporting

- Report command, exit code, final pytest summary line, SHA, log path.
- A skip, a deselect or a doctor WARN is reported, not hidden. Do not report an unreachable check as verified through another path.
- T-10, T-15 and T-17 have explicit blueprint predicates; state which halves ran.

## Features

- [Launch](./launch.md): environment sync, hand-launched amberd, readiness.
- [Doctor](./doctor.md): host preflight, contention and tooling checks.
- [Drive](./drive.md): gate steps, T-15, T-10, T-17 economics, OCR timeout triage.
- [Evidence](./evidence.md): what is captured, where, what goes in an issue.
- [Cleanup](./cleanup.md): tree kill, scratch removal, evidence survival.
