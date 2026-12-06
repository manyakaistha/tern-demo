"""Project-scoped action mandates and the single server-side gate ``authorize_action``.

A mandate bounds what an *effect* (send a message, issue an order) may do in one project: action types, allowed
recipients / domains, a USD ceiling and an expiry. The gate is evaluated against the STORED mandate at each
dispatch, never against the plan, so a generated or revised plan cannot widen its own authority. Money is
``Decimal`` and must be exactly representable in cents.
"""
from __future__ import annotations

import json
import uuid
from decimal import Decimal, InvalidOperation

from amberd.identity.models import (
    ActionSpec, AuthorizationError, Mandate, Permission, Principal,
)
from amberd.identity.rbac import Rbac
from amberd.identity.store import IdentityStore

EFFECT_ACTIONS = frozenset({Permission.SEND_MESSAGE, Permission.ISSUE_ORDER})  # need RBAC permission AND a mandate

SCHEMA = """
CREATE TABLE IF NOT EXISTS mandates(
  mandate_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, body TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at REAL NOT NULL, revoked_at REAL);
"""


def parse_usd(value: Decimal | str | int | None) -> Decimal:
    """Exact non-negative USD with at most 2 decimals; anything else (float, NaN, negative) is refused."""
    if value is None or isinstance(value, float):
        raise AuthorizationError("INVALID_AMOUNT", "amount_usd must be a decimal string or Decimal")
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise AuthorizationError("INVALID_AMOUNT", f"unparseable amount {value!r}") from None
    if not d.is_finite() or d < 0 or d != d.quantize(Decimal("0.01")):
        raise AuthorizationError("INVALID_AMOUNT", f"amount {value!r} must be finite, non-negative, cents-exact")
    return d


def _email_parts(addr: str) -> tuple[str, str]:
    a = addr.strip().lower()
    local, sep, domain = a.rpartition("@")
    if not sep or not local or not domain or "@" in local or any(c.isspace() for c in a):
        raise AuthorizationError("RECIPIENT_NOT_ALLOWED", f"malformed recipient {addr!r}")
    return a, domain


