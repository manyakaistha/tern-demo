# Amber MCP interoperability (`amber.mcp.v1`) and Kaya readiness pack

Status: E3 (#37). Everything below marked **implemented** exists in code and is exercised by
`evals/test_e3_mcp_interop.py` (in-process, no network). Everything about Kaya is an **assumption or open question**:
no Kaya interface, endpoint, credential or handshake has been confirmed, and nothing here claims a working Kaya
connection.

## 1. Versioned interface (implemented)

* Protocol identifier: `amber.mcp.v1` (`amber_connectors_sdk.protocols.PROTOCOL_VERSION`).
* Optional request header `amber-mcp-protocol: amber.mcp.v1`. A different value is refused (`UNSUPPORTED_PROTOCOL`),
  never guessed at. Absence is accepted as v1.
* Compatibility rules (`COMPATIBILITY_RULES`, also emitted in every manifest): v1 input schemas may only gain
  optional properties; outputs may gain properties and consumers ignore unknown ones; a tool's side-effect class
  may only move toward less risk; tools are deprecated for one revision before removal; anything else is `amber.mcp.v2`.

## 2. Capability discovery (implemented)

Per-tool metadata (`ToolCapability`, catalog `CAPABILITY_CATALOG`; manifest via
`amber_connectors_sdk.registry.contract_capability_manifest()` for the built-in servers, and
`SpecialistRegistry.discover()` for dynamically registered specialists):

| field | meaning |
|---|---|
| `side_effect` | `read_only` / `draft` (internal, reversible state) / `external_send` (leaves the system) / `commit` (binding or irreversible) |
| `required_permission` | derived from the class: `amber.mcp.read`, `.draft`, `.send`, `.commit` (discovery itself: `amber.mcp.discover`) |
| `idempotency` | `natural` (pure/read), `key_required` (provider dedupes on `idempotency_key`), `none`. Every non-read-only tool must be `key_required` (registration enforces it) |
| `supports_reconciliation` / `reconcile_tool` | a read-only lookup tool answering "did this key already take effect?" (e.g. `send_email` -> `lookup_send`; ERP writes -> `lookup_effect`) |
| `input_schema_sha256`, `output_schema_sha256` | hashes of the exact schemas the server advertises (contract defs from `tools.schema.json`) |

Caveat: the catalog is a **declaration** made by E3 for every tool in `x-tool-registry` (61 tools on 12 entries today: `amber-computer` plus 11 servers). The existing server
modules do not read it. A test fails if a contract tool lacks a declaration (drift guard); it cannot prove the
declaration matches each tool's runtime behaviour. Classification choices (for example `resolve_hitl_approval` =
`commit`, `create_po_draft` = `draft`) are E3's judgement and should be reviewed by the owner.

## 3. Authenticated service access (implemented)

Scoped service tokens (`ServiceTokenVerifier`): only SHA-256 digests are held, comparison is constant-time, tokens
may carry an expiry and an audience. Fail-closed rules:

| situation | result |
|---|---|
| no / malformed / non-Bearer `Authorization`, unknown or expired token, wrong audience | `UNAUTHENTICATED` (HTTP 401 at the middleware) |
| valid token without the tool's permission | `INSUFFICIENT_SCOPE` (403) |
| undeclared tool name on a `tools/call` | `INSUFFICIENT_SCOPE` (403), even for an all-scope token |
| no verifier configured on a registry | everything refused (`UNAUTHENTICATED`) |
| unparseable JSON-RPC body | `INVALID_INPUT` (400) |

