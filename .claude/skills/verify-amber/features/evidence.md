# Evidence

The proof a run leaves behind, enough for someone else to audit it without rerunning.

## Sub-features

- `evidence-files` the files captured per run.
- `evidence-issue` what goes into an issue comment.
- `evidence-economics` economics quoting rule.

## How to get to it (user POV)

- Files under `var/verify-<RUN>/` (git-ignored). Economics reports under `var/economics/<UTC stamp>/`.

## Driving it with PowerShell

Preconditions: the run's commands were tee'd into the evidence dir.

- **Capture.** `doctor.txt`, `sha.txt` (`git rev-parse HEAD`), `gate.log` or per-eval `*.log` with the command on line one.
- **Check.** `Get-ChildItem var/verify-<RUN>` lists them; the last pytest line shows `N passed ... in T`.
- **Issue comment.** Paste SHA, host and doctor load line, exact commands, final summary lines, T-ids covered and uncovered halves, log path. For economics, the `verdict`.

## Gotchas

- `make verify` deletes its own temp dir; redirect output to the evidence dir yourself.
- Evidence from a doctor FAIL run is still evidence; label it a contended run.
- Never paste keys; read `report.json` before quoting.
