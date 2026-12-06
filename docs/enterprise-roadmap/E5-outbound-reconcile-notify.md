# E5: Approved outbound via official Gmail MCP, uncertain-send reconciliation, multi-turn mail, and official Slack/M365 MCP

Wave: **B (Starts after E1 + E2 + E3 land)**
Dependencies: **E1** (actor authority & mandates), **E2** (Gmail MCP ingestion & correlation), **E3** (Remote Streamable-HTTP MCP client + elicitation bridge)
Features covered: **17, 20, 21, 22, 23, 24, 64** (closes **C-10**, **C-11**)

## Owned files

- `servers/mcp_gmail/src/mcp_gmail/sender.py` (new)
- `servers/mcp_gmail/src/mcp_gmail/reconcile.py` (new)
- `servers/mcp_outlook/` (new official Microsoft 365 / Outlook MCP connector scaffold, Feature 17)
- `servers/mcp_notifications/` (new official Slack MCP + Teams notification & approval-link connector, Feature 24)
- `packages/amber_harness/src/amber_harness/outbound.py`
- `evals/test_e5_outbound_reconcile.py` (new)

## Problem statement

Official vendor Remote MCP servers (Google Gmail MCP `/mcp/v1`, Slack MCP, Microsoft 365 MCP) standardize transport, discovery, and interactive elicitation, eliminating bespoke OAuth/REST plumbing — but MCP transport alone does not guarantee idempotency across network timeouts or process crashes. Amber still must bind exact rendered packets to approval receipts and explicitly reconcile uncertain sends.

## Implementation plan

1. **Exact packet preview & approved sending via Official Gmail MCP (`sender.py`, `outbound.py`):**
   - Render immutable send/draft packets (exact `To`, `Cc`, `Subject`, `Body`, attachment SHA-256 + filenames, correlation headers) and hash them into the approval receipt.
   - Validate actor authority + project mandate (E1), persist `PREPARED` local effect record, and invoke the official Gmail MCP server (`https://gmailmcp.googleapis.com/mcp/v1` via E3's Remote MCP client, bridging MCP form elicitation to the approved receipt; support `/mcp/v1self` draft-only mode cleanly when configured). Store returned `provider_message_id` and `thread_id`.
2. **Explicit uncertain-send handling (`reconcile.py`):**
   - On timeout, transport error, or crash between `PREPARED` and commit, transition effect to `UNKNOWN_OUTCOME` and open an operator reconciliation item.
   - Never blindly resend on timeout. Never treat an empty Sent-folder MCP search as proof of non-delivery; only positive provider evidence (matching Message-ID / correlation marker in Sent) or explicit operator resolution closes `UNKNOWN_OUTCOME`.
3. **Multi-turn clarification, quote revisions, reminders, and escalation (`outbound.py`):**
   - Preserve `In-Reply-To` / `References` / `thread_id` across multi-turn clarifications, quote revisions, scheduled reminders, and escalations, requiring fresh approval whenever packet content changes.
4. **Official Slack MCP & Teams notifications (`servers/mcp_notifications/`):**
   - Connect to the official **Slack MCP Server** (`https://api.slack.com/`) via E3's Remote MCP client (with webhook fallback only if configured) to emit idempotent notifications on durable job transitions (approval needed, escalation, reconciliation required, completed) with deep links to Mission Control. Include Teams adapter interface.
5. **Official Microsoft 365 / Outlook MCP connector scaffold (`servers/mcp_outlook/`):**
   - Connect to Microsoft's official M365 / Agent 365 MCP Server (`https://learn.microsoft.com/`) behind the shared mail connector contract with offline MCP fixture tests, ready for live enablement after Gmail is proven.
6. **Provider fault test suite (`evals/test_e5_outbound_reconcile.py`):**
   - Test crash-after-MCP-accept, HTTP 504 timeout, duplicate inbound events, partial batch send failure, expired MCP credentials mid-send, elicitation rejection, and reconciliation resolution against mock Streamable-HTTP MCP servers.

## Acceptance criteria

- Every outbound email matches its approved rendered packet byte-for-byte; mutating recipient, body, or attachment invalidates the receipt.
- Simulated MCP send timeout enters `UNKNOWN_OUTCOME` with `0` blind resends; positive Sent-folder evidence resolves cleanly.
- Durable transitions emit exactly one Slack MCP notification per transition key.
- All crash/timeout/duplicate/partial-completion fault scenarios pass against deterministic MCP server fixtures.
- **Owner gate:** live two-mailbox Gmail MCP send, live Slack MCP workspace test, and live M365 MCP verification.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e5_outbound_reconcile.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
