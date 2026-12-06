# kaya-track01-blueprint

Build plan for **Amber Computer**, our Track 01 (Professional Division) entry in the Kaya AI Grand Challenge.

- **[IMPLEMENTATION_BLUEPRINT.md](IMPLEMENTATION_BLUEPRINT.md):** the master plan. Start here.
- `schemas/`
  - `harness.sql`: durable engine store.
  - `connectors.sql`: sandbox ERP, mail and schedule databases.
  - `envelope.schema.json`: the envelope returned by every tool (citation, confidence, HITL, cost telemetry).
  - `tools.schema.json`: input and output contracts for all 46 MCP tools on 11 servers; `x-tool-registry` maps each tool to its schemas.
- `fixtures/`
  - `scenario_alpha.json`: the flagship scenario, the single source of truth.
  - `ground_truth.json`: derived from the scenario; never hand-edit it.
- `tools/`
  - `compute_ground_truth.py`: the oracle.
  - `proto_idempotent_send.py`: the kill -9 prototype.
  - `smoke_inbound_mcp.py`: the MCP SDK smoke test (codegen models, then an MCPServer envelope, then jsonschema validation).
  - `estimate_cost.py`: the cost estimate (ESTIMATE).
  - `verify_blueprint.py`: runs every check.
- `research/`: raw notes from the four research workers, with source URLs.

## Verify

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-verify.txt && .venv/bin/python -I tools/verify_blueprint.py
```

Expect 8 PASS lines. If you edit `fixtures/scenario_alpha.json`, run `python tools/compute_ground_truth.py` first.
