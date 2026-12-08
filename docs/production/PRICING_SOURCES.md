# Official Model Pricing Sources

All prices below are **Standard tier list API prices in USD per 1 million tokens ($/MTok)**, verified directly from vendor documentation on **2026-12-08**.

## Summary Price Table

| Provider | Model ID | Input ($/MTok) | Cache Read ($/MTok) | Cache Write ($/MTok) | Output ($/MTok) | Source URL | Date Read | Notes |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| OpenAI | `gpt-6.2-sol` | $2.00 | $0.10 | $2.50 (30m) / $5.00 (12h) | $10.00 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $4.00 in, $0.20 cache read, $5.00 (30m) / $10.00 (12h) write, $15.00 out. Reasoning billed as output. |
| OpenAI | `gpt-6.2-astra` | $8.00 | $0.40 | $10.00 (30m) / $20.00 (12h) | $40.00 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $16.00 in, $0.80 cache read, $20.00 (30m) / $40.00 (12h) write, $60.00 out. Reasoning billed as output. |
| OpenAI | `gpt-6.1-sol` | $2.00 | $0.10 | $2.50 (30m) / $5.00 (12h) | $10.00 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $4.00 in, $0.20 cache read, $5.00 (30m) / $10.00 (12h) write, $15.00 out. Reasoning billed as output. |
| OpenAI | `gpt-6.1-terra` | $1.00 | $0.05 | $1.25 (30m) / $2.50 (12h) | $5.00 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $2.00 in, $0.10 cache read, $2.50 (30m) / $5.00 (12h) write, $7.50 out. Reasoning billed as output. |
| OpenAI | `gpt-6-astra` | $10.00 | $1.00 | $12.50 (30m) / $25.00 (12h) | $50.00 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $20.00 in, $2.00 cache read, $25.00 (30m) / $50.00 (12h) write, $75.00 out. Reasoning billed as output. |
| OpenAI | `gpt-6-luna` | $0.10 | $0.01 | $0.125 (30m) / $0.25 (12h) | $0.50 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Short context (<=272K input). Long context (>272K): $0.20 in, $0.02 cache read, $0.25 (30m) / $0.50 (12h) write, $0.75 out. Reasoning billed as output. |
| OpenAI | `gpt-5.4-mini` | $0.75 | $0.075 | None (no write fee) | $4.50 | https://developers.openai.com/api/docs/pricing | 2026-12-08 | Max input 272K (400K context window); no >272K long-context tier. Pre-GPT-5.6 implicit caching has no separate cache-write charge. Reasoning billed as output. |
| Anthropic | `claude-opus-5-5` | $4.00 | $0.20 | $5.00 (5m) / $8.00 (1h) | $20.00 | https://platform.claude.com/docs/en/about-claude/pricing | 2026-12-08 | Cache read is 0.05x input. Full 1M context window at standard rates (no long-context surcharge). |
| Anthropic | `claude-sonnet-5-5` | $2.00 | $0.10 | $2.50 (5m) / $4.00 (1h) | $10.00 | https://platform.claude.com/docs/en/about-claude/pricing | 2026-12-08 | Cache read is 0.05x input. Full 1M context window at standard rates (no long-context surcharge). |
| Anthropic | `claude-haiku-5-5` | $0.10 | $0.01 | $0.125 (5m) / $0.20 (1h) | $0.50 | https://platform.claude.com/docs/en/about-claude/pricing | 2026-12-08 | Applies to prompts <=100K tokens. Prompts >100K tokens (counting input + cache read + cache write): $0.50 in, $0.05 cache read, $0.625 (5m) / $1.00 (1h) write, $2.50 out. |
| Anthropic | `claude-fable-5-2` | $8.00 | $0.20 | $10.00 (5m) / $16.00 (1h) | $40.00 | https://platform.claude.com/docs/en/about-claude/pricing | 2026-12-08 | Cache read is 0.025x input. Full 1M context window at standard rates (no long-context surcharge). |

All 11 requested models have published official API list prices; none of the 11 models are `UNPUBLISHED` (only `gpt-5.4-mini` has no separate cache-write fee because pre-GPT-5.6 models do not charge for cache writes). Existing non-vendor test entry `openai/gpt-oss-120b` in `config/pricing.yaml` remains an unverified assumption outside this vendor verification pass.

---

## Billing Rules & Service Tiers

### OpenAI / Codex

Sources:
- Pricing table & tiers: https://developers.openai.com/api/docs/pricing (read 2026-12-08)
- Reasoning token billing: https://developers.openai.com/api/docs/guides/reasoning (read 2026-12-08)
- Prompt caching & TTLs: https://developers.openai.com/api/docs/guides/prompt-caching (read 2026-12-08)
- Codex subscription vs API billing: https://learn.chatgpt.com/docs/pricing (read 2026-12-08)

