# Drive

The verification steps: static gate, full non-live suite, targeted T-xx evals, and the economics rule.

## Sub-features

- `drive-static` blueprint verifier, codegen drift, lint.
- `drive-suite` full `pytest -m "not live"`.
- `drive-t15` Job #2: 5 emails, 0 duplicates.
- `drive-t10` steering and constraint change.
- `drive-t17` economics verdict.
- `drive-ocr` OCR timeout triage.

## How to get to it (user POV)

- `make verify` (POSIX) or the raw uv commands in SKILL.md (Windows).
- `uv run --all-packages python -m pytest <eval file>` for one eval.
- `uv run --all-packages python evals/report_economics.py ...` for T-17.

## Driving it with uv and pytest

Preconditions: doctor passes; evidence dir `var/verify-<RUN>/` exists.

- **Static.** Verifier (`python -I tools/verify_blueprint.py`, from `kaya-track01-blueprint/`), `scripts/codegen.py --check` (expect `OK codegen: committed models match fresh generation`), `scripts/lint_invariants.py` (expect `OK lint: 162 runtime files ...`). Expect 8/8 PASS on Windows and POSIX.
- **Suite.** `python -m pytest -m "not live" -p no:cacheprovider --basetemp var/verify-<RUN>/pytest`. Baseline `288 passed, 5 deselected, 0 skipped`.
- **T-15.** `python -m pytest evals/test_job2_late_submittals_e2e.py -p no:cacheprovider -v`. Two tests pass: `test_chase_late_submittals_selects_groups_sends_once_and_replays_clean` (asserts `len(mail) == 5` and 5 distinct idempotency keys; parties ARCHITECT, ENGINEER, GC, OWNER, V-A) and `test_sigkill_between_send_and_commit_resumes_without_a_second_message` (still 5 after a real kill). The blueprint's "submittal updates DRAFT until approved" half is not implemented yet (PROGRESS known limits); report it as uncovered.
- **T-10.** `python -m pytest evals/test_w3_planner_steer_report.py::test_w3_goal_steering_and_verified_reports -p no:cacheprovider -v`. It calls `steer_job` with "need date moves to 2027-11-15", checks the unconfirmed preview, the contradiction question (`applied` false), and the confirmed apply (`schedule_risk:V-A` need_date). Read the test for the re-run-set assertion before claiming the "only schedule_risk, recommend and downstream re-run" predicate. No other eval implements T-10; if this file is missing or renamed, say no T-10 eval exists rather than substituting another.
- **T-17.** `python evals/report_economics.py --runs 10 --live` with a production key. Quote `var/economics/<stamp>/report.json` field `verdict`. Only `MEASURED` permits the word measured. Groq (`--provider groq`) and replay (no `--live`) are always `INCONCLUSIVE`; replay is exercised by `evals/test_report_economics.py`.
- **OCR timeout.** If only `test_t04_docs_vc_ocr.py` or the wave2 e2e fails with a timeout: rerun `python -m pytest evals/test_t04_docs_vc_ocr.py -p no:cacheprovider -q` alone on an idle host. Green alone means contention; red alone means real.

## Gotchas

- A live-marked test is deselected, not skipped; do not count it as covered.
- T-05/T-06 `*_live` need keys; their oracle variants run in the gate.
- `report_economics.py` runs the flagship Alpha flow per run; 10 runs is long. Do not start it on a busy host.
- A green smoke test or a Groq run never closes an issue.
