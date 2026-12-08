# servers/

One directory per MCP server (plus a few libraries, listed below): `servers/<mcp_name>/` with its own `pyproject.toml`
(uv workspace member by glob; no root edits), `src/<mcp_name>/`, and `tests/` (collected by `make verify`).

Rules (enforced by `scripts/lint_invariants.py` and review):
- register every tool through `amber_connectors_sdk.tools.register_tool` (async, exact contracts, envelopes);
- no stdout logging; no reference to the ground-truth oracle (oracle comparisons live in `evals/`);
- specialists are stateless; connectors own their own system-of-record DB file.

## What is here

`Demo` means `scripts/demo.py` (and `make demo`) starts it. Ports are the ones in `config/servers.yaml`. The registry names (`mcp-...`) use hyphens; the folders use underscores.

| Folder | Registry name | Role | Port | In the demo |
|---|---|---|---|---|
| `mcp_doc_parser` | `mcp-doc-parser` | specialist | 8711 | yes |
| `mcp_bid_leveler` | `mcp-bid-leveler` | specialist | 8712 | yes |
| `mcp_spec_compliance` | `mcp-spec-compliance` | specialist | 8713 | yes |
| `mcp_schedule_risk` | `mcp-schedule-risk` | specialist | 8714 | yes |
| `mcp_email` | `mcp-email` | connector | 8721 | yes |
| `mcp_erp` | `mcp-erp` | connector | 8722 | yes |
| `mcp_vault` | `mcp-vault` | connector | 8723 | yes |
| `mcp_schedule` | `mcp-schedule` | connector | 8724 | yes |
| `mcp_vendor_intel` | `mcp-vendor-intel` | connector | 8726 | yes |
| `mcp_gmail` | `mcp-gmail` | connector (E2, 6 read-only tools) | 8731 (default; not in `servers.yaml`) | no |
| `mcp_notifications` | `mcp-notify` (contract only) | library: Slack, Teams and webhook notifier. It is not an MCP server. Port 8725 is reserved in `servers.yaml`. | none | no |
| `mcp_outlook` | none | library: Microsoft 365 mail connector scaffold (E5) | none | no |
| `mcp_enterprise_adapters` | none | library: Jira, Linear, Procore and other adapters behind the specialist registry (E9) | none | no |
| `specialist_common` | none | shared library: LLM clients, citations, money, confidence, guards | none | no |

The registry holds 61 tools on 12 entries (the inbound `amber-computer` server plus 11 MCP servers). The inbound server lives in `apps/amberd`, not here.
