# MCP (Model Context Protocol) state of the art, as of 2026-11-24

Audience: engineers building (a) an MCP server exposing long-running, resumable procurement jobs and (b) a client/orchestrator calling several specialist MCP servers.

Conventions: every claim carries a URL. "[Inferred]" marks my own reasoning or code I did not run. "[Not verified]" marks things I could not confirm in primary sources this session. No code in this file was executed; snippets are adapted from the cited SDK docs.

---

## 0. Executive summary (read this first)

1. **The newest spec revision is `2026-07-28` (final, 2026-07-28).** It is a breaking, stateless redesign. It removes the `initialize` handshake, `Mcp-Session-Id`, the GET stream and `Last-Event-ID` resumability. It moves Tasks out of core into an extension. Sources: [changelog 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md), [release blog](https://blog.modelcontextprotocol.io/posts/2026-07-28/).
2. **Tasks exist, but changed twice.** Experimental in core in `2025-11-25` (SEP-1686). Replaced in `2026-07-28` by the official extension `io.modelcontextprotocol/tasks` (SEP-2663): server-directed, poll-based `tasks/get`, new `tasks/update`, no `tasks/result`, no `tasks/list`. Sources: [2025-11-25 tasks](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/tasks.md), [Tasks extension overview](https://modelcontextprotocol.io/extensions/tasks/overview.md).
3. **Official Python SDK `mcp` 2.3.0 (2026-10-02) does NOT implement the Tasks extension.** The 1.x experimental tasks API is removed in 2.x. Sources: [Python SDK what's new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md), [releases](https://github.com/modelcontextprotocol/python-sdk/releases).
4. **Standalone FastMCP 4.2.5 (2026-11-23) does implement it**, via the optional `fastmcp-tasks` package and `@mcp.tool(task=True)`. Sources: [FastMCP 4 notes](https://gofastmcp.com/development/v4-notes.md), [FastMCP releases](https://github.com/PrefectHQ/fastmcp/releases).
5. **The Anthropic Messages API MCP connector supports only tool calls**, so Tasks (and elicitation/MRTR) are not available through it. Source: [MCP connector docs](https://platform.claude.com/docs/en/agents-and-tools/mcp-connector).
6. **Design recommendation [Inferred]:** build the procurement job API as explicit job-handle tools (`start_*`, `get_job`, `cancel_job`, resource_link results) that work on every client and every spec era. Optionally layer the Tasks extension on top (FastMCP 4 + `fastmcp-tasks`) for clients that support it.

---

## 1. Spec revisions and what changed

Revisions I found, newest first. Only these are confirmed from primary pages.

### 1.1 `2026-07-28` (final 2026-07-28)
Source: [changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md); summary [blog post](https://blog.modelcontextprotocol.io/posts/2026-07-28/). Major changes:
- **No protocol sessions**, no `Mcp-Session-Id`; list endpoints must not vary per connection. Cross-call state uses explicit server-minted handles passed as ordinary tool arguments (SEP-2567).
- **Stateless**: no `initialize`/`notifications/initialized`. Every request carries `_meta["io.modelcontextprotocol/protocolVersion"]` and `["io.modelcontextprotocol/clientCapabilities"]` (clients SHOULD add `clientInfo`). New mandatory `server/discover` RPC (SEP-2575).
- **`subscriptions/listen`** replaces the HTTP GET endpoint and `resources/subscribe`/`unsubscribe`. Opt in to `toolsListChanged`, `promptsListChanged`, `resourcesListChanged`, `resourceSubscriptions`.
- **Removed**: `ping`, `logging/setLevel`, `notifications/roots/list_changed`. SSE `Last-Event-ID` resumability and redelivery removed: a broken response stream loses the in-flight request and the client must re-issue it with a new request ID.
- **Tasks moved to extension** `io.modelcontextprotocol/tasks` (SEP-2663).
- **Multi Round-Trip Requests (MRTR, SEP-2322)** replace server-initiated `roots/list`, `sampling/createMessage`, `elicitation/create`. Results carry a required `resultType` (`"complete"` | `"input_required"`, plus `"task"` from the Tasks extension).
- Minor: OTel trace context in `_meta` (SEP-414); deterministic `tools/list` order; `Mcp-Method`/`Mcp-Name` headers and `x-mcp-header` (SEP-2243); `ttlMs`/`cacheScope` on list/read results (SEP-2549); resource-not-found now `-32602`; `iss` validation (SEP-2468); `application_type` in DCR (SEP-837); `inputSchema`/`outputSchema` allow any JSON Schema 2020-12 keywords and `structuredContent` may be any JSON value (SEP-2106); error codes `-32020..-32099` reserved for MCP (`HeaderMismatch -32020`, `MissingRequiredClientCapability -32021`, `UnsupportedProtocolVersion -32022`).
- **Deprecated** (SEP-2577, SEP-2596, PR 2858): Roots, Sampling, Logging; HTTP+SSE transport; `includeContext` `thisServer`/`allServers`; OAuth Dynamic Client Registration (prefer Client ID Metadata Documents). Minimum 12-month deprecation window.
- Compatibility: "The changes are breaking" per the [search summary](https://blog.modelcontextprotocol.io/posts/2026-07-28/); Python/TS/Go/C# Tier-1 SDKs support it at release, Rust in beta ([release blog](https://blog.modelcontextprotocol.io/posts/2026-07-28/)).

### 1.2 Post-2026-07-28 draft
The [draft changelog](https://modelcontextprotocol.io/specification/draft/changelog) shows only small items so far: Client ID Metadata Document reference bumped to `draft-ietf-oauth-client-id-metadata-document-03`, and restoring optional `_meta` on several MRTR-related param types (issue #3468). I found no newer dated revision than 2026-07-28 [Not verified beyond the draft changelog and one search].

### 1.3 `2025-11-25`
Source: [changelog](https://modelcontextprotocol.io/specification/2025-11-25/changelog). Major: OIDC Discovery for auth-server discovery; icons metadata (SEP-973); incremental scope consent via `WWW-Authenticate` (SEP-835); tool-name guidance (SEP-986); enum schema for elicitation (SEP-1330); **URL-mode elicitation** (SEP-1036); **tool calling in sampling** (SEP-1577); Client ID Metadata Documents (SEP-991); **experimental Tasks** (SEP-1686). Minor: stderr may be used for all stdio logging; Origin validation returns 403; input validation errors should be Tool Execution Errors, not protocol errors (SEP-1303); **SSE polling/server-initiated disconnect (SEP-1699)**; PRM discovery aligned to RFC 9728 with optional `WWW-Authenticate` (SEP-985); defaults in elicitation schemas (SEP-1034); JSON Schema 2020-12 default dialect (SEP-1613); SDK tiering (SEP-1730).

### 1.4 `2025-06-18`
I only fetched its [Tools page](https://modelcontextprotocol.io/specification/2025-06-18/server/tools.md), which already contains `outputSchema`, `structuredContent` (object only), `resource_link` results, and the two error mechanisms. I did not fetch its changelog, so I will not list its other changes [Not verified].

### 1.5 Practical consequence: two protocol "eras"
Python SDK docs name them: **handshake era** (up to 2025-11-25) and **modern era** (2026-07-28). `Client(mode="auto")` probes `server/discover` and falls back to `initialize`. Source: [Python SDK protocol versions](https://py.sdk.modelcontextprotocol.io/protocol-versions/index.md). Many deployed clients (Claude Desktop, Claude Code, third-party hosts) may still speak the handshake era [Inferred], so a new server should serve both. SDK 2.x and FastMCP 4 do this on one server ([whats-new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md), [FastMCP 4](https://gofastmcp.com/development/v4-notes.md)).

---

## 2. Tools

Source for all of this section unless noted: [2026-07-28 Tools spec](https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md).

- **Definition fields**: `name`, `title`, `description`, `icons`, `inputSchema` (valid JSON Schema object, default dialect 2020-12; no-arg tools use `{"type":"object","additionalProperties":false}`), optional `outputSchema`, optional `annotations`. Names: 1-128 chars, `[A-Za-z0-9_.-]`, unique per server. Aggregating clients SHOULD prefix to disambiguate; server `name` is not guaranteed unique.
- **Structured output**: result has `content` (unstructured) and `structuredContent` (any JSON value in 2026-07-28; object only in [2025-06-18](https://modelcontextprotocol.io/specification/2025-06-18/server/tools.md)). A tool returning structured content SHOULD also put serialized JSON in a TextContent block. If `outputSchema` is present, servers MUST conform and clients SHOULD validate.
- **Annotations** (all are hints; clients MUST treat as untrusted unless from a trusted server): `title`, `readOnlyHint` (default false), `destructiveHint` (default true), `idempotentHint` (default false), `openWorldHint` (default true). Defaults and wording from the [2025-11-25 schema](https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/schema/2025-11-25/schema.ts) as summarised by the fetch tool; I did not re-read these in the 2026-07-28 schema page [Not verified for 2026]. [Inferred] For procurement: mark lookups `readOnlyHint: true`; mark `place_order`/`approve_po` `destructiveHint: true`, and still gate them with human approval, because hints are not security controls.
- **Two error channels**:
  - *Protocol errors* (JSON-RPC `error`): unknown tool, malformed request, server error, e.g. `-32602`.
  - *Tool execution errors* (`result.isError: true` with text content): API failures, **input validation errors**, business-logic errors. Clients SHOULD feed these to the model for self-correction. (Input-validation-as-tool-error was clarified in 2025-11-25, SEP-1303, per [changelog](https://modelcontextprotocol.io/specification/2025-11-25/changelog).)
- **Resource links** in results: `{"type":"resource_link","uri":...,"name":...,"mimeType":...}`; "not guaranteed to appear in `resources/list`". Good fit for returning a large job artifact by reference instead of inline.
- **Stateful tools**: spec guidance is explicit handles (`create_basket` -> `basket_id`), validate caller authorization against the handle on every call, state retention in the tool description, and return a tool execution error for expired handles.
- **Python SDK v2 validation behavior**: the return value is validated against the output schema before leaving the server; on failure the client gets `is_error=True` with "Error executing tool ..." and the server logs a `ValidationError` ([structured output docs](https://py.sdk.modelcontextprotocol.io/servers/structured-output/index.md)). v2.1.0: tools annotated to return content blocks no longer advertise `outputSchema` unless `structured_output=True`; v2.2.0: `$ref`s in `outputSchema` resolve within that schema only; v2.3.0: explicit `structuredContent: null` is validated ([releases](https://github.com/modelcontextprotocol/python-sdk/releases)).

---

## 3. Long-running work

### 3.1 Progress
[Progress spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/progress.md): client puts `_meta.progressToken` (string or int, unique among active requests) in the request; server MAY send `notifications/progress` `{progressToken, progress, total?, message?}`; `progress` MUST increase; notifications stop on completion. On Streamable HTTP in 2026-07-28 progress flows only on the SSE response stream of the originating request ([transport spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md)). Python: `await ctx.report_progress(progress, total=None, message=None)` server-side; `progress_callback=` per `call_tool` client-side ([progress docs](https://py.sdk.modelcontextprotocol.io/handlers/progress/index.md)).

### 3.2 Cancellation and timeouts
[Cancellation spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation.md): on **Streamable HTTP, closing the SSE response stream is the cancellation signal** (server MUST treat disconnect as cancel); on **stdio the client MUST send `notifications/cancelled`** with the request ID. Implementations SHOULD set timeouts on all requests, MAY reset the clock on progress, SHOULD always enforce a maximum, and SDKs SHOULD allow per-request configuration. Python SDK v2: when a client request times out, the server-side handler is now actually cancelled ([whats-new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md)).
Consequence [Inferred]: a job that must outlive the caller's connection MUST NOT be tied to the request lifetime. Run it in a worker and treat the request as only "start" or "wait".

### 3.3 Tasks, `2025-11-25` experimental core (SEP-1686)
Source: [2025-11-25 Tasks spec](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/tasks.md).
- Capability `tasks` negotiated at `initialize` (`tasks.list`, `tasks.cancel`, `tasks.requests.tools.call`). Per tool, `execution.taskSupport` in `tools/list` = `"forbidden"` (default) | `"optional"` | `"required"`.
- Requestor adds `params.task: {ttl}` to `tools/call`. Server immediately returns `CreateTaskResult` `{task:{taskId,status:"working",statusMessage,createdAt,lastUpdatedAt,ttl,pollInterval}}`.
- Poll `tasks/get`; fetch the real result via `tasks/result` (blocks until terminal, returns exactly what the underlying request would have returned, including `isError` results and JSON-RPC errors); `tasks/list` (paginated); `tasks/cancel` (rejects terminal tasks with `-32602`); optional `notifications/tasks/status`.
- Status values: `working`, `input_required`, `completed`, `failed`, `cancelled`. Valid transitions: `working` -> any; `input_required` -> `working`/terminal; terminals are final. A tool result with `isError: true` puts the task in `failed`.
- `ttl` (ms from creation; receiver may override; `null` = unlimited); after TTL the receiver MAY delete task and results regardless of status. `pollInterval` is a suggestion.
- **Needs input**: task moves to `input_required`; client "SHOULD preemptively call `tasks/result`", over which the server sends `elicitation/create` / sampling requests tagged `_meta["io.modelcontextprotocol/related-task"]`.
- Security: tasks MUST be bound to the authorization context if present; otherwise task IDs must be cryptographically random.

### 3.4 Tasks, `2026-07-28` extension `io.modelcontextprotocol/tasks` (SEP-2663)
Sources: [extension overview](https://modelcontextprotocol.io/extensions/tasks/overview.md), [site](https://tasks.extensions.modelcontextprotocol.io), [schema.ts 2026-07-28](https://raw.githubusercontent.com/modelcontextprotocol/ext-tasks/main/schema/2026-07-28/schema.ts), [repo](https://github.com/modelcontextprotocol/ext-tasks) (status: 2026-07-28 stable, draft in development).
- **Negotiation**: client lists `io.modelcontextprotocol/tasks` under `extensions` in its per-request `clientCapabilities`; server advertises it in `server/discover`. A server MUST NOT return a task to a client that did not declare it; it either blocks for a normal result or errors (`-32021` MissingRequiredClientCapability for task-required servers).
- **Server-directed**: the *server* decides per request whether to create a task; no per-request `task` param, no per-tool flag. Clients must handle polymorphic results. Currently only `tools/call` is task-augmented.
- **Creation**: `CreateTaskResult = Result & Task & {resultType:"task"}`. The task is durably created before the response is sent. Fields (schema.ts): `taskId`, `status`, `statusMessage?`, `createdAt`, `lastUpdatedAt`, `ttlMs: number|null`, `pollIntervalMs?` (note: renamed from `ttl`/`pollInterval` in 2025-11-25).
- **Polling**: `tasks/get {taskId}` returns a `DetailedTask` union: `working`; `input_required` + `inputRequests`; `completed` + `result` (what the synchronous call would have returned); `failed` + `error` (JSON-RPC error object); `cancelled`. **There is no `tasks/result` and no `tasks/list`** in the extension (list removed so callers cannot enumerate others' tasks).
- **Needs input**: status `input_required`, `tasks/get` includes an `inputRequests` map (elicitation etc.). Client answers via **`tasks/update {taskId, inputResponses}`** (empty ack; unknown/satisfied keys ignored; partial responses allowed, task stays `input_required` until all arrive). Then status returns to `working`.
- **Cancel**: `tasks/cancel {taskId}` -> empty result; cooperative, the task may still end in another terminal status.
- **Notifications**: optional `notifications/tasks` (full task state) via `subscriptions/listen` with `taskIds`. Polling is the default.
- **Retention**: `ttlMs` bounds retention; exact post-TTL `tasks/get` behavior and auth-identity binding are not described on the overview page [Not verified; read `specification/` in ext-tasks before relying on them].
- **Task IDs** must resist enumeration and "may act as bearer tokens" ([site](https://tasks.extensions.modelcontextprotocol.io)).

Illustrative wire shapes for the extension (field names from schema.ts; values invented by me [Inferred]):

```json
// tools/call -> server decides it is long-running
{ "resultType": "task", "taskId": "t_9c1f...", "status": "working",
  "createdAt": "2026-11-24T10:00:00Z", "lastUpdatedAt": "2026-11-24T10:00:00Z",
  "ttlMs": 86400000, "pollIntervalMs": 5000 }

// tasks/get while waiting on a human
{ "resultType": "complete", "taskId": "t_9c1f...", "status": "input_required",
  "inputRequests": { "approve_po": { "method": "elicitation/create",
     "params": { "mode": "form", "message": "Approve PO #123 for $48,200?",
       "requestedSchema": { "type":"object",
         "properties": { "approved": {"type":"boolean"} }, "required":["approved"] } } } } }

// tasks/update
{ "method": "tasks/update", "params": { "taskId": "t_9c1f...",
  "inputResponses": { "approve_po": { "action": "accept", "content": { "approved": true } } } } }
```

### 3.5 SDK support for Tasks (as of 2026-11-24)

| SDK / version | Tasks status | Source |
|---|---|---|
| Python `mcp` 1.x (latest 1.30.0, 2026-09-07) | Experimental 2025-11-25-style tasks API (`server.experimental.enable_tasks()`, `ServerTaskContext`, `run_task()`); docs mark it deprecated, to be removed in 2.0. First 1.x version that shipped it: [Not verified] | [experimental tasks server docs](https://py.sdk.modelcontextprotocol.io/experimental/tasks-server/index.md) (search result) |
| Python `mcp` 2.0.0 - 2.3.0 | **Not implemented.** Experimental API removed; extension listed as known gap in v2.2.0 notes | [whats-new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md), [releases](https://github.com/modelcontextprotocol/python-sdk/releases) |
| FastMCP (PrefectHQ) 4.2.5 | **Implemented** via `fastmcp-tasks` (Docket-backed; in-memory single-process default, Redis/Valkey for restart/multi-worker survival) | [v4 notes](https://gofastmcp.com/development/v4-notes.md) |
| TypeScript `@modelcontextprotocol/server`/`client` v2 | README does not mention tasks. The ext-tasks repo ships `@modelcontextprotocol/ext-tasks` including "2025-11-25 Tasks receiver support" | [TS SDK](https://github.com/modelcontextprotocol/typescript-sdk), [ext-tasks](https://github.com/modelcontextprotocol/ext-tasks) |
| Claude (Messages API connector) | Tool calls only; no Tasks | [connector docs](https://platform.claude.com/docs/en/agents-and-tools/mcp-connector) |
| Other hosts | See the [extension client matrix](https://modelcontextprotocol.io/extensions/client-matrix.md); not fetched [Not verified] | |

### 3.6 MRTR: how a (non-task) tool asks for input in 2026-07-28
[MRTR spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr.md). The server returns `{"resultType":"input_required","inputRequests":{key: ElicitRequest|CreateMessageRequest|ListRootsRequest},"requestState":"<opaque>"}` from `tools/call`, `prompts/get` or `resources/read`. The client collects answers and **retries the same call with a new JSON-RPC id**, adding `inputResponses` and echoing `requestState` verbatim. At least one of `inputRequests`/`requestState` must be present. Servers MUST NOT request capabilities the client did not declare. **`requestState` is attacker-controlled input**: if it influences authorization or business logic, protect integrity (HMAC/AEAD), bind to principal, short expiry, request digest; single-use needs server-side enforcement. Python SDK: `MCPServer` seals/verifies `request_state` automatically; the low-level `Server` does not ([MRTR docs](https://py.sdk.modelcontextprotocol.io/handlers/multi-round-trip/index.md)).

---

## 4. Elicitation, sampling, roots, resources

- **Elicitation** ([2026-07-28 spec](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation.md)): delivered inside `InputRequiredResult.inputRequests` (MRTR). **Form mode**: flat object, primitive properties only (string with `minLength`/`maxLength`/`format` in `email|uri|date|date-time`; number/integer with `minimum`/`maximum`; boolean; single/multi-select enums with optional titles; `default` allowed). **URL mode** for anything sensitive; out-of-band, client never sees the data. Servers MUST NOT collect passwords/API keys/payment credentials via form mode. Response actions: `accept` (+`content` for form), `decline`, `cancel`. URL-mode completion is learned by retrying (the `notifications/elicitation/complete` notification and `elicitationId` were removed in 2026-07-28). Client declares `elicitation: {form:{}, url:{}}` in per-request capabilities.
  - [Inferred] For procurement approvals, use form mode for "approve/reject + reason" and URL mode when an approval needs a corporate SSO page or a payment credential.
- **Sampling**: server asks the client's LLM for a completion. Tool-calling in sampling added 2025-11-25 (SEP-1577). **Deprecated in 2026-07-28** (SEP-2577): "integrate directly with LLM provider APIs instead" ([changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md)). FastMCP 4 removed `ctx.sample()` ([v4 notes](https://gofastmcp.com/development/v4-notes.md)). Do not design around it.
- **Roots**: deprecated in 2026-07-28; pass directories/URIs as tool arguments or server config instead (same changelog).
- **Resources**: `resource_link` in tool results (see section 2); `resources/read` may return `InputRequiredResult`; list/read results carry `ttlMs`/`cacheScope`; not-found is `-32602`. **Subscriptions**: in 2026-07-28, open a `subscriptions/listen` POST stream with `resourceSubscriptions` and receive `notifications/resources/updated` ([transport spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md)); in earlier eras `resources/subscribe` + the GET stream. Resource *templates* (URI templates): the Python docs have a [URI templates page](https://py.sdk.modelcontextprotocol.io/servers/uri-templates/), but I did not read the spec page this session [Not verified]. Python v2.3.0 adds `MCPServer(subscriptions=False)` to disable listen streams.
- **Pattern [Inferred]**: expose each job's report as a resource such as `procurement://jobs/{job_id}/report`, return a `resource_link` from `get_job` when finished, and have orchestrators fetch it by URI so huge payloads stay out of the model context.

---

## 5. Transports and auth

### 5.1 stdio vs Streamable HTTP
- **stdio**: local subprocess; log to **stderr only**, stdout is the protocol channel ([debugging guide](https://modelcontextprotocol.io/docs/2026-07-28/tools/debugging.md)). Cancellation needs explicit `notifications/cancelled`. Auth SHOULD NOT follow the HTTP spec; take credentials from the environment ([auth spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/index.md)).
- **Streamable HTTP, 2026-07-28** ([spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md)): one endpoint (e.g. `/mcp`), POST only; each message is its own POST with `Accept: application/json, text/event-stream`; server replies with one JSON object or a request-scoped SSE stream; required headers `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name` (for `tools/call`/`resources/read`/`prompts/get`); server MUST validate `Origin` (403 on bad), SHOULD bind localhost when local; GET/DELETE -> 405; `Mcp-Session-Id` ignored; `Last-Event-ID` ignored; **streams are not resumable**; send `X-Accel-Buffering: no` on SSE; keep-alive comments on long streams.
- **Streamable HTTP, <= 2025-11-25**: `Mcp-Session-Id` sessions (DELETE to end), standalone GET SSE stream, server requests on SSE, `Last-Event-ID` resumption, SEP-1699 server-initiated disconnect + polling ([2025-11-25 changelog](https://modelcontextprotocol.io/specification/2025-11-25/changelog)). Python v2.2.0: idle legacy sessions expire after 30 min, cap 10,000 ([releases](https://github.com/modelcontextprotocol/python-sdk/releases)).
- **Implication for resumable jobs [Inferred]**: transport-level resumability is gone in the newest revision. Resumability must live in your application (job id + durable state + poll/resource fetch), or in the Tasks extension (task id, `ttlMs`), not in `Last-Event-ID`.
- HTTP+SSE (2024-11-05) transport is Deprecated; the Claude Code docs say `--transport sse` is deprecated too ([Claude Code MCP docs](https://code.claude.com/docs/en/mcp)).

### 5.2 Authorization (HTTP transports)
Source: [2026-07-28 authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/index.md). Auth is optional. The MCP server is an **OAuth 2.1 resource server**; it MUST implement **Protected Resource Metadata (RFC 9728)** (clients use it to discover the authorization server; `WWW-Authenticate: Bearer resource_metadata="...", scope="..."` on 401); authorization server must offer RFC 8414 or OIDC Discovery metadata. Clients MUST send `resource` (RFC 8707) in auth and token requests; servers MUST validate the token audience is themselves and MUST NOT accept or forward other tokens (no token passthrough). Bearer token in the `Authorization` header on every request, never in the query string. Insufficient scope -> `403` with `error="insufficient_scope"` and the full required `scope`; clients do step-up with scope union. Client registration: Client ID Metadata Documents preferred; DCR deprecated; pre-registration allowed. Clients MUST validate `iss` (RFC 9207) before redeeming the code. Python SDK: `/run/authorization/` and `/client/oauth-clients/` pages exist ([index](https://py.sdk.modelcontextprotocol.io/)); v2.2.0 validates the AS issuer on all discovery paths.
- [Inferred] Bind job ownership to the token `sub` and check it on every `get_job`/`cancel_job`/resource read, as both the Tools spec ("a handle is a name, not a capability") and the Tasks spec require.

---

## 6. Python SDKs

### 6.1 Which package and version

| Package | Latest I verified | Notes |
|---|---|---|
| **`mcp`** (official) | **2.3.0** (2026-10-02), Python >=3.10; 2.0.0 GA 2026-07-28; 1.x line at 1.30.0 (2026-09-07), maintenance only | [PyPI](https://pypi.org/project/mcp/), [releases](https://github.com/modelcontextprotocol/python-sdk/releases) |
| **FastMCP** (standalone, PrefectHQ) | **4.2.5** (2026-11-23); 4.2 needs Python >=3.11 (3.10 stays on 4.1.x) | [releases](https://github.com/PrefectHQ/fastmcp/releases), [v4 notes](https://gofastmcp.com/development/v4-notes.md) |
| FastMCP 2.x / 3.x | Superseded. "Most FastMCP 3 servers upgrade unchanged" to 4. I did not verify the final 2.x/3.x version numbers [Not verified] | [v4 notes](https://gofastmcp.com/development/v4-notes.md) |

Breaking changes in `mcp` v2 vs 1.x ([whats-new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md), [migration](https://py.sdk.modelcontextprotocol.io/migration/)): `FastMCP` class renamed **`MCPServer`** (`from mcp.server import MCPServer`; old import path removed, `mcp.server.fastmcp` points to the migration guide); `ctx: Context` parameter replaces `get_context()`; protocol types split into `mcp_types` (still importable as `mcp.types`) with snake_case field names; `mount_path` removed; `port=` no longer a constructor arg; `streamable_http_client` no longer takes `headers=`/`timeout=` (put them on an `httpx2.AsyncClient`); `Client` is the primary client, `ClientSession` is low-level (`client.session`). v2.3.0 requires `httpx2>=2.10.0`.

**Recommendation [Inferred]:**
- Server baseline: `mcp>=2.3,<3` (`MCPServer`), job-handle pattern (6.3). Pin the upper bound; v2 is only months old and broke imports.
- If you want the Tasks extension on the server today: FastMCP 4.2.x with `fastmcp[tasks]`. Verify your target clients actually support the extension first (client matrix).
- If you must support an old 1.x consumer library, cap `mcp>=1.28,<2` ([whats-new](https://py.sdk.modelcontextprotocol.io/whats-new/index.md)).

### 6.2 Server tool with Pydantic output schema (official SDK v2)
Adapted from [structured output docs](https://py.sdk.modelcontextprotocol.io/servers/structured-output/index.md). A `BaseModel` return annotation becomes the `outputSchema`; no `result` wrapper is added; `structured_content` holds the fields and `content` holds the same JSON as text. `Field(description=...)` flows into the schema. I did not run this.

```python
# pip install "mcp>=2.3,<3"
from pydantic import BaseModel, Field
from mcp.server import MCPServer
from mcp.types import ToolAnnotations  # [Inferred] location; same model as spec ToolAnnotations

mcp = MCPServer("procurement")

class Quote(BaseModel):
    supplier_id: str
    unit_price: float = Field(description="Price per unit in `currency`.")
    currency: str = Field(description="ISO 4217 code.")
    lead_time_days: int

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))  # [Inferred] kwarg name
def get_quote(sku: str, quantity: int) -> Quote:
    """Fetch the best current quote for a SKU."""
    return Quote(supplier_id="acme", unit_price=12.5, currency="USD", lead_time_days=9)

# stdio:  mcp.run()           (never print() to stdout)
# HTTP:   mcp.run("streamable-http")   # per ASGI docs run() accepts the transport name [see 6.5]
```

Failure behavior (documented): if the returned value does not validate, the client sees `is_error=True` and the server logs a `ValidationError`.
Same thing in FastMCP 4 is `from fastmcp import FastMCP; mcp = FastMCP("procurement")` with the same decorator and annotation style [Inferred from the 4.x docs listing `@mcp.tool(task=True)`; schema generation not read this session].

### 6.3 Long-running, resumable job: portable pattern (works on mcp 2.3.0, every client, every era)
[Inferred] design built from the spec's "stateful tools" guidance ([Tools spec](https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md)). The SDK offers no tasks, so persist jobs yourself (DB/Redis) and run work in a separate worker. Not executed.

```python
import uuid
from typing import Literal
from pydantic import BaseModel
from mcp.server import MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer("procurement-jobs")

class JobRef(BaseModel):
    job_id: str
    status: Literal["queued", "running", "needs_approval", "succeeded", "failed", "cancelled"]
    poll_after_s: int = 5

class JobState(JobRef):
    progress: float = 0.0
    message: str = ""
    result_uri: str | None = None          # procurement://jobs/{id}/report once succeeded
    error: str | None = None
    approval_request: str | None = None    # human-readable question when needs_approval

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
async def start_rfq(category: str, budget: float, idempotency_key: str) -> JobRef:
    """Start an RFQ job. Returns immediately. Same idempotency_key returns the same job."""
    job_id = await store.get_or_create(idempotency_key, owner=current_subject(), args=...)  # your store
    await queue.enqueue(job_id)            # worker survives client disconnects
    return JobRef(job_id=job_id, status="queued")

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_job(job_id: str) -> JobState:
    """Poll a job. Check poll_after_s before polling again."""
    return await store.load(job_id, owner=current_subject())   # 404-like tool error if not owner

@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True))
async def cancel_job(job_id: str) -> JobState: ...

@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
async def submit_approval(job_id: str, approved: bool, reason: str = "") -> JobState:
    """Human-in-the-loop gate, as an explicit tool so it works on clients without elicitation/tasks."""

@mcp.resource("procurement://jobs/{job_id}/report")
async def job_report(job_id: str) -> str: ...
```

`store`, `queue`, `current_subject()` are placeholders for your own code. Properties to keep: idempotency key on creation; ownership check from the auth subject; terminal states final; state in a database, not process memory (so a server restart or load-balanced second replica still answers, which the stateless 2026-07-28 design assumes).

### 6.4 Tasks extension on the server (standalone FastMCP 4)
From the [v4 notes](https://gofastmcp.com/development/v4-notes.md) verbatim shape; install `pip install "fastmcp[tasks]"`; default backend in-memory single-process; use Redis or Valkey for work that survives restarts or spans workers. I did not run it, and did not verify how progress, `input_required` or cancellation are surfaced inside a task function [Not verified].

```python
from fastmcp import FastMCP
from fastmcp_tasks import TasksExtension

mcp = FastMCP("MyServer")
mcp.add_extension(TasksExtension())

@mcp.tool(task=True)
async def slow_computation(duration: int) -> str:
    ...
```

The official SDK has no equivalent as of 2.3.0; on 1.x only the deprecated experimental API exists (section 3.5).

### 6.5 Mounting on Starlette / FastAPI
Starlette code is from the [ASGI docs](https://py.sdk.modelcontextprotocol.io/run/asgi/index.md). Key rules: `mcp.streamable_http_app()` returns the ASGI app; the **host app's lifespan must enter `mcp.session_manager.run()`** or the first request fails with `RuntimeError: Task group is not initialized` (a mounted sub-app's lifespan never runs); endpoint stays `/mcp` under the mount; put your own routes before a catch-all `Mount("/")`; behind a real hostname you must pass `transport_security=` an allowlist or every request gets `421 Misdirected Request`; browser clients need CORS on the host app.

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from starlette.applications import Starlette
from starlette.routing import Mount
from mcp.server import MCPServer

mcp = MCPServer("procurement-jobs")
# ... tools ...

@asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    async with mcp.session_manager.run():
        yield

app = Starlette(routes=[Mount("/", app=mcp.streamable_http_app())], lifespan=lifespan)
# run: uvicorn module:app
```

FastAPI is Starlette; the docs page shows no FastAPI code, so the equivalent is my adaptation [Inferred]: `api = FastAPI(lifespan=lifespan); api.mount("/", mcp.streamable_http_app())`, registering your own routes first.

### 6.6 Multi-server client / orchestrator
**Names changed**: `streamablehttp_client` is the 1.x helper; v2 uses `streamable_http_client(url, http_client=...)` and the high-level `Client`. Sources: [transports docs](https://py.sdk.modelcontextprotocol.io/client/transports/index.md), [multiple servers docs](https://py.sdk.modelcontextprotocol.io/client/session-groups/index.md).

Option A, documented `ClientSessionGroup` (merges tools/resources/prompts across servers; collision raises `MCPError` unless you pass `component_name_hook`):

```python
import asyncio
from mcp import ClientSessionGroup, StdioServerParameters
from mcp.client.session_group import StreamableHttpParameters
from mcp.types import Implementation

def by_server(name: str, server_info: Implementation) -> str:
    return f"{server_info.name}.{name}"          # hook changes only the dict key; wire name unchanged

async def main():
    stdio = StdioServerParameters(command="uv", args=["run", "mcp", "run", "pricing_server.py"])
    http = StreamableHttpParameters(url="https://suppliers.example.com/mcp")  # [Inferred] field name `url`
    async with ClientSessionGroup(component_name_hook=by_server) as group:
        await group.connect_to_server(stdio)
        await group.connect_to_server(http)
        res = await group.call_tool("pricing.get_quote", {"sku": "X1", "quantity": 100})
        print(res.structured_content)

asyncio.run(main())
```

Option B [Inferred], one `Client` per server with explicit routing and concurrency (gives you per-server timeouts, retries, circuit breakers, which `ClientSessionGroup` does not document). FastMCP 4's `ClientGroup` ("one client per server behind a single tool catalog, with `{server}_{tool}` namespacing", [v4 notes](https://gofastmcp.com/development/v4-notes.md)) is the built-in equivalent on that stack.

```python
import asyncio, httpx2
from mcp import Client

def http_for(url: str, token: str) -> httpx2.AsyncClient:
    # Defaults the SDK uses: connect/write/pool 30s, read 300s. A hand-built client without
    # timeout= falls back to httpx2's 5s default and long tool calls fail with a read timeout.
    return httpx2.AsyncClient(timeout=httpx2.Timeout(30.0, read=300.0),
                              headers={"Authorization": f"Bearer {token}"})

async def call(url, token, tool, args):
    # [Inferred] passing http_client via streamable_http_client(url, http_client=...) per transports docs
    from mcp.client.streamable_http import streamable_http_client  # [Inferred] module path
    async with http_for(url, token) as h:
        async with Client(streamable_http_client(url, http_client=h)) as c:   # modern or legacy auto-negotiated
            return await c.call_tool(tool, args)

async def fan_out():
    return await asyncio.gather(
        call("https://pricing.example.com/mcp", T1, "get_quote", {"sku": "X1", "quantity": 100}),
        call("https://suppliers.example.com/mcp", T2, "search_suppliers", {"category": "fasteners"}),
        return_exceptions=True,   # one slow/dead specialist must not sink the plan
    )
```

Client behaviors to know: `Client(url)` negotiates era (`mode="auto"`, probes `server/discover`, falls back to `initialize`); `mode="legacy"` is required if you rely on server-initiated elicitation/sampling callbacks; with callbacks registered, `Client` auto-runs the MRTR retry loop, or drive it yourself with `client.session.call_tool(..., allow_input_required=True, input_responses=..., request_state=...)` ([MRTR docs](https://py.sdk.modelcontextprotocol.io/handlers/multi-round-trip/index.md)). Per-call timeout parameter: the transports docs do not document one [Not verified]; enforce deadlines with `asyncio.timeout()` around calls [Inferred], which on Streamable HTTP closes the stream and thus cancels server-side per the cancellation spec. `max_sse_event_size` (default 1 MiB) bounds one SSE event.

### 6.7 TypeScript SDK (brief)
v2 on `main`: packages `@modelcontextprotocol/server` and `@modelcontextprotocol/client`; implements 2026-07-28; v1 (`@modelcontextprotocol/sdk`) on `v1.x` branch, bug and security fixes for at least six months after v2 ([repo](https://github.com/modelcontextprotocol/typescript-sdk)). Server API: `new McpServer({name,version})`, `server.registerTool(name, {description, inputSchema: z.object(...)}, handler)`, Zod v4 or any Standard Schema library; stdio via `StdioServerTransport` from `@modelcontextprotocol/server/stdio`; Express/Fastify/Hono helpers exist for Streamable HTTP. The README excerpt did not show `outputSchema` or tasks [Not verified]. TS example logs with `console.error` ([debugging guide](https://modelcontextprotocol.io/docs/2026-07-28/tools/debugging.md)).

---

## 7. Tooling and host integration

### 7.1 MCP Inspector
[Docs](https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector.md). Package `@modelcontextprotocol/inspector`, needs Node 22.23.4+/24.22.1+/26.12.1+. Web UI: `npx @modelcontextprotocol/inspector uv run server.py` (stdio) or `npx @modelcontextprotocol/inspector --server-url https://host/mcp --transport http`. Scriptable CLI: `npx @modelcontextprotocol/inspector --cli https://host/mcp --transport http --method tools/call --tool-name get_quote --tool-arg sku=X1 --format json`. Also `--tui`, `mcpdo` (persistent connections), load testing, OAuth flow, and a "protocol eras" switch (legacy vs modern). Prints a URL with a per-launch API token. Secrets go to the OS keychain, falling back to unencrypted `~/.mcp-inspector/secrets.json` where none exists. [Inferred] Use `--cli` in CI to assert `tools/list` schemas and a `start_rfq -> get_job` round trip.

### 7.2 Claude Desktop and Claude Code
- **Claude Desktop** `claude_desktop_config.json`: `{"mcpServers": {"name": {"command": "...", "args": [...], "env": {...}}}}`. Use **absolute paths** (working dir may be `/`), set secrets via `env` (servers inherit only a limited env), fully quit and reopen after changes; logs at `~/Library/Logs/Claude/mcp*.log` on macOS ([debugging guide](https://modelcontextprotocol.io/docs/2026-07-28/tools/debugging.md)).
- **Claude Code** ([MCP docs](https://code.claude.com/docs/en/mcp)): `claude mcp add --transport http <name> <url> [--header "Authorization: Bearer ..."]`; stdio: `claude mcp add --env KEY=val --transport stdio <name> -- <command> [args]` (note the `--`); scopes `local` (default) / `project` (`.mcp.json`, shareable) / `user`; `.mcp.json` entry `{"mcpServers": {"x": {"type":"http","url":"..."}}}` with `${VAR}` expansion; per-server `"timeout"` in ms or global `MCP_TOOL_TIMEOUT`; startup `MCP_TIMEOUT`; OAuth via `/mcp` or `claude mcp login <name>`.
- Local dev example [Inferred]: `claude mcp add --transport stdio procurement -- uv run python server.py`.

### 7.3 Anthropic Messages API "MCP connector"
[Docs](https://platform.claude.com/docs/en/agents-and-tools/mcp-connector). Beta; header `anthropic-beta: mcp-client-2025-11-20` (a newer `mcp-client-2026-09-15` adds tool-list pinning via `mcp_tool_listing` blocks; the 2025-04-04 version is deprecated). Request shape: `mcp_servers=[{"type":"url","url":...,"name":"x","authorization_token":"..."}]` plus `tools=[{"type":"mcp_toolset","mcp_server_name":"x"}]` (allowlist/denylist and per-tool config supported), called as `client.beta.messages.create(..., betas=[...])`. **Limits: only tool calls are supported (no resources, prompts, elicitation, tasks); the server must be publicly reachable over HTTP (Streamable HTTP or SSE); local stdio is not supported.** Marked not ZDR-eligible. For your design [Inferred], the connector can call `start_rfq`/`get_job` but cannot use Tasks, and an orchestrator that polls must be your own code, not the connector. Note the model must call `get_job` itself unless your orchestrator loops.

---

## 8. Known pitfalls

1. **Spec-era mismatch.** 2026-07-28 is breaking. A modern-only server will fail with old clients; a pinned old client fails against modern-only servers. Serve both (SDK 2.x/FastMCP 4 do) and test with the Inspector "protocol eras" switch. Python v2.3.0 retries a tool call once after a `HeaderMismatch` rejection ([releases](https://github.com/modelcontextprotocol/python-sdk/releases)).
2. **No transport resumability in 2026-07-28.** A dropped SSE stream loses the in-flight request ([changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md)). Never hold a procurement job inside the request; use handles/Tasks.
3. **No server-to-client requests in 2026-07-28.** Elicitation/sampling use MRTR retries; code written for `ctx.elicit()` only works on legacy-era connections (FastMCP 4 notes). Sampling/roots/logging are deprecated.
4. **`requestState` tampering and replay.** Seal it (HMAC/AEAD), bind to principal, add expiry; enforce single-use server-side where needed ([MRTR spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr.md)).
5. **Client default timeouts.** A hand-built `httpx2` client without `timeout=` has a 5 s default and kills long calls; SDK defaults are 30 s / read 300 s ([transports docs](https://py.sdk.modelcontextprotocol.io/client/transports/index.md)). Claude Code uses `MCP_TOOL_TIMEOUT` / per-server `timeout` ([docs](https://code.claude.com/docs/en/mcp)). Reverse proxies buffer SSE unless `X-Accel-Buffering: no` and idle timeouts are raised.
6. **stdio stdout pollution.** Any `print()` or stdout logging corrupts JSON-RPC. Log to stderr; HTTP servers use their own log aggregation or OTel ([debugging guide](https://modelcontextprotocol.io/docs/2026-07-28/tools/debugging.md)). Also use absolute paths in host configs.
7. **Tool-count and context bloat.** Every tool definition costs context. Claude Code mitigates with MCP tool search (defers definitions; description limit 16,384 chars for tools loaded via search; put key words early; use server `instructions`) ([docs](https://code.claude.com/docs/en/mcp)). Spec: return `tools/list` in deterministic order to keep prompt caches stable; cache with `ttlMs` ([changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md)). [Inferred] Keep a job API to ~4-6 verbs per server (start/get/cancel/approve + resources), prefix names when an orchestrator aggregates servers, and filter tools per specialist rather than exposing every server's catalog to one model.
8. **Large tool results.** Claude Code warns above 10,000 tokens, default cap `MAX_MCP_OUTPUT_TOKENS` = 25,000, and saves text results over 50,000 characters to a file; a tool can opt up with the `anthropic/maxResultSizeChars` annotation ([docs](https://code.claude.com/docs/en/mcp)). Python SDK limits: SSE event default 1 MiB (`max_sse_event_size`), request bodies 4 MiB (v2.1.0). Return `resource_link`s or paginate instead of inlining reports.
9. **Schema validation failures.** If a tool's return value violates its `outputSchema`, the call becomes `is_error=True` ([docs](https://py.sdk.modelcontextprotocol.io/servers/structured-output/index.md)); content-block-returning tools no longer advertise a schema in 2.1+ unless forced; `$ref` in `outputSchema` resolve only within that schema (2.2+). Elicitation schemas are flat and primitive only; clients validate against them.
10. **Name collisions and aggregated catalogs.** Two specialist servers may both expose `search`; `ClientSessionGroup` raises `MCPError` unless `component_name_hook` is set; the spec says do not rely on `serverInfo.name` for uniqueness ([Tools spec](https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md)).
11. **Annotations are not security.** Hints from untrusted servers must not drive auto-approval. Keep human confirmation on destructive procurement actions ([Tools spec](https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md)).
12. **Task IDs are bearer-like.** Bind jobs/tasks to the authenticated subject; use high-entropy IDs; do not expose listing across users ([2025-11-25 Tasks](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/tasks.md), [Tasks ext site](https://tasks.extensions.modelcontextprotocol.io)).
13. **FastMCP 4.2 Python floor and churn.** 4.2 needs Python >=3.11; releases are weekly with several OAuth/security fixes (4.2.1, 4.2.4); pin and track ([releases](https://github.com/PrefectHQ/fastmcp/releases)). Official SDK v2 dependency moves (`httpx2>=2.10.0` in 2.3.0).
14. **Mounted-app lifespan.** Forgetting `session_manager.run()` in the host lifespan gives `RuntimeError: Task group is not initialized` ([ASGI docs](https://py.sdk.modelcontextprotocol.io/run/asgi/index.md)).

---

## 9. Gaps I could not close (do not assume)
- Final 2.x/3.x FastMCP version numbers and whether FastMCP's task functions can emit `input_required`/progress (not read).
- Which hosts (Claude Desktop/Code, others) support the Tasks extension: see the [client matrix](https://modelcontextprotocol.io/extensions/client-matrix.md), not fetched.
- Which `mcp` 1.x release first shipped experimental tasks.
- Exact post-TTL and auth-binding behavior in the Tasks extension spec; read `specification/` in [ext-tasks](https://github.com/modelcontextprotocol/ext-tasks).
- `mcp.types.ToolAnnotations` import path and `@mcp.tool(annotations=...)` kwarg in SDK v2 (spec fields confirmed; SDK spelling inferred).
- Resource templates and 2025-06-18 changelog details (not fetched). Release-candidate date conflicts across sources (May 21 vs June 18); GA 2026-07-28 is consistent across the official changelog, blog and PyPI.
