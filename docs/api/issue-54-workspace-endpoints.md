# Issue #54: amberd workspace endpoints (new and changed)

Audience: the Mission Control UI thread (#56). Everything is under `/api`. All bodies are JSON unless stated.
Behaviour is covered by `evals/test_54_api_surfaces.py` (real `build_api` + `Engine` + SQLite, with and without `IdentityAuth`).

## Conventions

Error shape for every route in this document:

```json
{"error": {"code": "INVALID_INPUT", "message": "human readable"}}
```

| HTTP | `error.code` | When |
|---|---|---|
| 401 | `UNAUTHORIZED` | missing or invalid credential (IdentityAuth) |
| 403 | `PERMISSION_DENIED` (or another RBAC code) | role lacks the permission, or `?project=` is not readable by the principal |
| 404 | `NOT_FOUND` | unknown job or ledger key. Under IdentityAuth a job of another tenant is also 404 (no existence oracle) |
| 409 | `CONFLICT` | the ledger entry is not `UNKNOWN_OUTCOME`, or a resolution is already being applied |
| 413 | `PAYLOAD_TOO_LARGE` | attachment over the per-file cap |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | attachment type not allowed or content does not match its extension |
| 422 | `INVALID_INPUT` | malformed body or parameter |

Attribution: under IdentityAuth, any client-supplied `resolved_by` / `assigned_by` is overwritten with the verified actor
(`user:<user_id>`). Without IdentityAuth the body value (default `"mission-control"`) is used.

## Project scope

Every job belongs to exactly one project, persisted amberd-side (`amberd_workspace.db`, next to the harness DB):

* On `POST /api/jobs` the project is the `X-Amber-Project` header, else body `project_ref`, else `"default"`. The first
  write wins: a replayed create (same `client_request_id`) never re-homes the job.
* A job with no recorded project (created some other way) is `"default"`. With an identity store wired, the identity store's
  own job registration (written by IdentityAuth when a job is created through `/mcp`) counts as its project.
* `?project=<id>` (`[A-Za-z0-9_.:-]{1,128}`) on `GET /api/jobs`, `GET /api/workspace/next-actions`,
  `GET /api/workspace/reconciliation` and `GET /api/workspace/notifications` restricts rows **in SQL**. An invalid id is 422.
  Omitting it keeps the previous behaviour (all jobs the caller may see).
* Under IdentityAuth, `?project=<id>` requires READ in that project. A project the principal cannot read, or that belongs to
  another tenant, returns **403 `PERMISSION_DENIED` with no rows** (identical for both, so it is not an existence oracle). The
  existing per-principal response filter still applies on top.

### `GET /api/jobs[?project=]` (changed)

```json
{"project": "alpha",
 "jobs": [{"job_id": "job_...", "tenant_id": "default", "goal_text": "...", "goal_spec": {}, "job_type": "generic",
           "status": "RUNNING", "plan_version": 1, "last_event_seq": 3, "max_usd": 5.0, "spent_usd": 0.0, "llm_calls": 0,
           "created_at": "...", "updated_at": "...", "node_counts": {"READY": 1}, "open_hitl": 0,
           "project_id": "alpha", "owner_principal_id": null}]}
```

`project` echoes the filter (`null` when none). `project_id` and `owner_principal_id` are new on each job.

### `GET /api/jobs/{job_id}` (changed: new fields only)

Adds `"project_id": "alpha"`, `"owner_principal_id": "<user_id>" | null` and
`"owner": {"owner_principal_id": "...", "assigned_by": "user:...", "assigned_at": 1767225600.0} | null` to the existing body.

### `GET /api/workspace/next-actions[?project=]` (changed)

Same body as before plus `"project": "alpha" | null`.

### `POST /api/jobs` (changed)

Unchanged request and response (the unchanged `AmberEnvelope`). New side effect: the job's project is persisted as above.
Invalid project id: 422.

## Reconciliation

### `GET /api/workspace/reconciliation[?project=]` (changed)

```json
{"source": "ledger", "project": null,
 "note": "provider_evidence is what the ledger holds (external_ref/response); null when it holds none",
 "items": [{
   "idem_key": "…", "job_id": "job_…", "node_id": "notice", "connector": "email", "action": "send_email", "mode": "COMMIT",
   "status": "UNKNOWN_OUTCOME", "external_ref": null, "request_hash": "…", "response": null, "compensation": {},
   "prepared_at": "2026-01-01T00:00:00.000Z", "committed_at": null,
   "project_id": "alpha",
   "provider_evidence": null,
   "interruption": {"reason": "UNKNOWN_OUTCOME: UnknownSend: gateway timeout after the request left", "at": "2026-01-01T00:00:01.000Z"},
   "reconcile": {"hitl_id": "hitl_…", "status": "OPEN", "decision_nonce": "…"}}]}
```

* Rows are ledger entries that are not `COMMITTED`, `FAILED` or `COMPENSATED` (so `PREPARED` in-flight rows appear too).
* `provider_evidence`: `null` unless the ledger holds an `external_ref` or a response for the row, then
  `{"source": "ledger", "external_ref": "...", "response": {...} | null, "committed_at": "..." | null}`. An `UNKNOWN_OUTCOME`
  row normally has none: that is the point of reconciling.
* `interruption`: why the send was parked (`null` if no interruption event). `reconcile`: the engine's IRREVERSIBLE_ACTION
  ticket for this row (`null` if none was opened yet); `decision_nonce` is only present while `status` is `OPEN`.

### `POST /api/jobs/{job_id}/ledger/{idempotency_key}/reconcile`

Authorisation: approve-level on the job (roles admin, project_manager, approver). Operators and auditors get 403.

Request:

```json
{"outcome": "delivered", "external_ref": "<message-id the operator saw in Sent items>", "comment": "optional free text, max 2000"}
```

```json
{"outcome": "not_delivered", "comment": "Sent items is empty"}
```

* `outcome` is `"delivered"` or `"not_delivered"`. `delivered` requires `external_ref` (non-empty, max 500): it is recorded as
  the ledger `external_ref` (operator evidence). 422 otherwise.
* The endpoint **never calls a provider**. How it resolves:
  * `path: "hitl"` (an OPEN reconcile ticket exists, the normal case): it resolves that ticket through the same registered
    `resolve_hitl_approval` tool `POST /api/hitl/{id}/resolve` uses (option `confirm_delivered` / `confirm_not_delivered`, nonce
    read server-side). The woken node then applies `ledger.resolve_unknown` exactly once.
  * `path: "ledger"` (no OPEN ticket): it calls `ledger.resolve_unknown` directly.
  * `delivered`: the row becomes `COMMITTED` with the operator's `external_ref`; the effect is never re-sent.
  * `not_delivered`: the row returns to `PREPARED` and the connector's `operator_release` hook is told (existing ledger
    semantics). **Any re-send is the engine's own single dispatch of the already-approved packet under the same key, not this
    endpoint.** If the UI must guarantee "no send at all", offer only `delivered` here.
