"""Roles -> permissions, loaded from the ``rbac`` section of ``config/policy.yaml`` (fail closed on a bad file)."""
from __future__ import annotations

from pathlib import Path

import yaml

from amberd.identity.models import AuthorizationError, Permission, Role

DEFAULT_ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: frozenset(Permission),
    Role.PROJECT_MANAGER: frozenset({Permission.READ, Permission.SEND_MESSAGE, Permission.UPDATE_RECORD,
                                     Permission.APPROVE_ACTION, Permission.MANAGE_MANDATES}),
    Role.OPERATOR: frozenset({Permission.READ, Permission.SEND_MESSAGE, Permission.UPDATE_RECORD}),
    Role.APPROVER: frozenset({Permission.READ, Permission.APPROVE_ACTION, Permission.ISSUE_ORDER}),
    Role.AUDITOR: frozenset({Permission.READ}),
}
DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[5] / "config" / "policy.yaml"


def load_role_permissions(path: str | Path | None = None) -> dict[Role, frozenset[Permission]]:
    """Read ``rbac.roles`` from policy.yaml. A missing ``rbac`` section uses the built-in defaults; a present but
    malformed one (unknown role/permission) raises, so a typo can never silently widen or narrow access."""
    p = Path(path) if path else DEFAULT_POLICY_PATH
    if not p.exists():
        return dict(DEFAULT_ROLE_PERMISSIONS)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    roles = (doc.get("rbac") or {}).get("roles")
    if roles is None:
        return dict(DEFAULT_ROLE_PERMISSIONS)
    out: dict[Role, frozenset[Permission]] = {}
    for name, perms in roles.items():
        out[Role(name)] = frozenset(Permission(x) for x in perms)  # ValueError on unknown names
    missing = set(Role) - out.keys()
    if missing:
        raise ValueError(f"policy.yaml rbac.roles missing roles: {sorted(m.value for m in missing)}")
    return out


class Rbac:
    def __init__(self, role_permissions: dict[Role, frozenset[Permission]] | None = None) -> None:
        self.role_permissions = role_permissions or load_role_permissions()

    def permissions(self, roles: set[Role]) -> frozenset[Permission]:
        return frozenset().union(*(self.role_permissions[r] for r in roles)) if roles else frozenset()

    def require(self, roles: set[Role], permission: Permission) -> None:
        if permission not in self.permissions(roles):
            raise AuthorizationError("PERMISSION_DENIED", f"roles {sorted(r.value for r in roles) or 'none'} "
                                                          f"lack permission {permission.value}")