* **Inbound:** `amber_specialist_common.interop.ScopedServiceAuth(app, verifier, server_name=...)` is ASGI middleware
  that authenticates, checks the scope of every `tools/call` in the (possibly batched) JSON-RPC body, replays the body to
  the app, and binds/echoes the trace. It is **opt-in**: existing servers and `amberd` are unchanged. `amberd`'s own
  single static `AMBER_TOKEN` bearer is not replaced by this work (wiring it into amberd is outside E3's owned files).
* **Outbound:** `outbound_headers(token, scopes, permission, trace)` refuses to build headers for a credential that is
  missing or under-scoped, and adds `Authorization`, `amber-mcp-protocol` and the trace headers.
* These codes (`INTEROP_ERROR_CODES`) are transport-level; they are not members of the `AmberEnvelope.error.code`
  enum (owned by `amber_schemas`, not changed here).

## 4. Specialist registry (implemented)

`SpecialistRegistry` takes a `SpecialistManifest` (name, version, protocol, tools with JSON Schema input/output,
side-effect metadata) and an async handler `(tool, args, trace) -> dict`, plus optional async liveness/readiness probes.

* Registration validates every schema with Draft 2020-12 `check_schema`, rejects wrong protocol, duplicate tools,
  bad side-effect class, mutating tools lacking `key_required`, and dangling `reconcile_tool`
  (`REGISTRATION_REJECTED` + a `registration_rejected` event).
* A specialist whose probes fail is recorded but **not routable** (`SPECIALIST_UNHEALTHY`) and a `health_degraded`
  event is emitted once; `health_recovered` on recovery (`check_health()` re-probes; probe exceptions count as failures).
* Routing order: protocol -> authenticate/authorize -> exists -> healthy -> breaker -> input schema (before the handler
  runs) -> handler -> output schema (a violating output is never returned; emits `output_schema_violation`).
* Circuit breaker: opens after `failure_threshold` consecutive failures (`breaker_open` event), `half_open` after
  `cooldown_s` (injected clock), a failed trial re-opens, a success closes. Reported by `health()`.
* The registry is **in-process**. There is no remote transport, persistence or auto-discovery of customer-hosted
  specialists yet; a remote specialist needs a handler that does the HTTP/MCP call (using `outbound_headers`).

## 5. Trace propagation (implemented)

Headers `x-amber-trace-id`, `x-amber-span-id` (and `x-amber-parent-span-id` outbound). `TraceContext.from_headers`
continues a caller's valid trace id (alphanumeric, 8-64 chars; anything else is discarded and a fresh 128-bit trace
started); every hop is a new child span. The registry logs one JSON line per event on logger `amber.interop` with
`trace_id`/`span_id`/`parent_span_id`; refusals carry `trace_id` in the error body; the middleware echoes the
header and binds `current_trace()` for the request; `@traced` binds it for a specialist handler and
`outbound_trace_headers()` continues it on that specialist's own outbound calls. Not done: linking these spans into
amberd's `telemetry_spans` table (that table is outside E3's files).

## 6. Kaya readiness pack

### 6.1 What Amber can offer today
* The nine inbound tools of server `amber-computer` and the specialist tools, with schemas exactly as in
  `packages/amber_schemas/.../tools.schema.json` (`x-tool-registry`), advertised over MCP Streamable HTTP by amberd.
  Dump the manifest with `contract_capability_manifest()`; the JSON Schemas themselves are the contract defs
  `contract_input_schema(server, tool)` / `contract_output_schema(server, tool)`.
* Events: Amber's inbound event surface is the `submit_external_event` tool (idempotent by key); outbound
  notifications have a contract (`mcp-notify`: `post_ticket`, `update_ticket`, `post_summary`) but no server runs it; the
  `servers/mcp_notifications` library posts Slack, Teams or webhook messages instead. **There is no webhook delivery mechanism implemented for Kaya.**
* Auth Amber can present/accept today: `Authorization: Bearer <scoped service token>` (section 3).

### 6.2 Unconfirmed (assumptions and open questions)
Nothing here has been confirmed with Kaya. The only public-source fact in this repository is a research note
(`kaya-track01-blueprint/research/01-hackathon-kaya.md`) that `usekaya.ai/mcp` returned 404 on 2026-11-24, i.e. no
public MCP documentation was found.

| # | Open question | Working assumption (NOT confirmed) |
|---|---|---|
| 1 | Does Kaya consume or expose MCP at all, and which protocol revision/transport? | MCP over Streamable HTTP, the same as amberd |
| 2 | Auth: bearer, OAuth 2.x client-credentials, mTLS, signed requests? token issuer, audience, rotation? | Static scoped bearer as in section 3 |
| 3 | Direction: does Kaya call Amber tools, does Amber call Kaya tools, or both? | Kaya calls Amber (inbound) |
| 4 | Which Amber tools and permission classes should Kaya be granted (read-only first?) | `amber.mcp.read` + `amber.mcp.discover` only |
| 5 | Event contract: push webhooks, polling, or MCP notifications? payload schema, signing, retry semantics? | Unknown; would map onto `submit_external_event` |
| 6 | Environment: sandbox endpoints, rate limits, data residency, tenant identity | Unknown |
| 7 | Trace header convention (W3C `traceparent` vs `x-amber-*`) | `x-amber-*`; a `traceparent` mapping would be additive |
| 8 | Identity of the human principal behind a Kaya-initiated action (for HITL/audit) | Unknown; blocks any `commit`-class access |

### 6.3 Auth handshake as designed on Amber's side
1. Owner issues Kaya a token with an explicit scope list, audience and expiry (`ServiceTokenVerifier.add_token`);
   the secret is delivered out of band and never committed.
2. Client sends `initialize` / `tools/list` with `Authorization`, `amber-mcp-protocol: amber.mcp.v1` and an optional trace id.
3. Server answers per section 3; each `tools/call` is checked against the tool's required permission.
4. Compatibility check before enabling: run the command below, then a Kaya-side run against a sandbox once Kaya
   supplies one.

### 6.4 Compatibility test command (non-live, Amber side only)
```bash
uv run --all-packages python -m pytest evals/test_e3_mcp_interop.py -m "not live" -p no:cacheprovider
uv run python scripts/lint_invariants.py
```
This proves Amber's side of the contract in-process. It proves nothing about Kaya.

