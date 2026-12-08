# Usage and spend API contract

This is the contract between the spend backend and the Mission Control usage page. Both sides build against it. The page reproduces the behaviour of a mature coding-agent usage page: a cost/tokens toggle, hourly or daily buckets per provider, a breakdown by model, tokens and cost by type, cache savings, unpriced usage flagged rather than shown as $0, and editable model prices.

## Cost basis

Every model call (an `LLM` span in `telemetry_spans`, or specialist usage carried in span `attrs`) has exactly one basis:

| Basis | Meaning | Counted in |
|---|---|---|
| `billed` | Metered API call made with an API key. Cost is from the provider's usage at the priced rate | `billed_usd` |
| `imputed` | Subscription CLI call (`claude_code`, `codex_cli`). Tokens are measured from the CLI's own usage report; cost is imputed at list API price | `imputed_usd` |
| `reported` | The provider itself reported a dollar figure for the call (for example `total_cost_usd` from `claude -p --output-format json`). Kept beside the computed figure, never summed twice | `reported_usd` |
| `replay` | Served from the replay cache. Zero cost, tokens of the original recording kept only in `recorded_*` | `replay_calls` |
| `unpriced` | Tokens measured but the model has no price. Never shown as $0 | `unpriced_calls` |

`cost_usd` = `billed_usd + imputed_usd`. A figure is never presented without its basis.

Multi-model calls carry `by_model` token counters, with each model priced at its own rate, including 1-hour cache writes. Reports count the call once, attribute tokens to each model, and flag the call unpriced if any model lacks a rate; replay keeps the breakdown in `recorded_by_model`.

## Token types

`input_tokens` (uncached input), `cache_read_tokens`, `cache_write_tokens`, `cache_write_1h_tokens` (the 1-hour subset of cache writes), `output_tokens` (includes reasoning), `reasoning_tokens` (subset of output when the provider reports it), `total_tokens` = input + cache_read + cache_write + output.

`cache_savings_usd` = cache_read_tokens × (input price − cache_read price). `cache_hit_rate` = cache_read / (input + cache_read + cache_write).

## Endpoints

All require an authenticated principal. Workspace-wide reads need the `usage:read` scope (admins have it); a project-scoped key sees only its project's jobs.

### `GET /v1/usage?from=<ISO>&to=<ISO>&bucket=hour|day&provider=<id>&model=<id>&project=<id>`

```json
{
  "window": {"from": "...", "to": "...", "bucket": "day"},
  "pricing_version": "anthropic-2026-11-03+overrides-3",
  "totals": {
    "calls": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
    "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0,
    "cost_usd": 0.0, "billed_usd": 0.0, "imputed_usd": 0.0, "reported_usd": 0.0,
    "cost_by_type": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "cache_write_1h": 0.0, "output": 0.0},
    "cache_savings_usd": 0.0, "cache_hit_rate": 0.0,
    "replay_calls": 0, "unpriced_calls": 0, "error_calls": 0
  },
  "by_provider": [{"provider": "anthropic|openai|claude_code|codex_cli|groq|replay", "...": "same fields as totals"}],
  "by_model": [{"model": "claude-sonnet-5-5", "provider": "claude_code", "basis": "imputed", "priced": true, "...": "same fields as totals"}],
  "series": [{"bucket_start": "2026-12-08T00:00:00Z", "provider": "codex_cli", "cost_usd": 0.0, "total_tokens": 0, "calls": 0}],
  "by_job": [{"job_id": "...", "title": "...", "project": "...", "cost_usd": 0.0, "total_tokens": 0, "calls": 0}],
  "unpriced": [{"model": "...", "provider": "...", "calls": 0, "total_tokens": 0}]
}
```

Empty windows return zeroed totals and empty arrays, never 404.

### `GET /v1/usage/prices`

```json
{
  "pricing_version": "...",
  "models": {"claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.5, "cache_write_1h": 4.0,
                                   "source": "file|override|automatic", "fetched_date": "2026-12-08", "source_note": "vendor page, date"}},
  "mappings": {"some-alias": "claude-sonnet-5-5"}
}
```

Prices are USD per million tokens. `cache_write_1h` is optional and defaults to the effective `cache_write` rate when absent or null.

`cost_by_type.cache_write` prices `cache_write_tokens − cache_write_1h_tokens` at `cache_write`. `cost_by_type.cache_write_1h` prices the 1-hour subset at `cache_write_1h`. The subset is never added to `total_tokens` or the cache-hit denominator. Missing 1-hour counts default to zero. Replay counts use `recorded_cache_write_1h_tokens` and incur no cost.

Claude Code reports the subset in `usage.cache_creation.ephemeral_1h_input_tokens`, or in each model’s `cacheCreationEphemeral1hInputTokens` for multi-model results. LiteLLM supplies the rate as `cache_creation_input_token_cost_above_1hr`.

### `PUT /v1/usage/prices` (admin only)

Body: `{"models": {"<id>": {"input": n, "output": n, "cache_read": n, "cache_write": n|null, "cache_write_1h": n|null}}, "mappings": {"<from>": "<to>"}, "reset": ["<id>"]}`. Negative numbers are refused with 422. Overrides persist in the store, are audited, change `pricing_version`, and apply to cost computed after the change. Already recorded `cost_usd` is not rewritten; the report recomputes imputed cost from tokens at current prices and labels it so.
