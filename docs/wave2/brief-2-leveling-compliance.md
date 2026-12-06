# Brief 2: `mcp-bid-leveler` + `mcp-spec-compliance`

Branch `w2/2-leveling` from tag `wave1-done`. Read [README](README.md) first. Blueprint: §5.2, §4.5, §2.2,
and edge cases E-20, E-21, E-26, E-28, E-29 and E-44.

## You own
- `servers/mcp_bid_leveler/**`
- `servers/mcp_spec_compliance/**`
- optionally `servers/specialist_common/**` (a shared LLM client and replay cache for your two servers)
- `evals/test_t05_leveling_*.py`, `evals/test_t06_compliance_*.py`

## Inputs: do NOT wait for brief 1
Build against **hand-made** `ParsedDocument` instances. Construct them in your tests, or in
`servers/<yours>/tests/fixtures/`, from `fixtures/scenario_alpha.json` (vendors, line items, exclusions,
allowances, tech parameters and spec requirements). Each instance must validate against
`tools.schema.json#/$defs/ParsedDocument`. Put them in a `BlobStore` and pass their `sha256:` refs, exactly
as the real flow will. Never read brief 1's `fixtures/rendered/`.

## Build
1. **`level_bids`** is pure Python with integer USD:
   - line-item sum, and the printed total reconciled against it (`arithmetic_ok`, `arithmetic_delta`);
   - adders **only** from the cited Leveling Allowances (a missing allowance gives `MISSING_DATA`, never a
     guess);
   - the `scope_status` enum `INCLUDED_PRICED / INCLUDED_ZERO / EXCLUDED / MISSING / AMBIGUOUS`;
   - ranking, and `excluded[]` (NO_BID, and NOT_PREQUALIFIED for V-X).

   **`diff_revisions`** is deterministic and cited.
2. **`extract_quote`** combines a deterministic exclusion sweep over every block, footnotes included
   (`exclud`, `by others`, `not included`, `FOB factory`, `available at additional cost`, ...), with an LLM
   extraction behind an injectable `Extractor` Protocol.
   - The live implementation is Claude Sonnet 5.5 (`claude-sonnet-5-5`) structured output over
     block-IDed text, citing block IDs. Load the `claude-api` skill before writing it: no forced
     `tool_choice`, no Citations API combined with structured output, and `stop_reason` checked.
   - It uses a replay cache keyed by `sha256(model, system, messages, schema)`, so non-live tests run
     offline from recorded responses. Never hand-write a "recorded" response: record it with a live run.
   - Where the two disagree, the result is `AMBIGUOUS`.
   - Every field is cited, and LLM output is re-validated with Pydantic plus `validate_boundary`.
3. **`check_compliance`** compares typed parameters deterministically. The LLM only maps free-text vendor
   statements onto parameters, with citations.
   - Collect **all** cited values per parameter. More than one distinct value gives `conflict=true`
     (`EVIDENCE_CONFLICT`), and the stricter reading wins for eligibility.
   - Severity rules follow §5.2. `CRITICAL_NON_COMPLIANCE` means a dual citation: the spec clause plus the
     vendor evidence.

   **`extract_requirements`** gives typed `spec_requirements`, cached per spec revision.
4. Envelope `telemetry`: `llm_calls`, tokens and `cost_usd` from `config/pricing.yaml` (read-only).
   Confidence follows the §4.5 rule-composite formula.

## Done when (all automated)
- `evals/` checks against `ground_truth.json`, exact to $1:
  - V-A is leveled at **$1,304,700**, with Δ $54,000 flagged;
  - V-B Rev A is **$1,265,750** and Rev B **$1,318,350**;
  - V-C is **$1,329,000**;
  - V-X is excluded as NOT_PREQUALIFIED and V-D as NO_BID.
- V-B Rev A gives an R-02 CRITICAL (65 kA < 100 kA) with a spec citation and a vendor citation, plus an
  EVIDENCE_CONFLICT against the email's "per plans and specs". Rev B has no critical finding.
- The exclusion sweep alone recalls every exclusion in the scenario, with the LLM disabled.
- A guard test: every vendor, manufacturer or model string in any output appears in an input document.
- The MCP e2e tests for both servers are green (README rule 6). Live tests are marked `live`.
