# E3: Versioned MCP interoperability, Remote MCP Client bridge, specialist registry, and Kaya readiness pack

Wave: **A (Start immediately)**
Dependencies: **None**
Features covered: **56, 57, 58, 62**

## Owned files

- `servers/specialist_common/`
- `packages/amber_connectors_sdk/src/amber_connectors_sdk/protocols.py`
- `packages/amber_connectors_sdk/src/amber_connectors_sdk/remote_mcp.py` (new)
- `packages/amber_connectors_sdk/src/amber_connectors_sdk/registry.py` (new)
- `docs/mcp_interoperability.md` (new)
- `evals/test_e3_mcp_interop.py` (new)

## Problem statement

Amber needs to operate cleanly both as an **MCP Server** (for Kaya and external agent hosts) and as a **Streamable HTTP MCP Client** (connecting directly to official vendor-hosted Remote MCP Servers like Google Workspace Gmail MCP, Slack MCP, Atlassian Rovo MCP, Linear MCP, and Microsoft 365 MCP without forcing bespoke OAuth/REST implementations for every app).

## Implementation plan

1. **Versioned MCP capability discovery (`protocols.py`, `docs/mcp_interoperability.md`):**
   - Publish explicit protocol version (`amber.mcp.v1`), tool capability metadata (side-effect class: `read_only`, `draft`, `external_send`, `commit`; required permission; idempotency semantics; reconciliation support), and backward-compatibility rules.
2. **Reusable Remote Streamable-HTTP MCP Client (`remote_mcp.py`):**
   - Build a standard Streamable HTTP MCP client supporting dynamic `tools/list` discovery, `tools/call` invocation, MCP Auth / bearer / user-delegated token headers, timeouts, and health checks.
   - Bridge **MCP form elicitation** (used by official servers such as Google's `/mcp/v1` Gmail MCP for sensitive actions) directly into Amber's HITL approval tickets so interactive confirmations stay durable and auditable.
3. **Authenticated service access & compatibility suite (`evals/test_e3_mcp_interop.py`):**
   - Enforce scoped bearer/service tokens on inbound and outbound MCP calls with scope verification and negative-auth contract tests.
4. **Specialist registration, schema validation, health checks, and trace propagation (`registry.py`, `servers/specialist_common/`):**
   - Support dynamic registration of both local specialists and remote vendor MCP servers with JSON Schema input/output validation, liveness/readiness health probes, circuit-breaker reporting, and `trace_id`/`span_id` propagation.
5. **Kaya interface readiness pack (`docs/mcp_interoperability.md`):**
   - Document exact MCP tool schemas, remote MCP connector catalog (official vendor docs/endpoints), event contracts, auth handshake, and compatibility test runner so an actual Kaya connection (Feature 62) can be enabled once Kaya confirms its production interface. Make zero fabricated claims about private Kaya endpoints.

## Acceptance criteria

- Remote Streamable-HTTP MCP client discovers tools, invokes read/write tools, handles MCP form elicitation by pausing for Amber HITL approval, and fails closed on auth/timeout errors against mock MCP server fixtures.
- Capability discovery returns versioned metadata for all registered tools and specialists.
- Invalid specialist output schema or failing health probe blocks routing cleanly; `trace_id` propagates end-to-end.
- **Owner/Kaya gate:** Feature 62 live connection awaits Kaya interface confirmation.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e3_mcp_interop.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
