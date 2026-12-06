# Cleanup

Tear down only what the run started; scratch goes, evidence stays.

## Sub-features

- `cleanup-procs` kill orphan process trees with `amber_connectors_sdk.proc`.
- `cleanup-scratch` remove databases and pytest base temp dirs.
- `cleanup-evidence` confirm evidence survived.

## How to get to it (user POV)

- `hard_kill(pid)`, `kill_tree(proc)`, `terminate_tree(proc)` from `amber_connectors_sdk.proc`.
- `Remove-Item` on the run's own scratch paths.

## Driving it with uv and PowerShell

Preconditions: you recorded the PIDs you launched.

- **Kill.** `uv run --all-packages python -c "from amber_connectors_sdk.proc import hard_kill; hard_kill(<PID>)"`. On Windows the whole tree dies (venv launcher plus child), so ports and db files are released.
- **Verify.** Rerun doctor; your pids are gone from strays (other workers' remain).
- **Scratch.** Remove `var/verify-<RUN>/pytest` and any `*.db*`.
- **Evidence.** `Get-ChildItem var/verify-<RUN>` still lists doctor, sha and logs.

## Gotchas

- Never `Stop-Process -Name python` or kill by image name: other workers share the host.
- A failed iteration needs cleanup too, before the retry.
- Orphans from a killed pytest hold SQLite files open; delete after the tree is dead.
