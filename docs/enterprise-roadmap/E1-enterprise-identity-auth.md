# E1: Enterprise identity, tenant isolation, RBAC, mandates, and OIDC/SAML auth

Wave: **A (Start immediately)**
Dependencies: **None**
Features covered: **6, 7, 8, 9, 10, 11, 12, 14, 15** (closes **C-04**)

## Owned files

- `apps/amberd/src/amberd/auth.py`
- `apps/amberd/src/amberd/identity/` (new package: `models.py`, `store.py`, `rbac.py`, `sso.py`, `vault.py`, `mandates.py`, `budgets.py`)
- `config/policy.yaml`
- `evals/test_e1_enterprise_auth.py` (new)

## Problem statement

Current `amberd/auth.py` uses a single static bearer token and `config/policy.yaml` is not enforced across API, storage, search, approvals, or dispatch. Multi-company and multi-project deployments require strict tenant/project isolation, authenticated actor identities, fine-grained permissions, encrypted credential storage, project-scoped action mandates, and usage/budget limits.

## Implementation plan

1. **Tenant, project, and user model (`identity/models.py`, `identity/store.py`):**
   - Store `tenants`, `projects`, `users`, `memberships`, `api_keys`, and `audit_actors` in an isolated SQLite store with foreign-key constraints and strict `tenant_id` + `project_id` scoping on every query.
2. **RBAC and granular permissions (`identity/rbac.py`, `config/policy.yaml`):**
   - Roles: `admin`, `project_manager`, `operator`, `approver`, `auditor`.
   - Separate permissions: `read`, `send_message`, `update_record`, `issue_order`, `admin_connections`, `approve_action`, `manage_mandates`.
3. **OIDC + SAML + SCIM provisioning (`identity/sso.py`, `auth.py`):**
   - Implement OIDC JWT verification (JWKS cache, issuer/audience/exp/nonce validation) and a SAML assertion verifier interface + SCIM user/group sync handler. Keep legacy static bearer only when explicitly enabled in local dev mode.
4. **Encrypted credential vault (`identity/vault.py`):**
   - Envelope encryption (Fernet/AES-GCM with key ID rotation) for OAuth refresh tokens and adapter secrets, tracking `owner_user_id`, `project_id`, `scopes`, `rotated_at`, and `revoked_at`.
5. **Project-scoped action mandates & server-enforced dispatch gate (`identity/mandates.py`):**
   - Define mandates restricting allowed recipients/domains, action types, maximum USD amount, and expiration timestamp.
   - Provide `authorize_action(actor, project_id, action_spec)` used on every API request, approval decision, and engine/planner dispatch so neither a generated plan nor a revised plan can expand authority.
6. **Authenticated audit attribution & usage/budget guard (`identity/budgets.py`):**
   - Derive every `approved_by` and audit actor from the verified token/session (never trust client-supplied actor strings).
   - Enforce per-tenant/project rate limits, model-call token/USD budgets, and emit structured operational alerts when thresholds are reached.

## Acceptance criteria

- Two tenants and two projects cannot read, search, approve, inject events, or dispatch across boundaries (including indirect artifact/attachment paths).
- An `operator` cannot approve or issue a PO; an `approver` cannot administer connections; an `auditor` is strictly read-only.
- Expired or out-of-scope mandates block dispatch with a clear authorization error.
- Revoking a credential blocks only that connection without crashing unrelated projects.
- Budget exhaustion visibly halts new model calls and records an alert event.

## Verification command

```bash
uv run --all-packages python -m pytest evals/test_e1_enterprise_auth.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