1. **Reasoning tokens:** Reasoning tokens are not visible in the response text, occupy space in the context window, are reported under `usage.output_tokens_details.reasoning_tokens` (and included in `output_tokens`), and are **billed as output tokens** at the model's output rate. Using `reasoning.effort: "pro"` ("Pro mode") aggregates model work and bills those tokens at the selected model's standard token rates.
2. **Prompt caching (`gpt-6.*` vs `gpt-5.4-mini`):**
   - **GPT-5.6 and later (`gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-astra`, `gpt-6-luna`):** Cache writes cost **1.25x** uncached input for the default **30-minute (`"30m"`)** lifetime, or **2.5x** uncached input for a **12-hour (`"12h"`)** lifetime in the Responses API (not an additive surcharge; input tokens are billed at uncached, cached-read, or cache-write rate). Cache reads are **0.05x** on `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-sol`, and `gpt-6.1-terra`, and **0.1x** on `gpt-6-astra` and `gpt-6-luna`.
   - **Earlier models (`gpt-5.4-mini`):** Implicit caching only, with **no additional cache-write charge**; cached input tokens are billed at `$0.075/MTok` (0.1x input).
3. **Long-context surcharges:** For the GPT-6 family (`gpt-6.2-*`, `gpt-6.1-*`, `gpt-6-*`), requests with **>272K input tokens** are billed at **2x** short-context input and cache rates (cached read, 30m write, 12h write) and **1.5x** short-context output rate for the full request. `gpt-5.4-mini` has a 272,000 max input token limit (400K context window) and no long-context tier.
4. **Priority & service tiers:**
   - **Priority processing -> Fast mode:** OpenAI renamed *Priority processing* to **Fast mode** on July 30, 2026. Fast mode is priced at **2x Standard rates** (supported on all 7 listed OpenAI models).
   - **Batch API:** **50% off Standard rates** (all 7 models).
   - **Flex processing:** **50% off Standard rates** on `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-astra`, `gpt-6-luna`, and `gpt-5.4-mini` (beta winding down; **not supported** on `gpt-6.2-astra` or `gpt-6.2-sol`).
   - **Ultrafast mode:** On `gpt-6.2-astra` and `gpt-6.2-sol`, **3x Standard** promotional rate through February 28, 2027, and **6x Standard** starting March 1, 2027 (list). On `gpt-6-astra` and `gpt-6.1-sol`, **6x Standard**. Not listed for `gpt-6.1-terra`, `gpt-6-luna`, or `gpt-5.4-mini`.
   - **Background mode (discounted completion windows):** On `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, and `gpt-6-luna`, eligible background requests receive **30% off Standard** for a 2-hour completion window and **40% off Standard** for an 8-hour completion window.
   - **Data residency / FedRAMP / Private Inference:** Regional processing (data residency) endpoints for models released on or after March 5, 2026 incur a **+10% uplift**; FedRAMP endpoints incur **+10%**; Private Inference incurs **+40%**.
5. **Codex billing note:** ChatGPT/Codex subscription and credit billing (`learn.chatgpt.com/docs/pricing`) uses included plan allowances or credits (with no separate cache-write charge on credit billing, and no long-context surcharge on `gpt-6.1-sol` subscription usage). API-key sessions follow OpenAI API pricing above. Amber's `codex_cli` telemetry imputes USD cost at Standard API list prices.

### Anthropic

Sources:
- Model pricing & feature modifiers: https://platform.claude.com/docs/en/about-claude/pricing (read 2026-12-08)
- Model IDs & overview: https://platform.claude.com/docs/en/models/overview (read 2026-12-08)
- Public pricing page: https://claude.com/pricing (read 2026-12-08)

1. **Prompt caching multipliers:**
   - **5-minute cache write:** **1.25x** base input price.
   - **1-hour cache write:** **2x** base input price.
   - **Cache read (hit & refresh):** **0.025x** base input on `claude-fable-5-2` ($0.20/MTok); **0.05x** base input on `claude-opus-5-5` ($0.20/MTok) and `claude-sonnet-5-5` ($0.10/MTok); **0.1x** base input on `claude-haiku-5-5` ($0.01/MTok <=100K; $0.05/MTok >100K).
2. **Long-context surcharges:**
   - **`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-fable-5-2`:** Full **1M token context window at standard pricing** (no long-context surcharge).
   - **`claude-haiku-5-5`:** Prompts **over 100,000 input tokens** (counting uncached input + cache reads + cache writes) pay **5x** standard rates across all categories: **$0.50/MTok** input, **$0.05/MTok** cache read, **$0.625/MTok** 5m cache write, **$1.00/MTok** 1h cache write, and **$2.50/MTok** output.
3. **Service tiers & modifiers:**
   - **Batch API:** **50% discount** on input and output tokens across all four models (including both <=100K and >100K tiers on `claude-haiku-5-5`).
   - **Fast mode:** **2x Standard rates** on `claude-fable-5-2` ($16/MTok input, $80/MTok output) and `claude-opus-5-5` ($8/MTok input, $40/MTok output); prompt caching and data residency multipliers stack on top. Not available on `claude-sonnet-5-5`, `claude-haiku-5-5`, or with Batch API.
   - **Data residency (`inference_geo: "us"`):** **1.1x (+10%) multiplier** on all token categories (including Haiku 5.5 >100K prices). Global routing (`"global"`, default) uses standard pricing.
   - **Regional cloud endpoints:** Amazon Bedrock and Google Cloud (Google managed) regional/multi-region endpoints add a 10% premium over global endpoints (with independent partner price lists).
