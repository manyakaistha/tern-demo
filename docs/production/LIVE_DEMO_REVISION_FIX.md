# Live reliability demo revision evidence

The December 8 failure exposed a product bug in the bid-leveler's merge of live and deterministic extractions. The deterministic demo's award expectation remains intact.

## Failure and source evidence

The read-only evidence directory is `/home/manya/amber-live-49ef68c/var/live_runs/20261208-1722-isolated/`. Each model has a `results.json`, a sibling `<model>.log`, and a `runs/*demo*/` directory with the databases and model replay entries.

After the parked-outage restart, `reliability_demo.drive()` waits for the recovered bid-leveler ticket, acknowledges it, then requests `Approve V-B Rev B`. The recorded Sol, Terra, and Sonnet databases show the outage ticket as `APPROVED` by `script:alpha-reviewer`. The wait that times out is the subsequent Rev B award request. Each job instead has an open `Approve V-C Rev A` ticket and 41 succeeded nodes, one waiting node, and one pending node.

V-B's Rev B document says that it supersedes Rev A, changes the interrupting rating to 100 kAIC, and carries forward all other Rev A terms. The quote node therefore receives the current email, the Rev B PDF, and the prior quotation for those unchanged terms. Its stored `parsed_doc_refs` confirm that source order. The fixture copies in `evals/fixtures/live_demo_revision/` preserve those parsed sources and the original Sol, Terra, and Sonnet response entries.

`TableExtractor` already splits current and prior sources. It returns 100 kAIC, USD 1,294,350, and the unchanged technical terms. The live prompt asks for every distinct parameter value. All three recorded Rev B responses return both the current 100 kAIC statement and the historical 65 kAIC statement. Sol and Terra also return both revisions' price rows. The old `build_quote()` merge compared this historical evidence as if it were current. It reported `[100, 65]` as an evidence conflict. Compliance then correctly applied its stricter-reading rule and excluded V-B, leaving V-C as the recommendation.

This is legitimate historical extraction handled at the wrong revision boundary. `quote_versions.py` orders incoming quote artifacts, but does not decide which claims inside a current quote's carried-forward evidence remain effective. The Rev B artifact was accepted; arrival ordering did not cause this failure.

Haiku failed earlier, after step 5. Its recording has no Rev B response or specialist-outage ticket. Its requirement extraction represents R-08 as `owner witness test, 2 attendees, with 14 days' notice of the test date` and marks it critical. The vendor value is `owner witness test, 2 attendees`. The existing exact comparison reports critical non-compliance and offers no award. That separate extraction/comparison mismatch remains unresolved by this change.

The earlier V-A arithmetic escalation is supported by the source: the item sum is USD 1,182,400 and the printed total is USD 1,128,400. Likewise, the original V-B Rev A rating of 65 kAIC fails the required 100 kAIC. Those safety escalations remain valid.

## Change

`mcp_bid_leveler.revisions` contains the existing source partition and applies that boundary to both drafts before their ordinary comparison. The prior quotation can supply unchanged terms. Its prices and replaced technical values cannot create a current disagreement. Current-document conflicts still reach compliance, missing prior evidence stays missing, and original citation anchors remain verifiable.

No prompt, schema, artifact revision ordering, approval policy, or demo assertion changed. The three recorded-answer regression cases fail with `[100, 65]` when reconciliation is disabled. With reconciliation enabled, they return 100 kAIC. Terra and Sonnet pass compliance. Sol retains a separate witness-test wording clarification rather than silently treating it as agreement.

## Replay boundary

The original Terra and Sonnet recordings each contain five responses. Copies were replayed in fresh temporary directories with `AMBER_LLM_RECORD` unset, the original provider/model selected, and subscription CLIs replaced by commands that refuse cache misses. Both drivers passed step 12, including the recovered Rev B award, absent-primary delegation, stale and wrong-assignee refusals, and the backup's valid approval while ERP was down. Each database retained five outbound messages and zero purchase orders.

Neither recording contains a response to the later Rev C prompt. Terra misses key `eba3f6d0b5901788`; Sonnet misses `c45248ba4c272eee`. Both stop at `quote:V-B` because the replay-only CLI refuses that unrecorded request. These are partial replay verifications, not full demo passes.

Reproduce without changing the evidence directory:

```bash
uv run --all-packages python scripts/replay_live_demo.py \
  --recording /home/manya/amber-live-49ef68c/var/live_runs/20261208-1722-isolated/gpt-6.1-terra/runs/002-codex_cli-gpt-6.1-terra-low-demo-r1/replay \
  --out var/replay-terra-new
uv run --all-packages python scripts/replay_live_demo.py \
  --recording /home/manya/amber-live-49ef68c/var/live_runs/20261208-1722-isolated/claude-sonnet-5-5/runs/002-claude_code-claude-sonnet-5-5-demo-r1/replay \
  --out var/replay-sonnet-new
```

The helper copies the entries, removes recording and API-key environment settings, blocks fresh CLI calls, and writes the result plus failed-node details. The output directory must not exist.

## One fresh Terra run

The single authorized live demo used this one-row matrix:

```yaml
runs:
  - provider: codex_cli
    model: gpt-6.1-terra
    effort: low
```

Command, with the API-key variables unset:

```bash
uv run --all-packages python scripts/live_model_runs.py \
  --codex-home /home/manya/.local/share/amber/codex-home-isolated \
  --matrix var/live_demo_fix/terra.yaml --scenarios demo --repeats 1 \
  --max-usd-imputed 0.5 --concurrency 1 \
  --out var/live_demo_fix/terra-live-20261208-1821
```

The fresh Rev B model response again returned both 100 kAIC from `d1/b5` and 65 kAIC from `d2/b27`. The run therefore exercised the corrected revision merge with the original failure pattern. It passed all 14 demo steps and ended `SUCCEEDED`. Its database has five outbound messages and exactly one V-B draft PO at USD 1,300,850. Its proof reports zero repeated logical sends, zero committed effects without a consumed receipt, zero committed effects without a provider row, and zero provider rows without a ledger row.

The six real model calls completed without errors, invalid schemas, or usage limits. CLI stdout reports 137,843 uncached input tokens, 49,024 cache-read tokens, and 6,363 output tokens, totaling 193,230. The imputed list-price cost is USD 0.1721092. Spans, CLI stdout, and transcripts agree on every token category. The measured demo wall time is 177.004 seconds for this one run. This is execution evidence, not a performance comparison. The configured limits were CLI concurrency 1, 300 seconds per CLI call, and 900 seconds per specialist call and scripted state wait. The USD 0.5 limit is checked between runs.

The local result is `var/live_demo_fix/terra-live-20261208-1821/results.json`; the complete six-response recording is under its `runs/001-codex_cli-gpt-6.1-terra-low-demo-r1/replay/` directory. No other live demo was run.

The fresh Terra recording also passed a complete offline replay in a new world:

```bash
uv run --all-packages python scripts/replay_live_demo.py \
  --recording var/live_demo_fix/terra-live-20261208-1821/runs/001-codex_cli-gpt-6.1-terra-low-demo-r1/replay \
  --out var/live_demo_fix/terra-complete-replay
```

The replay ended `SUCCEEDED` after all 14 steps. Its usage log has six `replay_hit` events and no CLI calls, and its result has no failed nodes. This verifies the full replay path for one model. The original two-model recordings only verify through their documented missing Rev C boundary.


## Verification commands

```bash
uv sync --all-packages
uv run --all-packages python -m pytest -q evals/test_reliability_demo*.py evals/test_live_model_runs.py evals/test_disruption_suite.py
uv run --all-packages python -m pytest -q servers/mcp_bid_leveler/tests/test_extract_quote.py servers/mcp_bid_leveler/tests/test_scope_and_disagreement.py
uv run --all-packages python scripts/lint_invariants.py
```

The requested reliability-demo, live-runner, and disruption gate passed 34 tests. The additional extractor suite passed 49 tests. Invariant lint passed for 260 runtime files. The recorded-answer regression has six passing cases. Disabling `mcp_bid_leveler.extract.reconcile_revisions` in a separate Python process makes all three original recorded Rev B cases fail on `[100, 65]` rather than 100. No full pytest suite was run.


## Not verified

The original Terra and Sonnet recordings cannot complete Rev C because those responses were never recorded. Haiku's earlier R-08 mismatch is unresolved, and its recording has no Rev B or Rev C extraction. No fresh Sol, Haiku, or Sonnet live demo was authorized or run. The one fresh Terra run and its complete offline replay passed.