* The response waits up to 5 s for the woken node to apply a ticket decision; `settled` says whether the row moved.

Response 200:

```json
{"row": { "…same shape as a reconciliation item…": "status is now COMMITTED / PREPARED / COMMITTED" },
 "outcome": "delivered", "path": "hitl", "settled": true, "resolved_by": "user:u_123",
 "hitl": {"hitl_id": "hitl_…", "status": "APPROVED"}}
```

`hitl` is `null` on `path: "ledger"`. If `settled` is `false` the decision is recorded but the node has not run yet: re-read
`GET /api/workspace/reconciliation`.

Errors: 404 unknown job, or the key does not belong to that job (a key from another job is never accepted through this URL);
409 `CONFLICT` row is not `UNKNOWN_OUTCOME` (already resolved) or a resolution is already being applied; 422 bad body.

## Attachments

### `POST /api/jobs/{job_id}/attachments` (multipart/form-data, field `file`, exactly one file)

Authorisation: job write (roles admin, project_manager, operator). Allowlist (by extension, declared content type must agree or be
`application/octet-stream`, and magic bytes are checked):

| ext | content type | artifact `kind` |
|---|---|---|
| pdf | `application/pdf` | `SOURCE_PDF` |
| xlsx | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | `SOURCE_XLSX` |
| eml | `message/rfc822` (UTF-8 text) | `SOURCE_EMAIL` |
| txt | `text/plain` (UTF-8) | `SOURCE_EMAIL` |
| png | `image/png` | `SOURCE_EMAIL` |
| jpg / jpeg | `image/jpeg` | `SOURCE_EMAIL` |

(`artifacts.kind` is a closed list in the frozen schema, so non-PDF/XLSX files are filed as `SOURCE_EMAIL`.)

Per-file cap: 8 000 000 bytes (413 above it). Under IdentityAuth the body cap for this one route is raised from 1 MB to the file cap
plus 256 KiB of multipart overhead; every other route keeps 1 MB. Empty file: 422.

Stored through the registered `submit_external_event` tool (`event_kind: "document_uploaded"`, one artifact), the same artifact
path as `POST /api/jobs/{id}/external-events`: content-addressed blob (`sha256`), an `artifacts` row for exactly this job with
`logical_name` `attachment:<filename>` and `revision` = first 8 hex of the sha, plus an `ARTIFACT_INGESTED` event. Specialists read
it with the normal artifact read under that logical name. Uploading different bytes under the same filename supersedes the earlier
revision; identical bytes under the same filename are a no-op (`duplicate: true`).

Response 201:

