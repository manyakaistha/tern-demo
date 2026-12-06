---
name: verify-amber
description: "Verify Amber Computer (the Python uv workspace: amberd inbound MCP server, harness engine, MCP connector/specialist servers) the way a release does: host preflight, the full gate, targeted T-xx evals, evidence capture, cleanup. Use before closing any issue, claiming a green gate, or reporting an economics number. Windows and POSIX."
---

# Verify Amber

Written for an agent reading this cold. The surface is a service plus a test harness (no UI): `amberd` serves an inbound MCP server over HTTP; evals start real amberd and MCP server subprocesses on ephemeral ports under pytest `tmp_path`. A green run is only evidence if it ran on an idle host, from a clean commit, with Tesseract on PATH. Feature recipes live in [`features/README.md`](features/README.md).

Run every command from the repo root (or your worktree root). Never skip a step to save time: every rule below was learned from a false red or a false green (see `decisions.tsv`).

## Launch

Launch means getting a usable environment, not just a process.

PowerShell (Windows has no `make`; Git Bash has none either):

```powershell
$env:Path += ";C:\Program Files\Tesseract-OCR"      # every new shell
uv sync --all-packages                               # local .venv with every workspace member
```

POSIX: `make sync` (same as `uv sync --all-packages`).

Eval tests launch their own isolated servers, so nothing needs to be running for the gate. To run the real inbound server by hand (Drive recipes that need a live endpoint):

```powershell
uv run --all-packages amberd serve --db var/verify-$RUN/harness.db --mail-db var/verify-$RUN/mail.db --port 8700
```

Ready means the process logs it is serving and `list_capabilities` over `http://127.0.0.1:8700/mcp` answers. Use a per-run scratch dir (`$RUN` = timestamp) and a port nobody else holds; refuse to drive an amberd you did not start. `make serve` uses the shared `var/harness.db` and fixed port 8700, so prefer the explicit command.

## Doctor

Always first, and again after any failure:

```powershell
uv run python .claude/skills/verify-amber/scripts/doctor.py --gate
```

It is read-only. It checks CPU load (Windows: `Get-CimInstance Win32_Processor` LoadPercentage; POSIX: `os.getloadavg` against core count, equivalent to `uptime`/`nproc`), tesseract on PATH, uv, node, stray pytest/amberd/mcp-server/report_economics processes that are not yours, git-clean state, and line-ending drift (`git ls-files --eol` index vs working tree). `--gate` makes warnings fail; plain mode fails only on FAIL. Exit 0 means the host is worth driving.

Rules the doctor encodes:

