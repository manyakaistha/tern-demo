"""E1 identity -> the planner's ``AuthorityGate`` (E7 V9), resolved per actor and project.

``engine.authority`` may be a plain ``AuthorityGate`` or an ``IdentityAuthority`` (this module): the engine asks it for the
gate of the acting user in the job's project (``for_actor``), so a revision or a deferred plan is checked against THAT
actor's current RBAC and the project's STORED mandates, never against a gate frozen at startup. Fail closed: an actor or
job with no tenant/project scope gets a gate that permits nothing.

amberd is imported lazily (the harness must not depend on it at import time), as ``outbound.mandate_gate_from_env`` does.
"""
from __future__ import annotations

from typing import Any

from amber_harness.actor_context import ActorScope
from amber_harness.planner.authority import AuthorityDenied

_PERM = {"read_only": "READ", "draft": "UPDATE_RECORD", "external_send": "SEND_MESSAGE", "commit": "ISSUE_ORDER"}


class DenyAll:
    def __init__(self, why: str) -> None:
        self.why = why

    def permits(self, side_effect: str) -> bool:
        return False

    def authorize_effect(self, action: str, recipients: list[str], amount_usd: str | None = None) -> None:
        raise AuthorityDenied("NO_AUTHORITY", self.why)


class _ActorGate:
    def __init__(self, authorizer: Any, principal: Any, project_id: str) -> None:
        self.az, self.principal, self.project_id = authorizer, principal, project_id

    def permits(self, side_effect: str) -> bool:
        from amberd.identity.models import Permission
        if self.principal.legacy:
            return True  # the explicit local-dev static principal: unscoped and mandate-exempt (audited by the Authorizer)
        roles = self.az.store.roles_for(self.principal.tenant_id, self.principal.user_id, self.project_id)
        return Permission[_PERM[side_effect]] in self.az.rbac.permissions(roles)

    def authorize_effect(self, action: str, recipients: list[str], amount_usd: str | None = None) -> None:
        from amberd.identity.models import ActionSpec, AuthorizationError, Permission
        try:
            self.az.authorize_action(self.principal, self.project_id, ActionSpec(Permission(action), tuple(recipients), amount_usd))
        except AuthorizationError as e:
            raise AuthorityDenied(e.code, e.message) from e


class IdentityAuthority:
    def __init__(self, store: Any, authorizer: Any) -> None:
        self.store, self.authorizer = store, authorizer

    def for_actor(self, *, job_id: str | None = None, actor: str | None = None, scope: ActorScope | None = None) -> Any:
        from amberd.identity.models import Principal

        who = ((scope.actor if scope else actor) or "").removeprefix("human:")
        if who == "legacy_static":
            return _ActorGate(self.authorizer, Principal(actor="legacy_static", tenant_id="legacy", user_id=None,
                                                         auth_method="legacy_static", legacy=True), "")
        tenant, project = (scope.tenant_id, scope.project_id) if scope and scope.project_id else (None, None)
        if job_id is not None:  # a job's registered scope wins over anything the caller claims
            row = self.store.resource_scope("job", job_id)
            if row is not None:
                tenant, project = row["tenant_id"], row["project_id"]
        if not who.startswith("user:") or tenant is None or project is None:
            return DenyAll(f"no tenant/project authority for actor {who or '(none)'!r}"
                           + (f" on job {job_id}" if job_id else ""))
        return _ActorGate(self.authorizer, Principal(actor=who, tenant_id=tenant, user_id=who.removeprefix("user:"),
                                                     auth_method="dispatch"), project)
