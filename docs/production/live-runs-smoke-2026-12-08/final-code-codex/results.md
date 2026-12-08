# Live model runs

Command: `scripts/live_model_runs.py --matrix /tmp/amblr-smoke3.ujxD/matrix.yaml --scenarios heldout --heldout a_unfamiliar_job_waits_and_loop --out /tmp/amblr-smoke3.ujxD/out --codex-home /Users/manyakaistha/.codex --max-usd-imputed 0.50`

Started 2026-12-08T10:33:31.198291+00:00, git 69c3d92. CLIs: {'claude': '2.1.339 (Claude Code)', 'codex': 'codex-cli 0.174.0'}.

Bases: **tokens** = CLI stdout usage of every call (Amber's convention: input is uncached, output includes reasoning); **imputed $** = those tokens × LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md) (a list-price figure for a subscription run, not a bill); **CLI-reported $** = Claude's own `total_cost_usd` (Codex reports none); **wall** = whole run including offline driving. Each cell is mean (min–max) over the model's runs.

## codex_cli `gpt-6.1-terra` effort low — heldout

| measure | value |
|---|---|
| runs | 1 (heldout:a_unfamiliar_job_waits_and_loop) |
| pass rate (scenario's own checks) | 0/1 = 0% |
| model calls per run (CLI stdout) | 1 (1–1) |
| input_tokens per run (CLI stdout) | 29,468 (29,468–29,468) |
| cache_read_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_tokens per run (CLI stdout) | 0 (0–0) |
| cache_write_1h_tokens per run (CLI stdout) | 0 (0–0) |
| output_tokens per run (CLI stdout) | 297 (297–297) |
| reasoning_tokens per run (CLI stdout) | 220 (220–220) |
| total_tokens per run (CLI stdout) | 29,765 (29,765–29,765) |
| imputed $ per run (LiteLLM list snapshot 2026-12-08 (docs/production/USAGE_SOURCES.md)) | $0.030953 ($0.030953–$0.030953) |
| CLI-reported $ per run (total_cost_usd) | n/a (0 runs reporting) |
| wall time per run, s | 18.61 (18.61–18.61) |
| replay hits (must be 0) | 0 |
| runs whose transcripts were all found | 1/1 |

## Per run: three counts of the same tokens

spans = Amber's telemetry_spans; stdout = CLI stdout usage; transcript = the CLI's transcript files for each call's cwd. diff = first minus second, per token type (calls / input / cache read / cache write / output).

| run | outcome | passed | final status | calls | total tokens (stdout) | imputed $ | reported $ | transcripts | spans − transcript | stdout − transcript | wall s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 001-codex_cli-gpt-6.1-terra-low-heldout-a_unfamiliar_job_waits_and_loop-r1 | CAPABILITY_GAP | False | PLANNING | 1 | 29,765 | $0.030953 | n/a | FOUND | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | 18.608 |

Spans for each run are kept in that run's Amber store (`store` in results.json). Replay hits are recorded and shown, not folded into pass/fail. `--max-usd-imputed` is checked between runs, not inside one.