class Authorizer:
    def __init__(self, store: IdentityStore, rbac: Rbac | None = None) -> None:
        self.store = store
        self.rbac = rbac or Rbac()
        with store.lock:
            store.conn.executescript(SCHEMA)

    # ---- mandate CRUD (requires manage_mandates) -------------------------------------------------------------
    def create_mandate(self, actor: Principal, project_id: str, *, action_types: set[Permission],
                       allowed_recipients: set[str] = frozenset(), allowed_domains: set[str] = frozenset(),
                       max_usd: Decimal | str, expires_at: float) -> Mandate:
        self.authorize_action(actor, project_id, ActionSpec(Permission.MANAGE_MANDATES))
        cap = parse_usd(max_usd)
        m = Mandate(f"m_{uuid.uuid4().hex[:12]}", actor.tenant_id, project_id, frozenset(action_types),
                    frozenset(r.strip().lower() for r in allowed_recipients),
                    frozenset(d.strip().lower().lstrip("@") for d in allowed_domains), cap, float(expires_at), actor.actor)
        body = {"action_types": sorted(a.value for a in m.action_types), "allowed_recipients": sorted(m.allowed_recipients),
                "allowed_domains": sorted(m.allowed_domains), "max_usd": str(cap), "expires_at": m.expires_at}
        with self.store.lock:
            self.store.conn.execute("INSERT INTO mandates VALUES(?,?,?,?,?,?,NULL)",
                                    (m.mandate_id, m.tenant_id, project_id, json.dumps(body), actor.actor, self.store.clock()))
        self.store.audit(actor.actor, "mandate.create", "ok", tenant_id=actor.tenant_id, project_id=project_id,
                         detail={"mandate_id": m.mandate_id, **body})
        return m

    def revoke_mandate(self, actor: Principal, project_id: str, mandate_id: str) -> None:
        self.authorize_action(actor, project_id, ActionSpec(Permission.MANAGE_MANDATES))
        with self.store.lock:
            self.store.conn.execute("UPDATE mandates SET revoked_at=? WHERE mandate_id=? AND tenant_id=? AND project_id=?",
                                    (self.store.clock(), mandate_id, actor.tenant_id, project_id))
        self.store.audit(actor.actor, "mandate.revoke", "ok", tenant_id=actor.tenant_id, project_id=project_id,
                         detail={"mandate_id": mandate_id})

    def mandates(self, tenant_id: str, project_id: str) -> list[Mandate]:
        out = []
        for r in self.store.conn.execute("SELECT * FROM mandates WHERE tenant_id=? AND project_id=? ORDER BY created_at, mandate_id",
                                         (tenant_id, project_id)):
            b = json.loads(r["body"])
            out.append(Mandate(r["mandate_id"], r["tenant_id"], r["project_id"], frozenset(Permission(a) for a in b["action_types"]),
                               frozenset(b["allowed_recipients"]), frozenset(b["allowed_domains"]), Decimal(b["max_usd"]),
                               b["expires_at"], r["created_by"], r["revoked_at"]))
        return out

    # ---- the gate ---------------------------------------------------------------------------------------------
    def authorize_action(self, actor: Principal, project_id: str, spec: ActionSpec) -> None:
        """Raise ``AuthorizationError`` unless ``actor`` may perform ``spec`` in ``project_id``. Every call is audited
        with the verified actor. Call this on each API request, each approval decision and each dispatch."""
        try:
            self._decide(actor, project_id, spec)
        except AuthorizationError as exc:
            self.store.audit(actor.actor, f"authorize.{spec.action_type.value}", "denied", tenant_id=actor.tenant_id,
                             project_id=project_id, detail={"code": exc.code, "recipients": list(spec.recipients)})
            raise
        self.store.audit(actor.actor, f"authorize.{spec.action_type.value}", "allowed", tenant_id=actor.tenant_id,
                         project_id=project_id, detail={"recipients": list(spec.recipients),
                                                        "amount_usd": None if spec.amount_usd is None else str(spec.amount_usd),
                                                        "mandate_exempt_legacy": actor.legacy})

    def _decide(self, actor: Principal, project_id: str, spec: ActionSpec) -> None:
        if actor.legacy:
            return  # explicit local-dev static bearer: unscoped, mandate-exempt (audited above as such)
        if actor.user_id is None or not self.store.project_in_tenant(actor.tenant_id, project_id):
            raise AuthorizationError("CROSS_TENANT_OR_UNKNOWN_PROJECT", f"project {project_id} is not in the caller's tenant")
        self.rbac.require(self.store.roles_for(actor.tenant_id, actor.user_id, project_id), spec.action_type)
        if spec.action_type not in EFFECT_ACTIONS:
            return
        needs_amount = spec.action_type is Permission.ISSUE_ORDER or spec.amount_usd is not None
        amount = parse_usd(spec.amount_usd) if needs_amount else None
        recipients = [_email_parts(r) for r in spec.recipients]
        if spec.action_type is Permission.SEND_MESSAGE and not recipients:
            raise AuthorizationError("RECIPIENT_NOT_ALLOWED", "a send requires at least one recipient")
        now = self.store.clock()
        live = [m for m in self.mandates(actor.tenant_id, project_id) if m.revoked_at is None]
        if not live:
            raise AuthorizationError("NO_MANDATE", f"no active mandate in project {project_id}")
        unexpired = [m for m in live if m.expires_at > now]
        if not unexpired:
            raise AuthorizationError("MANDATE_EXPIRED", "every mandate for this project has expired")
        for m in unexpired:
            if spec.action_type not in m.action_types:
                continue
            if amount is not None and amount > m.max_usd:
                continue
            if all(addr in m.allowed_recipients or domain in m.allowed_domains for addr, domain in recipients):
                return
        raise AuthorizationError("MANDATE_OUT_OF_SCOPE", f"{spec.action_type.value} exceeds every active mandate "
                                                         "(action type, recipients/domains, or amount)")
