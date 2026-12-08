# Live model runs

Command: `scripts/live_model_runs.py --matrix /tmp/amblr-smoke2.suVp/matrix.yaml --scenarios heldout --heldout a_unfamiliar_job_waits_and_loop --out /tmp/amblr-smoke2.suVp/out --codex-home /Users/manyakaistha/.codex --max-usd-imputed 0.50`

Started 2026-12-08T10:25:24.470962+00:00, git 997b40d. CLIs: {'claude': '2.1.339 (Claude Code)', 'codex': 'codex-cli 0.174.0'}.

Bases: **tokens** = CLI stdout usage of every call (Amber's convention: input is uncached, output includes reasoning); **imputed $** = those tokens × LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md) (a list-price figure for a subscription run, not a bill); **CLI-reported $** = Claude's own `total_cost_usd` (Codex reports none); **wall** = whole run including offline driving. Each cell is mean (min–max) over the model's runs.

## claude_code `claude-haiku-5-5`

| measure | value |
|---|---|
| runs | 1 (heldout:a_unfamiliar_job_waits_and_loop) |
| pass rate (scenario's own checks) | 0/1 = 0% |
| model calls per run (CLI stdout) | 1 (1–1) |
| input_tokens per run (CLI stdout) | 0 (0–0) |
| cache_read_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_1h_tokens per run (CLI stdout) | 0 (0–0) |
| output_tokens per run (CLI stdout) | 0 (0–0) |
| reasoning_tokens per run (CLI stdout) | 0 (0–0) |
| total_tokens per run (CLI stdout) | 0 (0–0) |
| imputed $ per run (LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md)) | $0.000000 ($0.000000–$0.000000) |
| CLI-reported $ per run (total_cost_usd) | $0.000000 ($0.000000–$0.000000) (1 runs reporting) |
| wall time per run, s | 0.87 (0.87–0.87) |
| replay hits (must be 0) | 0 |
| runs whose transcripts were all found | 1/1 |

## codex_cli `gpt-6.1-terra` effort low

| measure | value |
|---|---|
| runs | 1 (heldout:a_unfamiliar_job_waits_and_loop) |
| pass rate (scenario's own checks) | 0/1 = 0% |
| model calls per run (CLI stdout) | 1 (1–1) |
| input_tokens per run (CLI stdout) | 28,674 (28,674–28,674) |
| cache_read_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_1h_tokens per run (CLI stdout) | 0 (0–0) |
| output_tokens per run (CLI stdout) | 180 (180–180) |
| reasoning_tokens per run (CLI stdout) | 103 (103–103) |
| total_tokens per run (CLI stdout) | 28,854 (28,854–28,854) |
| imputed $ per run (LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md)) | $0.029574 ($0.029574–$0.029574) |
| CLI-reported $ per run (total_cost_usd) | n/a (0 runs reporting) |
| wall time per run, s | 11.74 (11.74–11.74) |
| replay hits (must be 0) | 0 |
| runs whose transcripts were all found | 1/1 |

## Per run: three counts of the same tokens

spans = Amber's telemetry_spans; stdout = CLI stdout usage; transcript = the CLI's transcript files for each call's cwd. diff = first minus second, per token type (calls / input / cache read / cache write / output).

| run | outcome | passed | final status | calls | total tokens (stdout) | imputed $ | reported $ | transcripts | spans − transcript | stdout − transcript | wall s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 001-claude_code-claude-haiku-5-5-heldout-a_unfamiliar_job_waits_and_loop-r1 | PLANNER_UNAVAILABLE | False | PLANNING | 1 | 0 | $0.000000 | $0.000000 | FOUND | 0 / 0 / 0 / 0 / 0 | 1 / 0 / 0 / 0 / 0 | 0.873 |
| 002-codex_cli-gpt-6.1-terra-low-heldout-a_unfamiliar_job_waits_and_loop-r1 | CAPABILITY_GAP | False | PLANNING | 1 | 28,854 | $0.029574 | n/a | FOUND | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | 11.737 |

Spans for each run are in that run's Amber store (`store` in results.json); point amberd's `--db` at it to see them on the usage page.
