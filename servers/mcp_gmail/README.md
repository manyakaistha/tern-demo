# mcp-gmail (E2, issue #36)

Durable Gmail ingestion for Amber: remote-Gmail-MCP client, durable sync, MIME/attachment ingestion, reply
correlation, quarantine, and read-only communication-history MCP tools. This package has no code path that sends,
modifies or deletes mail (only `search_threads`, `get_message`, `get_thread` are ever called; a test enforces it).

Run: `python -m mcp_gmail serve --db var/gmail.db --port 8731` (or `sync`). It is not in `config/servers.yaml` and the demo does not start it.
Environment: `AMBER_GMAIL_DB`, `AMBER_GMAIL_CLIENT_ID`, `AMBER_GMAIL_CLIENT_SECRET`, `AMBER_GMAIL_REDIRECT_URI`, `AMBER_GMAIL_TOKEN_KEY`,
`AMBER_GMAIL_CORRELATION_SECRET`, `AMBER_GMAIL_MCP_ENDPOINTS` (read in `__main__.py`; the token key also in `oauth.py`).

## Primary path: Google's official remote Gmail MCP server
`remote_client.py` speaks Streamable HTTP to `https://gmailmcp.googleapis.com/mcp/v1` (primary) falling back to
`/mcp/v1self`, with INJECTED user-delegated credentials (`SealedCredentials`: Fernet-encrypted in the connection
record, host-supplied `refresher`; no consent server here). Discovered tool names and the chosen endpoint are stored on
the connection. Health states: `CONNECTED`, `AUTH_EXPIRED`, `SYNC_ERROR`, `PAUSED` (an expired/rejected credential
pauses only that mailbox and records an alert). The MCP-SDK-specific part (`sdk_session`, auth detection) is isolated
behind the `McpSession`/`SessionOpener` seam so it can later sit on a shared remote-MCP client.

Docs used: https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server (endpoints, scopes, tool list) and
the per-tool pages `.../api/reference/mcp/tools_list/{search_threads,get_thread,get_message}`.

Assumptions the public docs do not establish (verify at the owner gate):
1. No tool exposes history ids / a change feed, so sync is poll-based: cursor = newest ingested `internalDate` (ms);
   each pass lists `query="after:<epoch>"` (minus a 1 day slack). Dedupe by `(mailbox_id, provider_message_id)` makes
   the overlap harmless. Mail whose `internalDate` is older than the watermark minus the slack (imports) needs a cursor reset.
2. `get_message(messageFormat="RAW")` returns `raw` as base64url RFC 822 (Gmail API convention; standard base64 tolerated).
   Attachments are read from the raw MIME (no attachment tool is listed).
3. `search_threads(view="THREAD_VIEW_IDS_ONLY")` returns `threads[].messages[].id`; otherwise `get_thread(MINIMAL)` enumerates.
4. Tool results are read from `structuredContent`, else the first text content parsed as JSON.
5. The docs list `gmail.readonly` + `gmail.compose` + `gmail.modify` as the server's required scopes; this adapter only
   needs read access but the consent screen is whatever the host's credential flow requests.

## Optional direct REST fallback
`oauth.py` (PKCE OAuth, refresh, revoke) + `GmailClient` in `sync.py` (Gmail REST with `history.list`, 404 bounded
resync, Pub/Sub wake-up) via the injectable `transport.HttpTransport`. Kept, tested, and clearly secondary.

## Modules
| module | role |
|---|---|
| `remote_client.py` | MCP source (primary), `SealedCredentials`, `McpSession` seam |
| `sync.py` | `MailSource` seam, initial/poll/history sync, buffer, quarantine resolution, event outbox |
| `store.py` | SQLite (WAL); message + blob + disposition commit in one transaction before the cursor moves |
| `mime_parser.py` | RFC822 -> sanitized text + attachments (sha256), `EMAIL_SPAN` citations verified against the raw blob |
| `correlate.py` | In-Reply-To / References / threadId / signed-header correlation; sender auth + vendor directory |
| `server.py` | six `gmail_*` MCP tools via `register_tool` |
| `mock_gmail_mcp.py`, `mock_gmail.py`, `transport.py` | test support: loopback Streamable-HTTP mock of the remote server; REST/OAuth mock; HTTP seam |

Not done here (owner gate): live connection to gmailmcp.googleapis.com with two dummy accounts, elicitation handling
(`/mcp/v1` form elicitation), Pub/Sub OIDC verification, sending mail.

Tests: `uv run --all-packages python -m pytest evals/test_e2_gmail_ingest.py -m "not live" -p no:cacheprovider`
