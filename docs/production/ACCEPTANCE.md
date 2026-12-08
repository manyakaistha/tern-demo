# Qualify a release and customer pilot

The release gate verifies code and local behavior. Customer acceptance verifies actual provider contracts and the authorized business workflow. Record both results separately.

## Run local release qualification

Install the locked workspace, Node dependencies, Tesseract, and the browser verification prerequisites. Run:

```sh
uv run --all-packages python scripts/qualify_release.py \
  --out /absolute/new/evidence-directory --require-browser
```

The command runs the fresh-environment verifier, the frontend build, and the connected resilience demonstration sequentially. It records commands, exit statuses, logs, source hashes, and the evidence directory in `qualification.json`. It excludes live provider tests and removes model-provider credentials from its child environment. The browser requirement prevents an unavailable browser from silently satisfying the UI gate.

For a built image, add `--image IMAGE_TAG`. The additional checks verify its unprivileged UID, that an unconfigured service refuses startup, and a configured container through its own ingress (`scripts/verify_container.py`): private bootstrap, readiness, unauthenticated denial, a project-scoped session, a dry-run job, a 2 MB upload read back by hash, browser sign-in, and graceful shutdown. These use synthetic input and stateless local specialists; they do not qualify customer connectors.

The connected demonstration uses synthetic documents, sandbox services, deterministic extraction, a simulated clock, and scripted approvals. Its final business result is a draft-order handoff. It kills the daemon twice: once inside a provider send before the ledger commit, and once at a parked outage boundary. It also replays a superseded approval and a duplicate vendor email. Separate crash-window tests cover the remaining ledger windows under the tested connector contract.

## Qualify the configured container

Use isolated staging data and test recipients. Do not use a production vendor list for fault injection.

1. Bootstrap identities and keep secrets outside the data volume.
2. Configure approved customer MCP endpoints, tokens, mandates, and the HTTPS public origin.
3. Run the read-only preflight and start one container against its persistent state.
4. Verify liveness, readiness, runtime browser sign-in, project isolation, and least-privilege denial.
5. Upload a representative supported attachment through the actual ingress. Check the raw evidence and source anchor.
6. Start a supported job and review its actual plan, unavailable capabilities, effects, deadlines, and completion criteria.
7. Approve an exact packet and inspect the resulting provider record and ledger correlation.
8. Stop and restart the container. Verify the same job and pending work resume without repeating a confirmed logical action.
9. Back up the stopped installation. Restore to a separate directory, qualify pending effects, and keep one active writer.
10. Verify the previous image and compatible backup can restore service before promoting an upgrade.

## Verify long-running business behavior

Use this matrix for both authored workflows and unfamiliar-job evaluation. Fix the cases before a run; keep changed cases in a new evaluation version.

| Case | Required observation |
|---|---|
| Vendor replies late | The original job wakes, links the reply, and continues with its preserved state. |
| Repeated date slips | The plan and exposed schedule risk reflect current evidence. Earlier evidence remains inspectable. |
| Missing document | A specific request remains open. The document resumes the same job when it arrives. |
| Changed price or terms | The old approval cannot release a changed packet. The new packet identifies its evidence revision. |
| Absent approver | The next responsible person and escalation are visible. No effect occurs without valid authority. |
| Expired receipt | The action waits for fresh approval and does not disappear or silently send. |
| Duplicate or out-of-order event | Correlation and deduplication preserve one logical action and current evidence. |
| Provider quota or outage | The job parks or retries within limits, reports the blocker, and resumes after recovery. |
| Death before provider acceptance | Recovery determines whether dispatch is safe without inventing success. |
| Death after acceptance | Provider evidence reconciles the stable action key; uncertainty remains explicit when lookup is insufficient. |
| Revised instructions | Unaffected work remains intact. Changed work gets a validated plan and any required fresh approval. |
| Cancellation after partial work | The report distinguishes cancelled future steps, completed effects, and proposed compensation. |
| Budget exhausted or price unavailable | The next model dispatch is refused and a truthful budget state remains visible. |
| Conflicting specialist conclusions | Competing sources remain visible and the unresolved conflict reaches the responsible person. |
| Unfamiliar unsupported task | The system abstains or hands off with a capability gap, rather than inventing an action or outcome. |
| Tenant or project mismatch | Lists, sources, jobs, approvals, events, incidents, and actions remain inaccessible. |

## Record live acceptance

Record the release revision and source manifest, model names, service versions, input provenance, account permissions, commands, outputs, approval identities, provider records, and every unresolved case. Report elapsed time and cost only for the actual command, dataset, run range, and limiting factor. Keep replay times, estimates, imputed subscription costs, and measured production costs distinct.

The customer must confirm its approved recipients, systems of record, retention policy, recovery objectives, escalation owners, and authority for real orders or record changes. Actual mailbox synchronization, external sends, PO issue, OIDC enrollment, notifications, and provider crash recovery remain `NOT VERIFIED` until the corresponding live path runs. No local fixture, schema check, or account connection alone closes that gate.
