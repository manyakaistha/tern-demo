# Doctor

A read-only answer to "is this host worth running the gate on?".

## Sub-features

- `doctor-load` CPU contention (Windows `Win32_Processor.LoadPercentage`; POSIX load average over cores).
- `doctor-tesseract` Tesseract on PATH and runnable.
- `doctor-tools` uv (required) and node.
- `doctor-strays` other pytest, amberd, MCP-server and report_economics processes.
- `doctor-tree` working-tree cleanliness and commit.

## How to get to it (user POV)

- `uv run python .claude/skills/verify-amber/scripts/doctor.py [--gate] [--json]`.

## Driving it with doctor.py

Preconditions: none; it writes nothing.

- **Idle host.** Run with `--gate`. Expect `DOCTOR: OK` and exit 0.
- **Contention.** With another worker's pytest running, expect `[FAIL] strays` with their pids and command lines, exit 1. This is the expected, correct outcome; wait instead of overriding.
- **Missing PATH.** Without Tesseract on PATH on Windows, expect `[FAIL] tesseract` naming the install dir and the `$env:Path` fix.
- **Machine-readable.** `--json` prints `ok`, `failed`, `checks`.

## Gotchas

- Strays include other worktrees' venvs; they are not yours to kill.
- WARN (load 25 to 50 percent, dirty tree) passes plain mode and fails `--gate`.
- Process matching requires an interpreter/launcher image name, so the desktop app's own paths do not false-positive.
- Load is a snapshot; recheck right before launching the gate.
