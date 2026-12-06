# E2: Official Gmail Remote MCP integration, durable inbox sync, MIME ingestion, correlation, and quarantine

Wave: **A (Start immediately)**
Dependencies: **None**
Features covered: **16, 18, 19, 25** (closes **C-01**)

## Owned files

- `servers/mcp_gmail/` (new package: `pyproject.toml`, `src/mcp_gmail/__init__.py`, `remote_client.py`, `sync.py`, `mime_parser.py`, `correlate.py`, `store.py`, `server.py`)
- `evals/test_e2_gmail_ingest.py` (new)

## Problem statement

Amber currently has no live Gmail connection or durable inbox ingestion worker. Rather than forcing a custom hand-rolled OAuth app + raw Gmail REST client for every deployment, Amber should integrate with **Google's official managed Remote Gmail MCP Server** (`https://gmailmcp.googleapis.com/mcp/v1` and `/mcp/v1self`, per [Google's official guide](https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server)) over **Streamable HTTP**, while Amber's harness provides the durable ingestion, deduplication, raw-source preservation, correlation, and quarantine guarantees that an MCP transport alone does not supply.

## Implementation plan

1. **Official Gmail Remote MCP client (`remote_client.py`):**
   - Connect over **Streamable HTTP** to the configured Gmail MCP endpoint (`https://gmailmcp.googleapis.com/mcp/v1` primary endpoint with MCP form elicitation support, or `/mcp/v1self` fallback when interactive elicitation is unavailable).
   - Pass standard user-delegated MCP/OAuth bearer credentials configured by the customer (without forcing Amber to build a custom OAuth consent server for basic MCP connections; keep an optional direct Gmail REST fallback interface only if a customer requires custom webhook/history APIs not exposed by the MCP toolset).
   - Track connection health states (`CONNECTED`, `AUTH_EXPIRED`, `SYNC_ERROR`, `PAUSED`) and discovered MCP toolsets.
2. **Durable incremental sync & deduplication (`sync.py`, `store.py`):**
   - Poll/sync threads and messages via the Gmail MCP tools (`search`, `get message`, `get thread`, `get attachment metadata`).
   - **Durability invariant:** persist normalized message + raw payload/attachments and deduplicate by `(mailbox_id, provider_message_id)` BEFORE advancing the sync cursor/checkpoint.
   - Recover from cursor reset or partial sync cleanly without duplicating already-ingested messages.
3. **MIME & attachment ingestion (`mime_parser.py`):**
   - Normalize text/plain, sanitized text/html, and PDF/XLSX/CSV/image attachments returned through the Gmail MCP server.
   - Store immutable raw source blobs with SHA-256 hashes and exact `EMAIL_SPAN` offsets so downstream citations point to the original message.
   - Isolate untrusted email content from system/policy instructions.
4. **Correlation, early-reply buffering, and quarantine (`correlate.py`):**
   - Correlate by `In-Reply-To`, `References`, `threadId`, project/job correlation markers, and authorized vendor directory (never trusting a raw spoofable `From` header alone).
   - Buffer unmatched early replies durably; route unrelated or ambiguous messages to a `quarantine` queue with explicit reason codes (`UNKNOWN_SENDER`, `AMBIGUOUS_JOB`, `CROSS_PROJECT_MISMATCH`).
5. **Communication history MCP/API surface (`server.py`):**
   - Expose read-only Amber MCP tools (`gmail_sync_status`, `gmail_list_messages`, `gmail_get_message`, `gmail_list_quarantine`, `gmail_assign_quarantine`, `gmail_project_history`) registered via `amber_connectors_sdk.tools.register_tool`.

## Acceptance criteria

- Against deterministic mock Streamable-HTTP Gmail MCP server fixtures: duplicate delivery, cursor reset, and restart mid-sync produce exactly one ingested message per `(mailbox_id, provider_message_id)`.
- Citations resolve back to raw message text and preserved attachments.
- Unrelated threads, spoofed senders, and ambiguous matches land in quarantine without mutating any job.
- Expired/revoked MCP credentials pause only that mailbox connection and record a health alert.
- **Owner gate (separate):** live connection test against `https://gmailmcp.googleapis.com/mcp/v1` with two dummy Gmail accounts.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e2_gmail_ingest.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
