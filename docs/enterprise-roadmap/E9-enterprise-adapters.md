# E9: Official Remote MCP integrations (Jira, Linear, Procore/ACC/SAP/NetSuite/P6) & controlled portal fallback

Wave: **C (Starts after E1 + E3 land)**
Dependencies: **E1** (scoped credentials & mandates), **E3** (Remote Streamable-HTTP MCP client & specialist registry)
Features covered: **59, 60, 61** (closes **C-11** trackers)

## Owned files

- `servers/mcp_enterprise_adapters/` (new package: `pyproject.toml`, `src/mcp_enterprise_adapters/base.py`, `construction.py`, `trackers.py`, `portal_fallback.py`, `server.py`)
- `evals/test_e9_enterprise_adapters.py` (new)

## Problem statement

Construction enterprises run heterogeneous systems of record (Procore, Autodesk ACC, SAP, NetSuite, Primavera P6), issue trackers (Atlassian Jira, Linear), and occasional legacy vendor portals without APIs. Rather than forcing custom OAuth apps and hand-rolled REST wrappers for every vendor, Amber should connect to **official Remote MCP Servers** via E3's Streamable HTTP MCP client whenever available, falling back to direct API adapters only where no official MCP server exists.

## Implementation plan

1. **MCP-first pluggable connector base (`base.py`):**
   - Wrap E3's Remote Streamable-HTTP MCP client with tenant/project scoping (E1), side-effect classification, idempotency/reconciliation hooks, and raw-source evidence capture.
2. **Official Jira & Linear Remote MCP integrations (`trackers.py`, Feature 60):**
   - **Atlassian Jira & Confluence:** Connect via the official **Atlassian Rovo Remote MCP Server** (`https://mcp.atlassian.com/v2/mcp`, per [Atlassian docs](https://support.atlassian.com/atlassian-ai-gateway/docs/get-started-with-the-atlassian-remote-mcp-server/)).
   - **Linear:** Connect via the official **Linear Remote MCP Server** (per [Linear MCP guide](https://linear.app/docs/mcp-server)).
   - Emit traceable, idempotent tickets/updates on durable job transitions (escalations, exceptions, capability gaps) without displacing the procurement system of record.
3. **Construction systems of record — MCP-first with API fallback (`construction.py`, Feature 59):**
   - Support customer-configured official/hosted MCP server endpoints for Procore (submittals/RFIs/commitments), Autodesk ACC, SAP/NetSuite (PO draft/issue/receipt), and Primavera P6 (activity dates/float), with typed mapping contracts and a direct API fallback interface only where a customer's system has no MCP server.
   - Provide deterministic offline Streamable-HTTP MCP / fixture harnesses for every connector.
4. **Controlled browser-portal fallback (`portal_fallback.py`, Feature 61):**
   - Bounded portal automation harness for legacy vendor portals lacking both MCP and REST APIs: explicit domain allowlist, logged-in session scope, pre-commit screenshot/DOM evidence capture, mandatory human approval receipt before commit, and `UNKNOWN_OUTCOME` reconciliation on post-click timeout (never blind retry).

## Acceptance criteria

- Jira (`mcp.atlassian.com/v2/mcp` fixture), Linear (MCP fixture), and construction connectors register cleanly in E3's registry, enforce E1 tenant/project scopes, and pass offline MCP contract + fault tests (429 rate limit, 503 outage, timeout -> `UNKNOWN_OUTCOME`, duplicate event).
- Jira/Linear connectors emit exactly one traceable ticket per durable transition key.
- Controlled portal fallback refuses unapproved domains, captures pre-commit evidence, blocks commit without an approval receipt, and never blindly retries an uncertain click.
- **Owner/Customer gate:** live MCP credentials/endpoints for Jira, Linear, Procore/ACC/SAP/NetSuite/P6, and live vendor portal testing.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e9_enterprise_adapters.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