### 6.5 Gate
Feature 62's **live connection is owner/Kaya gated**: it stays unimplemented until Kaya confirms its production
interface and credentials and the owner approves. Until then this pack is documentation plus Amber-side tests only.

## 7. Remote MCP client (`amber_connectors_sdk.remote_mcp`, implemented)

A small reusable Streamable-HTTP client for REMOTE MCP servers (built on the locked `mcp` SDK's `Client` +
`streamable_http_client`). Shared by the Gmail connector (#36), #39 and #43. Tested only against an in-process mock
server on `127.0.0.1` (`evals/test_e3_remote_mcp.py`); it has never talked to a real remote endpoint.

```python
client = RemoteMCPClient("gmail", ["https://primary/mcp", "https://fallback/mcp"],
                         credentials=async_token_provider,   # () -> bearer token | None; never stored or logged
                         refresh=async_refresh_hook,         # optional; () -> new token
                         elicitation=bridge,                 # optional ElicitationBridge
                         trace_provider=current_trace)       # optional ambient trace (specialist_common.interop)
tools  = await client.list_tools()                           # cached (tools_ttl_s); refresh=True to re-fetch
result = await client.call_tool("search", {...}, trace=trace)  # RemoteCallResult(is_error, structured, text, endpoint, trace)
report = await client.check_health()                         # HealthReport(state, endpoint, detail, at)
client.pause(); client.resume()
```

* **Sessions:** one short-lived MCP session per operation; nothing to close. `timeout_s` bounds each attempt.
  `mode` defaults to `"auto"` protocol negotiation; pass `mode="legacy"` for servers that elicit over the
  classic initialize handshake (the mock server's `ctx.elicit` only works in legacy mode).
* **Health states:** `DISCONNECTED` (not contacted), `CONNECTED`, `AUTH_EXPIRED`, `SYNC_ERROR` (tools/list failed on
  every endpoint), `ERROR` (call/connect failed on every endpoint), `PAUSED` (manual; no network, even cache is not served).
* **401 handling:** any HTTP 401 -> `AUTH_EXPIRED` and `AuthExpired`. No failover to fallback endpoints. `refresh` is
  called at most once per operation and the call is retried only if it returns a token different from the rejected one.
  While `AUTH_EXPIRED` every operation fails fast with no network traffic until `resume()` (call it after the user
  re-authorises) -- a dead token is never hammered. The `mcp` SDK hides the HTTP status inside a generic error, so the
  client observes it via an httpx response hook.
* **Endpoints and write safety:** primary then fallbacks. Failover happens only when it is provably safe: for
  `list_tools`/health on any transport failure; for `call_tool` only if the failure occurred BEFORE the `tools/call`
  request was sent (connect/DNS/TLS error, connection refused, or a failure during initialize). Once a `tools/call` may
  have left (timeout, read error, 5xx after send) the client does NOT fail over or resend and raises
  `RemoteMCPOutcomeUnknown` (`code="OUTCOME_UNKNOWN"`, `http_status` when known): callers must record
  UNKNOWN_OUTCOME and reconcile by idempotency key before any retry. HTTP 429 raises `RemoteMCPRateLimited`
  (`code="RATE_LIMITED"`, `http_status=429`, `retry_after_s` from Retry-After seconds, `retryable=True`; a write must
  be retried with the SAME idempotency key) and is never failed over. `RemoteMCPError.http_status` /
  `.retry_after_s` expose what the endpoint said. Tool-level `is_error` results are returned, not failed over.
* **Trace:** each request carries `x-amber-trace-id` and a fresh `x-amber-span-id` (child of the passed/ambient trace).
* **Elicitation -> HITL:** `ElicitationBridge.request_approval(server, message, requested_schema, context) ->
  ElicitationDecision(action, content)`, `context = {"tool", "trace_id"}`. Never auto-accepts: no bridge -> `decline`;
  URL-mode -> `decline`; bridge exception -> `cancel`; an `accept` whose content fails `requested_schema` -> `decline`.
  The SDK does not import `amber_harness`.
* **Adapter contract for the harness side (#39; not implemented here, harness files are not E3-owned):** implement
  `request_approval` by creating an Amber HITL approval whose payload is `{server, message, requested_schema, tool,
  trace_id}`, awaiting its resolution through the existing nonce-checked `resolve_hitl_approval` path, and mapping
  APPROVED -> `ElicitationDecision("accept", <content satisfying requested_schema>)`, REJECTED -> `"decline"`,
  expired/cancelled -> `"cancel"`. It must not return `accept` without a recorded human decision. Content may be
  collected on the approval form; sensitive values must not be requested via form elicitation (MCP spec: form mode is
  for non-sensitive data).
* **Not done:** OAuth flows (credential acquisition is injected), persistent connections/notifications, sampling and
  roots callbacks, URL-mode elicitation, a harness adapter, and any real-endpoint compatibility run.