```json
{"artifact_id": "sha256:<64 hex>", "sha256": "<64 hex>", "filename": "Quote V-A.pdf", "content_type": "application/pdf",
 "bytes": 1234, "job_id": "job_…", "kind": "SOURCE_PDF", "duplicate": false,
 "blob_url": "/api/artifacts/sha256:<64 hex>/blob"}
```

`artifact_id` is the content id. In `GET /api/jobs/{id}/artifacts` the row id of a second job holding byte-identical content is
`<content id>@<job_id>` (existing harness behaviour); match on the `sha256:` prefix.

Errors: 413 / 415 / 422 as in the table above; 404 job; 403 role.

### `GET /api/jobs/{job_id}/artifacts` (changed)

Shared artifacts (`job_id` NULL) used to be returned for every job. They are now returned only when this job read them (a
`node_reads` row of kind `ARTIFACT` points at the artifact). Response shape unchanged.

## Owner assignments

### `GET /api/jobs/{job_id}/owner`

```json
{"job_id": "job_…", "source": "assignments", "project_id": "alpha",
 "owner_principal_id": "u_123", "assigned_by": "user:u_456", "assigned_at": 1767225600.0}
```

`owner_principal_id`, `assigned_by`, `assigned_at` are `null` when unassigned. Authorisation: read on the job.

### `PUT /api/jobs/{job_id}/owner`

Authorisation: approve-level on the job (admin, project_manager, approver). Request:

```json
{"owner_principal_id": "u_123"}
```

`null` clears the owner. A leading `user:` is accepted and stripped. When an identity store is configured the principal must be an
active user of the job's tenant, else 422 `INVALID_INPUT`. Response: same body as GET. The owner also appears on every job in
`GET /api/jobs` and on `GET /api/jobs/{job_id}`.

## Completion

### `GET /api/jobs/{job_id}/completion` (changed)

`states.accepted` and `states.delivered` now come from the per-PO states in `amber_harness.completion` (COMMITTED ERP ledger rows):

```json
{"job_id": "job_…", "outcome": "COMPLETED_WITH_HANDOFF",
 "states": {"drafted": {"count": 0, "source": "ledger"}, "issued": {"count": 3, "source": "ledger"},
            "accepted": {"count": 2, "source": "ledger", "of": 3}, "delivered": {"count": 1, "source": "ledger", "of": 3},
            "handed_off": {"count": 2, "source": "ledger"}},
 "purchase_orders": [{"po_number": "PO-1", "state": "DELIVERED", "reached": "DELIVERED", "detail": {}}],
 "met": [], "handed_off": []}
```

`accepted` counts POs whose evidence reached ACCEPTED or beyond (PARTIALLY_DELIVERED, DELIVERED_WITH_EXCEPTIONS, DELIVERED);
`delivered` counts POs that reached DELIVERED. `of` is the number of POs seen. **A job with no purchase-order ledger evidence at all
reports `{"count": null, "source": "unavailable", "reason": "this job has no purchase-order ledger evidence"}`** for both
(not `0`), so the UI can tell "no PO flow" from "nothing delivered yet".

## Notifications

### `GET /api/workspace/notifications[?project=][&limit=]`

Reads the persisted `notifications` table written by `mcp_notifications.NotificationLog` (newest first, `limit` default 100, max 1000).
The job id is the prefix of `transition_key` (`<job_id>:<EVENT>:<id>`). Authorisation: like next-actions (filtered to jobs the principal
can read).

```json
{"source": "live", "project": null, "total": 1,
 "items": [{"transition_key": "job_…:HITL_OPENED:hitl_…", "job_id": "job_…", "event": "HITL_OPENED", "channel": "slack",
            "state": "SENT", "ref": "1700000000.1", "detail": null, "updated_at": 1767225600.0}]}
```

`state` is `CLAIMED | SENT | UNKNOWN | NOT_SENT`. When no log is wired into amberd (today's `amberd.cli`):

```json
{"source": "unavailable", "project": null, "items": [], "reason": "no notification log is wired into this amberd (mcp_notifications)"}
```

## Sources

`GET /api/workspace/sources` (changed): `assignments` is now `"live"`; new keys `project_scope: "live"`, `attachments: "live"`,
`reconcile_action: "live"`, `notifications: "live" | "unavailable"`.

## Server wiring status

`build_api(..., workspace_db=None, notifications=None)`: `workspace_db` defaults to `amberd_workspace.db` beside the harness DB, so
scope, owners and reconcile notes persist with no `cli.py` change. `notifications` (a path to the `NotificationLog` sqlite file) is
not passed by `cli.py` yet, so on a stock `amberd` the notifications route answers `source: "unavailable"` until the coordinator wires it.
`identity_auth_from_env(..., quarantine_project=...)` is also accepted but not passed by `cli.py` yet (quarantine assign/dismiss under
IdentityAuth stay 404 until the Gmail store lookup is wired).
