# Operate an Amber installation

Use the [deployment instructions](../../deploy/README.md) for container setup. Use the [release qualification command](ACCEPTANCE.md) before promoting an image.

## Provision project users

Run identity administration on the installation host. These commands require filesystem access to the identity database. They do not expose an unauthenticated network administration API.

Read the tenant, project, and first administrator IDs from `bootstrap.json`. Create a named user with a project role:

```sh
uv run --all-packages amberd add-user \
  --identity-db /srv/amber/state/identity.db \
  --tenant-id TENANT_ID --project-id PROJECT_ID \
  --subject buyer@example.org --role operator \
  --out /srv/amber/secrets/buyer.key --ttl-days 7
```

Choose `auditor` for read access, `operator` for job and record operations, `approver` for approval work, or `project_manager` for project management. Reserve `admin` for installation and connection administration. Roles do not bypass action mandates or exact-packet approvals.

The command returns the user ID, nonsecret key ID, and credential file path. Deliver the credential through the company's approved secret channel. Keep the credential out of logs, shell history, source control, screenshots, and browser storage. The runtime sign-in form keeps the credential in tab memory. Refreshing or closing the tab requires sign-in again.

Provision named users before moving the bootstrap administrator credential to offline escrow. Keep an authorized local recovery path to the identity database.

## Rotate and revoke credentials

Issue a replacement before the old credential expires:

```sh
uv run --all-packages amberd issue-key \
  --identity-db /srv/amber/state/identity.db \
  --tenant-id TENANT_ID --user-id USER_ID \
  --out /srv/amber/secrets/replacement.key --ttl-days 7
```

Verify the new credential through runtime sign-in. Revoke the old nonsecret key ID:

```sh
uv run --all-packages amberd revoke-key \
  --identity-db /srv/amber/state/identity.db --key-id OLD_KEY_ID
```

The server checks key revocation and user activation on each authenticated request. Sign-out clears a browser's memory; it does not revoke a service key or cancel an existing job.

Disable a departed user's identity and credentials:

```sh
uv run --all-packages amberd deactivate-user \
  --identity-db /srv/amber/state/identity.db \
  --tenant-id TENANT_ID --user-id USER_ID
```

Inspect that user's active jobs and mandates separately. Decide whether each job needs a new owner, cancellation, or new authorization. Do not infer that already accepted external actions were undone.

## Inspect readiness and incidents

`GET /health/live` is a minimal unauthenticated liveness probe. `GET /health/ready` returns `ready` or `not_ready` with HTTP 200 or 503. Readiness checks the scheduler, database access, free disk space, and required MCP services. Service probes use read-only contract discovery and can recover after a failed connection and its circuit-breaker cooldown. `AMBER_HEALTH_PROBE_SECONDS` sets their minimum interval and defaults to 15 seconds.

Authenticated administrators can inspect `GET /api/operations`. This returns infrastructure checks and job-status counts limited to the caller's visible projects. Configure an external monitor to alert on repeated readiness failures. A failing probe is a diagnostic signal, not permission to resend an external action.

Open a job's overview or action ledger in Mission Control to inspect its reliability incidents. `GET /api/jobs/JOB_ID/reliability` exposes the same persisted diagnostics. Incidents include overdue waits, open decisions, failed nodes, scheduled retries, stale receipts, and uncertain external outcomes. Each incident provides its source ID, clock basis, next action, and acknowledgement.

Acknowledgement records the verified actor and persists across restart. It does not approve, reconcile, retry, dismiss, or complete the underlying work. A materially different incident receives its own identity.

## Recover an uncertain external action

1. Preserve the job, ledger, request hash, provider correlation ID, receipt, and current approval packet.
2. Inspect the provider's actual record through the supported reconciliation path.
3. If acceptance remains uncertain, keep the action unresolved. Escalate to the responsible operator.
4. Record an attributable reconciliation decision and supporting evidence.
5. Retry only when the ledger and provider contract establish that a retry is permitted.

Do not edit ledger rows, reset action keys, copy databases over a running process, or run a second owner to bypass a blocker. Provider reconciliation has provider-specific limits; local deduplication is not a universal delivery guarantee.

## Configure approved MCP destinations

Static production services belong in the mounted `servers.yaml`. Use `bearer_token_env` to name their private credential variables. Startup pins the advertised tool contract. Tokens are read when a session connects, so a rotated token is used on the next connection.

Workspace users can register or check an additional remote MCP connection only when its hostname is listed in `AMBER_MCP_ALLOWED_HOSTS`. The deployment operator sets this comma-separated allowlist. An empty allowlist disables those network probes in production. Discovery alone does not grant an untrusted tool authority to send messages or update records.

## Back up, restore, and update

Follow the [container backup and upgrade procedure](../../deploy/README.md#backup). Back up the whole stopped data directory, including `supervision.db` and `amberd_workspace.db`. Back up vault keys separately through the encrypted secret manager. Keep administrator credentials outside the data archive.

Restore into a fresh isolated directory and use one active owner. Verify identities, pending approvals, receipts, unresolved effects, timers, blobs, and provider correlations before enabling writes. Keep the old image and compatible backup until the new release passes its concrete acceptance checks.
