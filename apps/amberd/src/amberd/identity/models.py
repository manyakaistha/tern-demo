"""Identity value types. Pure data: no I/O."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


class Role(StrEnum):
    ADMIN = "admin"
    PROJECT_MANAGER = "project_manager"
    OPERATOR = "operator"
    APPROVER = "approver"
    AUDITOR = "auditor"


class Permission(StrEnum):
    READ = "read"
    USAGE_READ = "usage:read"
    SEND_MESSAGE = "send_message"
    UPDATE_RECORD = "update_record"
    ISSUE_ORDER = "issue_order"
    ADMIN_CONNECTIONS = "admin_connections"
    APPROVE_ACTION = "approve_action"
    MANAGE_MANDATES = "manage_mandates"


WILDCARD_PROJECT = "*"  # a tenant-wide membership; never matches another tenant


class AuthError(Exception):
    """Authentication failed (401)."""


class AuthorizationError(Exception):
    """Authenticated but not permitted (403). ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Principal:
    """A verified caller. ``actor`` is the only string allowed into audit rows / ``approved_by``."""
    actor: str
    tenant_id: str
    user_id: str | None
    auth_method: str  # api_key | oidc | saml | legacy_static
    legacy: bool = False  # the static local-dev bearer: tenant-less, full access, mandate-exempt, audited as such


@dataclass(frozen=True)
class ActionSpec:
    """What a caller (or a generated/revised plan step) wants to do. ``amount_usd`` is a decimal string or Decimal."""
    action_type: Permission
    recipients: tuple[str, ...] = ()
    amount_usd: Decimal | str | None = None
    detail: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Mandate:
    mandate_id: str
    tenant_id: str
    project_id: str
    action_types: frozenset[Permission]
    allowed_recipients: frozenset[str]
    allowed_domains: frozenset[str]
    max_usd: Decimal
    expires_at: float  # epoch seconds
    created_by: str
    revoked_at: float | None = None