- **No line-ending drift.** A checkout cloned before `.gitattributes` with `core.autocrlf=true` keeps CRLF working copies that `git status` calls clean. The committed fixture PDFs then differ from HEAD, and `test_t04_docs_generate`, `test_rendered_specialists` and `test_connectors_e2e` (`sqlite3 disk I/O error`) fail. Doctor's `eol` check catches it; the fix on a clean tree is `git ls-files -z | xargs -0 rm -f && git checkout HEAD -- .`.
- **Idle host only.** CPU contention makes the V-C OCR node time out (recorded in `decisions.tsv` for the #10 and #11 gates). If doctor reports load or strays, wait or ask the owner of those processes; do not run the gate and do not kill processes you did not start. Other workers' worktrees (`...\worktrees\<id>\.venv`) show up as strays.
- **Tesseract on PATH.** Without it the V-C OCR tests fail and some skip; `test_rendered_specialists` also fails with a wrong R-02 citation set, which looks like a logic bug but is not. A shell opened before Tesseract was installed lacks it even when the system PATH has it. A gate with skips is not green: require `0 skipped` on a host that has Tesseract.
- **Clean tree.** Record the commit the gate ran on; a dirty tree means the result describes nothing.

## Drive

### Release gate (all three, in order, plus the full suite)

Windows / any shell, raw uv commands:

```powershell
cd kaya-track01-blueprint; uv run --no-project --with-requirements requirements-verify.txt python -I tools/verify_blueprint.py; cd ..
uv run --all-packages python scripts/codegen.py --check      # codegen drift: regenerate and diff
uv run --all-packages python scripts/lint_invariants.py      # no oracle in runtime code, no prints, no bare @tool
uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider --basetemp var/verify-$RUN/pytest 2>&1 | Tee-Object var/verify-$RUN/gate.log
```

The verifier is portable since the Wave 4 fix: it reads files as UTF-8 and the kill -9 prototype uses a real TerminateProcess on Windows (exit code 9) and SIGKILL on POSIX. Expect 8 of 8 PASS on both Windows and Linux; anything less is a real failure.

POSIX: `make verify` (runs `scripts/verify.sh`: fresh venvs from `uv.lock`, verifier, codegen check, lint, `pytest -m "not live"`; about 5 to 6 minutes idle; 16 minutes on the Windows host). Windows has no `make`; the four commands above are the equivalent. Run BOTH forms where both are available (`make verify` for the fresh-venv lockfile proof, raw commands for the warm env) and report which you ran.

Expected current baseline (PROGRESS W4.0): `288 passed, 5 deselected, 0 skipped`, lint OK. A different count needs an explanation, not a shrug.

A failed OCR node: rerun that single test alone on an idle host before calling it real:

```powershell
uv run --all-packages python -m pytest evals/test_t04_docs_vc_ocr.py -p no:cacheprovider -q
```

Alone and green means contention (record as flake, evidence = both logs). Alone and red means a real failure.

### Targeted evals

- **T-15** (job #2, exactly 5 emails, 0 duplicates): see [features/drive.md](features/drive.md) "Chase late submittals". Command: `uv run --all-packages python -m pytest evals/test_job2_late_submittals_e2e.py -p no:cacheprovider -v`. Asserts `len(mail) == 5 and len({idempotency_key}) == 5`, plus the SIGKILL-between-send-and-commit variant (still 5, no second message). Blueprint §12 T-15 also requires submittal updates stay DRAFT until approved. Per `PROGRESS.md`, Job #2 does not yet parse replies or move submittal-log updates from DRAFT to COMMIT (blueprint steps 6 and 7), so the DRAFT-until-approved half of T-15 is NOT implemented; a green eval proves only the 5-email, 0-duplicate half. Say so.
- **T-10** (steering and constraint change): the implementing eval is `evals/test_w3_planner_steer_report.py::test_w3_goal_steering_and_verified_reports` (its docstring says T-10). It exercises `steer_job` with "need date moves to 2027-11-15" (preview, then `confirm=true`), asserts `schedule_risk:V-A` output carries the new need date, and the contradiction ("hold A and negotiate A") returns `applied=false` with a question. The blueprint predicate also says "only `schedule_risk:*`, `recommend` and downstream re-run"; verify by reading the test whether that re-run-set assertion is present before claiming full T-10. The only other steering-related eval is T-03 (`test_t03_rev_b_invalidation.py`), which is invalidation, not T-10.
- Other T-xx: `evals/test_t01_kill9_resume.py` (T-01), `test_t03_*`, `test_t04_*`, `test_t05_*`/`test_t06_*` (oracle variants run in the gate; `*_live` need keys), `test_t08`, `test_t09`, `test_t12`.

### Economics rule (T-17)

"MEASURED" may be claimed only by quoting a T-17 `report.json` whose `verdict` field is `MEASURED`. Produced by `evals/report_economics.py --runs 10 --live` with a production provider key (`ANTHROPIC_API_KEY`, or `OPENAI_API_KEY` plus `--model`), written to `var/economics/<UTC stamp>/report.{md,json}`. Groq runs (`--provider groq`) and replay runs (no `--live`) are ALWAYS `INCONCLUSIVE`, as is any run with an errored attempt or a specialist call lacking usage. Before quoting any $/run or p50/p95, `cat` the `report.json`, quote its `verdict`, command, fixture SHA, and model IDs. Without that file, every cost figure is labelled `ESTIMATE`. Never close an issue on an economics number from a smoke test.

## Evidence

Capture to `var/verify-$RUN/` (git-ignored; `var/` is in `.gitignore`), which cleanup does not delete:

- `doctor.txt`: doctor output (include it even when it failed; it explains a skip).
- `gate.log`: the full pytest output with the final `N passed, M deselected in T` line; for `make verify`, `$TMPDIR/amber-verify.*` is deleted on exit, so redirect: `make verify 2>&1 | tee var/verify-$RUN/gate.log`.
- Targeted eval logs, one file per test, with the exact command as the first line.
- The commit SHA (`git rev-parse HEAD`) and `git status --short` at start.

What to paste into an issue: the SHA, host (OS, CPU count, doctor line for load), the exact commands, the final pytest summary lines (passed/skipped/deselected/duration), the T-xx ids covered and which blueprint predicate halves are NOT covered, the log path, and for economics the `verdict`. Never paste secrets; `report_economics.py` scrubs keys but check anyway.

Proof standards: exercise the real path (real amberd and MCP subprocess over HTTP, as the evals do), not internal setters; verify side effects (mail rows, ledger rows), not only exit codes. Mocks only at the existing production boundary (the sandbox connectors, replay extractor). Groq or replay results are plumbing proof, never acceptance proof.

Habits graduated from `decisions.tsv`:

1. Run gates on an idle host (doctor enforces).
2. A single OCR timeout is rerun alone before it is called real.
3. Isolated scratch dirs per run: `var/verify-$RUN` or `/var/tmp/amber-<issue>-gate.XXXX`; never the shared temp dir (concurrent runs produced SQLite disk I/O errors).
4. Never close an issue on a smoke test. #5 was closed on a Groq smoke test while its code sat in a stash.
5. Verify a worker's claims mechanically (re-run, read the log), not from its summary.

## Cleanup

Kill only what this run started. Never kill by image name (`python.exe`, `Stop-Process -Name python`): other workers share the host. Windows venv `python.exe` is a launcher, so a plain kill leaves the child holding ports and db files; use the tree-killer:

```powershell
uv run --all-packages python -c "from amber_connectors_sdk.proc import hard_kill; import sys; [hard_kill(int(p)) for p in sys.argv[1:]]" <PID> [<PID> ...]
```

`hard_kill(pid)` takes the whole tree on Windows (SIGKILL on POSIX); for a `subprocess.Popen` you own use `kill_tree(proc)` or `terminate_tree(proc)`. Proven: a child started via `subprocess.Popen` and killed with `hard_kill(p.pid)` ends with returncode 9. `PermissionError: [WinError 5]` means the pid is already gone or is not yours: stop, do not escalate. Find your PIDs from the amberd you launched (record `$p.Id` at launch) or from doctor's stray list after confirming the command line points at your own run dir. Then:

```powershell
uv run python .claude/skills/verify-amber/scripts/doctor.py      # strays should be gone (or only other workers')
Remove-Item -Recurse -Force var/verify-$RUN/harness.db*, var/verify-$RUN/pytest   # scratch; keep gate.log and doctor.txt
```

Pytest's own `tmp_path` dirs are left in `%TEMP%\pytest-of-<user>`; with `--basetemp` they live under your scratch dir and are removed above. Evidence (`gate.log`, `doctor.txt`, eval logs) stays; confirm with `Get-ChildItem var/verify-$RUN` afterwards.

## Helpers

- `scripts/doctor.py`: `uv run python .claude/skills/verify-amber/scripts/doctor.py [--gate] [--json]`. Standard library only, read-only, exit 1 on failure.
