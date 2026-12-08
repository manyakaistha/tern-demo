# Where usage numbers come from

Amber's usage page measures tokens and prices them the same way T3 Code's usage page does. This was read from the T3 Code desktop server bundle installed on the development workstation (`apps/server/dist/server-*.mjs`) on 2026-12-08.

## Tokens: the CLI's own records

| Provider | Record | Fields used |
|---|---|---|
| Claude Code (`claude -p`, `claude_code` provider) | Result JSON of `--output-format json`; transcript lines in `~/.claude/projects/<cwd slug>/*.jsonl` | `usage.input_tokens` (uncached), `cache_read_input_tokens`, `cache_creation_input_tokens` (with the 1-hour share when present), `output_tokens`, `output_tokens_details.thinking_tokens`, `costUSD` / `total_cost_usd` as the provider-reported cost. Duplicate transcript copies are removed by message id and request id |
| Codex (`codex exec --json`, `codex_cli` provider) | `turn.completed` usage on stdout; `token_count` events in `~/.codex/sessions/**/rollout-*.jsonl` | `input_tokens` (includes cached), `cached_input_tokens`, `output_tokens` (includes reasoning), `reasoning_output_tokens`, `total_tokens`; `last_token_usage` per turn and `total_token_usage` cumulative; `thread_settings.service_tier` for the speed tier |

T3 checks two invariants on Codex usage: `cached_input_tokens + cache_write_input_tokens <= input_tokens` and `reasoning_output_tokens <= output_tokens`. Amber therefore stores Codex uncached input as `input_tokens - cached_input_tokens` and never adds reasoning on top of output.

Each subscription call runs in its own empty temporary working directory. The Claude transcript for a call therefore sits under that directory's slug, so a run's calls can be counted a second time from the transcripts as an independent check on the stdout figures.

Claude result `modelUsage` covers every turn and supplies per-model counters; the top-level `usage` is the fallback when that breakdown is absent. Amber and `scripts/live_model_runs.py` preserve the totals and price each model's counters at that model's rate, flagging missing prices as unpriced.

## Prices: the LiteLLM price list

T3 fetches `https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json`, caches it, and lets the user override any model or map one model id to another. The snapshot fetched on 2026-12-08 (7,345 entries) gives these USD per 1M tokens:

| Model | Input | Cache read | Cache write (5 min) | Cache write (1 h) | Output |
|---|---|---|---|---|---|
| gpt-6.2-sol | 2.00 | 0.10 | 2.50 | – | 10.00 |
| gpt-6.1-sol | 2.00 | 0.10 | 2.50 | – | 10.00 |
| gpt-6.1-terra | 1.00 | 0.05 | 1.25 | – | 5.00 |
| gpt-6.2-astra | 8.00 | 0.40 | 10.00 | – | 40.00 |
| gpt-6-astra | 10.00 | 1.00 | 12.50 | – | 50.00 |
| gpt-6-luna | 0.10 | 0.01 | 0.125 | – | 0.50 |
| gpt-5.4-mini | 0.75 | 0.075 | – | – | 4.50 |
| claude-opus-5-5 | 4.00 | 0.20 | 5.00 | 8.00 | 20.00 |
| claude-sonnet-5-5 | 2.00 | 0.10 | 2.50 | 4.00 | 10.00 |
| claude-haiku-5-5 | 0.10 | 0.01 | 0.125 | 0.20 | 0.50 |
| claude-fable-5-2 | 8.00 | 0.20 | 10.00 | 16.00 | 40.00 |

These are third-party list figures, not a bill. A subscription CLI run is labelled **imputed** at these prices. Only a call on a metered API key is **billed**. Where a vendor's own pricing page disagrees, the vendor page wins and the override is recorded.
