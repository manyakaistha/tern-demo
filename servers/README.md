# servers/

One directory per MCP server (Wave 2+): `servers/<mcp_name>/` with its own `pyproject.toml`
(uv workspace member by glob; no root edits), `src/<mcp_name>/`, and `tests/` (collected by `make verify`).

Rules (enforced by `scripts/lint_invariants.py` and review):
- register every tool through `amber_connectors_sdk.tools.register_tool` (async, exact contracts, envelopes);
- no stdout logging; no reference to the ground-truth oracle (oracle comparisons live in `evals/`);
- specialists are stateless; connectors own their own system-of-record DB file.
