# Wave 2: three disjoint worktrees

Base for every worktree: tag **`wave1-done`** on `main`. Each worker has its own git worktree and branch
(`w2/1-docs`, `w2/2-leveling`, `w2/3-schedule-connectors`). The coordinator merges them one at a time and
re-runs `make verify` after each merge.

## Rules for every worker (breaking one means the branch is rejected)

1. **Write only inside the paths your brief owns.** Never edit `packages/`, `apps/`, `config/`, any root file
   (`pyproject.toml`, `Makefile`, `conftest.py`, `README.md`, `PROGRESS.md`), or another brief's paths.
   You need something there? Stop and ask the coordinator.
2. **Frozen shared surfaces.** Use them as they are:
   - `amber_connectors_sdk.tools.register_tool` / `ToolOutcome` / `ToolFailure`: every MCP tool. A bare
     `@server.tool()` fails lint.
   - `amber_connectors_sdk.protocols.LedgeredConnector` (`act` / `lookup`, provider-side idempotency key).
   - `amber_connectors_sdk.blobs.BlobStore`: `sha256:<hex>` at `$AMBER_BLOB_DIR/<hex[:2]>/<hex>`.
     Every `artifact_id` and `*_ref` input resolves through it.
   - `amber_connectors_sdk.sandbox_mail.SandboxMail` and `amber_connectors_sdk.sqlite_actor.SqliteActor`.
   - Contracts in `packages/amber_schemas/src/amber_schemas/contracts/`. Tool names and in/out shapes come from
     `x-tool-registry`, and responses must pass `validate_boundary`.
3. **One workspace member per server:** `servers/<mcp_name>/pyproject.toml` (uv_build; deps on
   `amber-schemas`, `amber-connectors-sdk`, `mcp==2.3.0` with `[tool.uv.sources] … = { workspace = true }`),
   `src/<mcp_name>/` and `tests/`. Members are discovered by glob, so no root edit is needed.
4. **Do not commit `uv.lock`.** Run `uv sync --all-packages` locally, then `git checkout uv.lock` before you
   commit. The coordinator re-locks at merge.
5. **Tests.**
   - Unit and contract tests go in `servers/<name>/tests/`. They are collected by `make verify` and must
     not reference the oracle.
   - Tests that compare against `fixtures/ground_truth.json` go in **new** files under `evals/` with your
     brief's prefix.
   - Every test asserts real outputs or side effects (rows, bytes, envelopes). No mock-only tests.
   - Mark tests that hit the Anthropic API with `@pytest.mark.live`. `make verify` runs without them,
     against a replay cache.
6. **Every server must work standalone over Streamable HTTP.** It needs an e2e test with a real
   `mcp.Client` against a subprocess. That test asserts that the advertised schemas equal
   `contract_input_schema` / `contract_output_schema`, and that every response passes `validate_boundary`
   with `unexpected_nulls == []`.
7. **Invariants:**
   - async tools only;
   - deterministic Python for every number, date, total, percentile and ranking (the LLM never emits them);
   - never invent vendors, products or model numbers (every such string must trace to a source record);
   - runtime code never reads `ground_truth*.json`, `_anchors.json` or `fixtures/variants*`.
8. **Handback.** Last line: `BRANCH <name> HEAD <sha> | <exact test command> | <N passed / M failed>`, plus
   any frozen-surface change you need, as a request rather than an edit.

Before handback, run this from your worktree:
`uv sync --all-packages && .venv/bin/python scripts/lint_invariants.py && .venv/bin/python -m pytest -m "not live" servers/<yours> evals/<your prefix>*`.

Briefs: [1 docs + parser](brief-1-docs-parser.md) · [2 leveling + compliance](brief-2-leveling-compliance.md) ·
[3 schedule risk + connectors](brief-3-schedule-connectors.md)
