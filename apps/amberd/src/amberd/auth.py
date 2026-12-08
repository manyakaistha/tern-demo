"""Authentication for the entire amberd HTTP application.

``BearerAuth`` is the legacy static token (Round 1 demo / local dev). ``IdentityAuth`` (below) is the enterprise path:
verified principals (API key or OIDC JWT, or the static token only when explicitly allowed), tenant/project
isolation on job/HITL/artifact access, RBAC per route and per MCP tool, and actor attribution derived from the
credential. It is opt-in: ``cli`` only uses it when ``AMBER_IDENTITY_DB`` is set.
"""
from __future__ import annotations

import inspect
import sqlite3
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from secrets import compare_digest
from typing import Any
from urllib.parse import parse_qs

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from amber_harness.actor_context import STATE_KEY, STATE_KEY_MCP, ActorScope
from amber_harness.core import EngineError
from amberd.identity.budgets import Budgets, RateLimited
from amberd.identity.mandates import Authorizer
from amberd.identity.models import (
    ActionSpec, AuthError, AuthorizationError, Permission, Principal, Role, WILDCARD_PROJECT,
)
from amberd.identity.sso import OidcVerifier, principal_for
from amberd.identity.store import IdentityStore
from amberd.workspace_store import MAX_ATTACHMENT_BYTES


USAGE_STATE = "amber_usage_access"


@dataclass(frozen=True)
class UsageAccess:
    actor: str
    tenant: str
    projects: dict[str, str] | None  # None is reserved for the explicit local-dev administrator
    admin: bool = False


def _usage_path(path: str) -> str | None:
    path = path.removeprefix("/api").rstrip("/")
    return path if path in ("/v1/usage", "/v1/usage/prices") else None

OAUTH_CALLBACK_PATH = "/api/workspace/connectors/oauth/callback"


def _is_oauth_callback(scope: Scope) -> bool:
    """The provider's browser redirect carries no bearer token; its single-use ``state`` (issued by an authenticated
    ``oauth/start``, 10 minute TTL) is the credential."""
    return scope["method"] == "GET" and scope["path"] == OAUTH_CALLBACK_PATH


class BearerAuth:
    def __init__(self, app: ASGIApp, token: str) -> None:
        if not token or token != token.strip():
            # compare_digest(b"", b"") is True: an empty token would admit a bare "Bearer" header.
            raise ValueError("AMBER_TOKEN must be a non-empty token without surrounding whitespace")
        self.app = app
        self.token = token.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # amberd serves no websockets; refuse rather than pass through
            await send({"type": "websocket.close", "code": 1008})
            return
        if _is_oauth_callback(scope):
            await self.app(scope, receive, send)
            return
        authorizations = [
            value for name, value in scope["headers"] if name.lower() == b"authorization"
        ]
        authorization = authorizations[0] if len(authorizations) == 1 else b""
        scheme, _, credential = authorization.partition(b" ")
        if scheme.lower() != b"bearer" or not compare_digest(credential, self.token):
            response = JSONResponse({"error": "Unauthorized"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        if _usage_path(scope["path"]):
            scope["state"] = {**(scope.get("state") or {}), USAGE_STATE: UsageAccess("legacy_static", "default", None, True)}
        await self.app(scope, receive, send)


def token_from_env(environ: Mapping[str, str]) -> str | None:
    """Return the configured token, None when auth is explicitly unset, or raise on an empty value."""
    if "AMBER_TOKEN" not in environ:
        return None
    token = environ["AMBER_TOKEN"]
    if not token.strip():
        raise SystemExit("AMBER_TOKEN is set but empty; unset it for local open mode or set a real token")
    return token


# ================================================================================================ enterprise path
LEGACY = Principal(actor="legacy_static", tenant_id="legacy", user_id=None, auth_method="legacy_static", legacy=True)
MAX_BODY = 1_000_000
VOICE_BODY = 8 * 1024 * 1024 + 65536
ATTACHMENT_BODY = MAX_ATTACHMENT_BYTES + 262_144  # the attachment upload route only: per-file cap plus multipart overhead
_ATTACHMENT_PATH = re.compile(r"/api/jobs/[^/]+/attachments")
ScopeResolver = Callable[[str, str], "Awaitable[tuple[str, str] | None] | tuple[str, str] | None"]
# kind -> (response list key, row field to match, what the allowed set holds)
_LIST_FILTERS = {"LIST": ("jobs", "job_id", "job"), "LIST_ITEMS_JOB": ("items", "job_id", "job"),
                 "LIST_ITEMS_PROJECT": ("items", "project_id", "project"),
                 "LIST_CONNECTIONS": ("connections", "project_id", "project")}
_JOB_ID_IN_RESPONSE = re.compile(r'\\?"job_id\\?"\s*:\s*\\?"([A-Za-z0-9_.:\-]+)')

# MCP tool -> (permission, resource kind, argument naming the resource)
MCP_TOOLS: dict[str, tuple[Permission, str | None, str | None]] = {
    "create_procurement_job": (Permission.UPDATE_RECORD, "project", None),
    "get_job_state": (Permission.READ, "job", "job_id"),
    "get_verified_report": (Permission.READ, "job", "job_id"),
    "replay_audit_trace": (Permission.READ, "job", "job_id"),
    "list_capabilities": (Permission.READ, None, None),
    "submit_external_event": (Permission.UPDATE_RECORD, "job", "job_id"),
    "steer_job": (Permission.UPDATE_RECORD, "job", "job_id"),
    "cancel_job": (Permission.UPDATE_RECORD, "job", "job_id"),
    "resolve_hitl_approval": (Permission.APPROVE_ACTION, "hitl", "hitl_id"),
}
ACTOR_FIELDS = ("resolved_by", "requested_by", "approved_by", "actor", "reviewer", "connected_by", "assigned_by")  # client-supplied attribution is overwritten


class _Deny(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


def _rest_route(method: str, path: str) -> tuple[Permission | None, str | None, str | None]:
    """(permission, kind, id) for a /api path; kind 'LIST' = scoped listing, 'GLOBAL' = cross-tenant data (legacy only)."""
    parts = [p for p in path.split("/") if p][1:]  # drop "api"
    if parts[:1] == ["assistant"]:
        rest = parts[1:]
        if method == "PUT" and rest == ["autonomy"]:  # switches off human approvals for the tenant: approvers/admins only
            return Permission.APPROVE_ACTION, "ADMIN_ANY", None  # held in at least one visible project
        if (
            (method == "GET" and rest in (["autonomy"], ["brief"], ["threads"], ["routines"], ["speak", "status"]))
            or (method in ("GET", "DELETE") and len(rest) == 2 and rest[0] == "threads")
            or (method == "POST" and (
                rest in (["chat"], ["transcribe"], ["speak"], ["voice", "simulate"], ["routines", "detect"])
                or (len(rest) == 3 and (
                    (rest[0] == "actions" and rest[2] in {"stage", "execute"})
                    or (rest[0] == "routines" and rest[2] == "run")
                ))
            ))
        ):
            return Permission.READ, "MEMBER", None
        raise _Deny(403, "ROUTE_NOT_ALLOWED", "assistant route is not available")
    if parts[:2] == ["settings", "model-connection"]:  # Settings -> Model connections: changing or testing is admin-only
        if method == "GET" and parts == ["settings", "model-connection"]:
            return Permission.READ, "MEMBER", None
        if (method == "PUT" and parts == ["settings", "model-connection"]) or (
                method == "POST" and parts == ["settings", "model-connection", "test"]):
            return Permission.ADMIN_CONNECTIONS, "ADMIN_ANY", None
        raise _Deny(403, "ROUTE_NOT_ALLOWED", "settings route is not available")
    if parts == ["health"]:
        return None, None, None
    if parts == ["session"] and method == "GET":
        return Permission.READ, "MEMBER", None
    if parts == ["operations"] and method == "GET":
        return Permission.ADMIN_CONNECTIONS, "ADMIN_ANY", None
    if method == "GET" and parts in (["activity"], ["activity", "stream"]):
        return Permission.READ, "ACTIVITY", None  # the handler filters to the jobs this principal may read (streams cannot be post-filtered)
    if parts == ["jobs"] and method == "GET":
        return Permission.READ, "LIST", None
    if parts == ["jobs"] and method == "POST":  # composer: create in the project named by X-Amber-Project
        return Permission.UPDATE_RECORD, "PROJECT_HDR", None
    if parts[:1] == ["workspace"]:  # E8 operator workspace (#42): scoped by project; lists are filtered per principal
        rest = parts[1:]
        if method == "GET":
            if rest in (["sources"], ["capabilities"], ["mcp", "presets"]):
                return Permission.READ, "MEMBER", None  # contract/static data, no tenant content
            if rest in (["next-actions"], ["reconciliation"], ["notifications"]):
                return Permission.READ, "LIST_ITEMS_JOB", None
            if rest == ["quarantine"]:
                return Permission.READ, "LIST_ITEMS_PROJECT", None
            if rest in (["mcp", "connections"], ["connectors"]):
                return Permission.READ, "LIST_CONNECTIONS", None
            if rest == ["mcp", "tools"]:
                return Permission.READ, "PROJECT_HDR", None  # tools of the connections in the X-Amber-Project project
            if rest == ["projects"]:
                return Permission.READ, "LIST_PROJECTS", None
            if rest == ["connections", "health"]:
                return Permission.ADMIN_CONNECTIONS, "ADMIN_ANY", None  # registry health is global: admins only
        elif method == "DELETE":
            if len(rest) == 3 and rest[:2] == ["mcp", "connections"]:
                return Permission.ADMIN_CONNECTIONS, "mcpconn", rest[2]
        elif method == "POST":
            if rest == ["mcp", "connections"]:
                return Permission.ADMIN_CONNECTIONS, "PROJECT_HDR", None
            if len(rest) == 4 and rest[:2] == ["mcp", "connections"] and rest[3] == "check":
                return Permission.ADMIN_CONNECTIONS, "mcpconn", rest[2]
            if len(rest) == 4 and rest[:2] == ["mcp", "connections"] and rest[3] == "call":
                return Permission.UPDATE_RECORD, "mcpconn", rest[2]  # write tools are further gated by Unrestricted mode
            if len(rest) == 4 and rest[0] == "connectors" and rest[2:] == ["oauth", "start"]:
                return Permission.ADMIN_CONNECTIONS, "PROJECT_HDR", None
            if len(rest) == 3 and rest[0] == "quarantine" and rest[2] in ("assign", "dismiss"):
                return Permission.UPDATE_RECORD, "quarantine", rest[1]
        raise _Deny(403, "ROUTE_NOT_ALLOWED", "route is not available to tenant-scoped principals")
    if len(parts) >= 2 and parts[0] == "jobs":
        if method == "GET":
            return Permission.READ, "job", parts[1]
        if method == "POST" and parts[2:] in (["steer"], ["external-events"], ["attachments"], ["kill"]):
            return Permission.UPDATE_RECORD, "job", parts[1]
        if method == "POST" and len(parts) == 5 and parts[2] == "incidents" and parts[4] == "ack":
            return Permission.UPDATE_RECORD, "job", parts[1]
        # issue #54: reconciling an UNKNOWN_OUTCOME effect and assigning an owner are approve-level decisions on the job
        if method == "POST" and len(parts) == 5 and parts[2] == "ledger" and parts[4] == "reconcile":
            return Permission.APPROVE_ACTION, "job", parts[1]
        if method == "PUT" and parts[2:] == ["owner"]:
            return Permission.APPROVE_ACTION, "job", parts[1]
    if len(parts) == 3 and parts[0] == "hitl" and parts[2] == "resolve" and method == "POST":
        return Permission.APPROVE_ACTION, "hitl", parts[1]
    if len(parts) == 3 and parts[0] == "artifacts" and parts[2] == "blob" and method == "GET":
        return Permission.READ, "artifact", parts[1]
    if parts[:1] == ["economics"]:
        return Permission.READ, "GLOBAL", None
    raise _Deny(403, "ROUTE_NOT_ALLOWED", "route is not available to tenant-scoped principals")


class IdentityAuth:
    def __init__(self, app: ASGIApp, *, store: IdentityStore, authorizer: Authorizer | None = None,
                 budgets: Budgets | None = None, oidc: OidcVerifier | None = None, static_token: str | None = None,
                 allow_static_token: bool = False, scope_resolver: ScopeResolver | None = None,
                 rate_limit_per_minute: int | None = None) -> None:
        if static_token is not None and (not static_token or static_token != static_token.strip()):
            raise ValueError("static token must be non-empty without surrounding whitespace")
        self.app, self.store, self.oidc = app, store, oidc
        self.authorizer = authorizer or Authorizer(store)
        self.budgets, self.rate_limit = budgets, rate_limit_per_minute
        self.static = static_token.encode() if (static_token and allow_static_token) else None
        self.scope_resolver = scope_resolver or self._store_scope

    async def _store_scope(self, kind: str, rid: str) -> tuple[str, str] | None:
        row = self.store.resource_scope(kind, rid)
        return (row["tenant_id"], row["project_id"]) if row else None

    # ---- authentication ---------------------------------------------------------------------------------------
    def _authenticate(self, scope: Scope) -> Principal:
        values = [v for n, v in scope["headers"] if n.lower() == b"authorization"]
        scheme, _, credential = (values[0] if len(values) == 1 else b"").partition(b" ")
        if scheme.lower() != b"bearer" or not credential:
            raise AuthError("missing bearer credential")
        if self.static is not None and compare_digest(credential, self.static):
            return LEGACY
        token = credential.decode("utf-8", "replace")
        if token.startswith("ak_"):
            return self.store.authenticate_api_key(token)
        if self.oidc is not None and token.count(".") == 2:
            claims = self.oidc.verify(token)
            return principal_for(self.store, self.oidc.config.tenant_id, claims, "oidc")
        raise AuthError("unrecognised credential")

    async def _scope_of(self, p: Principal, kind: str, rid: str) -> str:
        """Project of a resource the principal's tenant owns; anything else is a uniform 404 (no existence oracle)."""
        found = self.scope_resolver(kind, rid)
        found = await found if inspect.isawaitable(found) else found
        if found is None or found[0] != p.tenant_id:
            raise _Deny(404, "NOT_FOUND", f"{kind} {rid} not found")
        return found[1]

    def _authorize(self, p: Principal, project: str, perm: Permission) -> None:
        try:
            self.authorizer.authorize_action(p, project, ActionSpec(perm))
        except AuthorizationError as exc:
            raise _Deny(403, exc.code, exc.message) from None

    # ---- request handling -------------------------------------------------------------------------------------
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        if _is_oauth_callback(scope):
            await self.app(scope, receive, send)
            return
        try:
            p = self._authenticate(scope)
        except AuthError:
            await self._reply(scope, receive, send, 401, "UNAUTHORIZED", "Unauthorized", {"WWW-Authenticate": "Bearer"})
            return
        try:
            if p.legacy:
                if _usage_path(scope["path"]):
                    scope["state"] = {**(scope.get("state") or {}), USAGE_STATE: UsageAccess(p.actor, "default", None, True)}
                if scope["path"].startswith(("/api/assistant/", "/api/settings/")):
                    scope["state"] = {**(scope.get("state") or {}), STATE_KEY: ActorScope(p.actor, p.tenant_id, None)}
                await self.app(scope, receive, send)
                return
            if self.budgets and self.rate_limit:
                try:
                    self.budgets.check_rate(p.tenant_id, WILDCARD_PROJECT, limit=self.rate_limit)
                except RateLimited as exc:
                    raise _Deny(429, "RATE_LIMITED", str(exc)) from None
            await self._scoped(p, scope, receive, send)
        except _Deny as d:
            self.store.audit(p.actor, "http.denied", str(d.status), tenant_id=p.tenant_id,
                             detail={"path": scope["path"], "method": scope["method"], "code": d.code})
            await self._reply(scope, receive, send, d.status, d.code, d.message)

    async def _scoped(self, p: Principal, scope: Scope, receive: Receive, send: Send) -> None:
        method, path = scope["method"], scope["path"]
        body = b""
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            upload = method == "POST" and bool(_ATTACHMENT_PATH.fullmatch(path))
            body = await self._read_body(receive, ATTACHMENT_BODY if upload else VOICE_BODY if path == "/api/assistant/transcribe" else MAX_BODY)
        wrap_send, new_body, register_project, list_filter = send, body, None, None
        actor_project: str | None = None
        activity_jobs: set[str] | None = None
        if usage_path := _usage_path(path):
            access = self._usage_access(p, scope, usage_path)
            scope["state"] = {**(scope.get("state") or {}), USAGE_STATE: access}
        elif path.startswith("/api/") or path == "/api":
            perm, kind, rid = _rest_route(method, path)
            if kind == "GLOBAL":
                raise _Deny(403, "ROUTE_NOT_ALLOWED", "cross-tenant aggregate; tenant-scoped principals cannot read it")
            if kind in _LIST_FILTERS:
                assert p.user_id
                key, field, by = _LIST_FILTERS[kind]
                projects = self.store.visible_projects(p.tenant_id, p.user_id)
                allowed = set(self.store.list_resources("job", p.tenant_id, projects)) if by == "job" else set(projects)
                list_filter = (key, field, allowed)
                if kind in ("LIST", "LIST_ITEMS_JOB"):
                    self._authorize_project_param(p, scope)
            elif kind == "ACTIVITY":
                assert p.user_id
                self._authorize_project_param(p, scope)
                activity_jobs = set(self.store.list_resources("job", p.tenant_id, self.store.visible_projects(p.tenant_id, p.user_id)))
            elif kind == "LIST_PROJECTS":
                assert p.user_id
                list_filter = ("projects", "project_id", set(self.store.visible_projects(p.tenant_id, p.user_id)))
            elif kind == "MEMBER":
                self._authorize(p, self._any_project(p), perm)  # type: ignore[arg-type]
            elif kind == "ADMIN_ANY":
                self._authorize_any(p, perm)  # type: ignore[arg-type]
            elif kind == "PROJECT_HDR":
                project = self._header_project(p, scope)
                self._authorize(p, project, perm)  # type: ignore[arg-type]
                register_project = actor_project = project
            elif kind:
                actor_project = await self._scope_of(p, kind, rid or "")
                self._authorize(p, actor_project, perm)  # type: ignore[arg-type]
            # #54: who this REST request is, in its own ASGI state (project: X-Amber-Project for creates, else the
            # resource's project); rest.py binds it around its in-process tool call, and only there
            scope["state"] = {**(scope.get("state") or {}), STATE_KEY: ActorScope(p.actor, p.tenant_id, actor_project)}
            if activity_jobs is not None:
                scope["state"]["amber_activity_jobs"] = activity_jobs
            if path.startswith("/api/assistant/"):
                assert p.user_id
                with self.store.lock:
                    projects = self.store.visible_projects(p.tenant_id, p.user_id)
                    scope["state"]["amber_assistant_jobs"] = set(self.store.list_resources("job", p.tenant_id, projects))

                async def authorize_assistant_write(kind: str, resource_id: str | None = None) -> ActorScope:
                    try:
                        if kind == "create":
                            project = self._header_project(p, scope)
                            self._authorize(p, project, Permission.UPDATE_RECORD)
                        else:
                            project = await self._scope_of(p, kind, resource_id or "")
                            self._authorize(p, project, Permission.APPROVE_ACTION)
                    except _Deny as exc:
                        self.store.audit(p.actor, "http.denied", str(exc.status), tenant_id=p.tenant_id,
                                         detail={"path": path, "method": method, "code": exc.code})
                        code = "NOT_FOUND" if exc.status == 404 else "PERMISSION_DENIED"
                        raise EngineError(code, exc.message) from None
                    return ActorScope(p.actor, p.tenant_id, project)

                def register_assistant_job(job_id: str, project: str) -> None:
                    self.store.register_resource("job", job_id, p.tenant_id, project)

                scope["state"]["amber_assistant_authorize"] = authorize_assistant_write
                scope["state"]["amber_assistant_register_job"] = register_assistant_job
            if kind in ("hitl", "job", "quarantine", "PROJECT_HDR", "mcpconn") and body and not _ATTACHMENT_PATH.fullmatch(path):
                force = (("resolved_by",) if kind == "hitl" or path.endswith("/reconcile") else ("reviewer",) if kind == "quarantine"
                         else ("connected_by",) if path.endswith("/mcp/connections") else
                         ("actor",) if path.endswith("/call") else
                         ("assigned_by",) if path.endswith("/owner") else
                         ("requested_by",) if path.endswith("/steer") else ())
                new_body = self._stamp(p, body, force)
        else:  # MCP JSON-RPC
            new_body, register_project = await self._check_mcp(p, scope, method, body)
        if list_filter is not None:
            wrap_send = self._filter_list(send, *list_filter)
        elif register_project:
            wrap_send = self._register_jobs(send, p, register_project)
        replay = [new_body]

        async def replay_receive() -> Message:
            if replay:
                return {"type": "http.request", "body": replay.pop(), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive if method in ("POST", "PUT", "PATCH", "DELETE") else receive, wrap_send)

    async def _check_mcp(self, p: Principal, scope: Scope, method: str, body: bytes) -> tuple[bytes, str | None]:
        if method != "POST" or not body:
            return body, None  # session GET/DELETE carry no tool call
        try:
            msg = json.loads(body)
        except ValueError:
            raise _Deny(400, "INVALID_INPUT", "JSON-RPC body must be JSON") from None
        batch = msg if isinstance(msg, list) else [msg]
        create_project: str | None = None
        actors: dict[str, ActorScope] = {}
        for m in batch:
            if not isinstance(m, dict):
                raise _Deny(400, "INVALID_INPUT", "malformed JSON-RPC message")
            rpc = m.get("method", "")
            if rpc == "tools/call":
                params = m.get("params") or {}
                name, args = params.get("name"), params.get("arguments")
                if name not in MCP_TOOLS or not isinstance(args, dict):
                    raise _Deny(403, "TOOL_NOT_ALLOWED", f"tool {name!r} is not available to tenant-scoped principals")
                perm, kind, arg = MCP_TOOLS[name]
                call_project: str | None = None
                if kind == "project":
                    hdr = [v for n, v in scope["headers"] if n.lower() == b"x-amber-project"]
                    project = hdr[0].decode() if len(hdr) == 1 else ""
                    if not self.store.project_in_tenant(p.tenant_id, project):
                        raise _Deny(404, "NOT_FOUND", "project not found")
                    self._authorize(p, project, perm)
                    create_project = call_project = project
                elif kind:
                    call_project = await self._scope_of(p, kind, str(args.get(arg or "", "")))
                    self._authorize(p, call_project, perm)
                else:
                    self._authorize(p, self._any_project(p), perm)
                if m.get("id") is not None:  # per message, so a batch / shared session cannot cross principals
                    actors[str(m["id"])] = ActorScope(p.actor, p.tenant_id, call_project)
                if "resolved_by" in args or name == "resolve_hitl_approval":
                    args["resolved_by"] = p.actor
                if name == "steer_job":
                    args["requested_by"] = p.actor
            elif rpc == "resources/read":
                uri = str((m.get("params") or {}).get("uri", ""))
                mt = re.fullmatch(r"amber://jobs/([^/]+)", uri)
                if not mt:
                    raise _Deny(403, "TOOL_NOT_ALLOWED", "resource not available")
                self._authorize(p, await self._scope_of(p, "job", mt.group(1)), Permission.READ)
            elif rpc.startswith(("resources/", "prompts/", "completion/", "sampling/", "logging/")):
                raise _Deny(403, "TOOL_NOT_ALLOWED", f"{rpc} is not available to tenant-scoped principals")
        if actors:
            scope["state"] = {**(scope.get("state") or {}), STATE_KEY_MCP: actors}
        return json.dumps(msg).encode(), create_project

    def _usage_access(self, p: Principal, scope: Scope, path: str) -> UsageAccess:
        """Resolve authorized jobs before any usage rows are aggregated."""
        assert p.user_id
        visible = self.store.visible_projects(p.tenant_id, p.user_id)
        roles = {project: self.store.roles_for(p.tenant_id, p.user_id, project) for project in visible}
        admin = any(Role.ADMIN in project_roles for project_roles in roles.values())
        if scope["method"] == "PUT":
            if not admin:
                raise _Deny(403, "PERMISSION_DENIED", "price overrides require an administrator")
            jobs = {job: project for project in visible for job in self.store.list_resources("job", p.tenant_id, [project])}
            return UsageAccess(p.actor, p.tenant_id, jobs, True)

        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        wanted = query.get("project", [])
        if path == "/v1/usage" and wanted:
            self._authorize_project_param(p, scope)
            projects = wanted
        elif len(visible) == 1:
            self._authorize(p, visible[0], Permission.READ)
            projects = visible
        else:
            projects = [project for project, project_roles in roles.items()
                        if Permission.USAGE_READ in self.authorizer.rbac.permissions(project_roles)]
            if not projects:
                raise _Deny(403, "PERMISSION_DENIED", "workspace usage requires usage:read")
        jobs = {job: project for project in projects for job in self.store.list_resources("job", p.tenant_id, [project])}
        return UsageAccess(p.actor, p.tenant_id, jobs, admin)

    def _header_project(self, p: Principal, scope: Scope) -> str:
        """The project a create/connect request targets (X-Amber-Project): 404 when it is not in the caller's tenant."""
        hdr = [v for n, v in scope["headers"] if n.lower() == b"x-amber-project"]
        project = hdr[0].decode() if len(hdr) == 1 else ""
        if not self.store.project_in_tenant(p.tenant_id, project):
            raise _Deny(404, "NOT_FOUND", "project not found")
        return project

    def _authorize_project_param(self, p: Principal, scope: Scope) -> None:
        """``?project=`` on a listing: the principal must hold READ in that project (403 otherwise, also for projects of
        another tenant, so the answer is not an existence oracle). The handler then filters in SQL; the response
        post-filter in ``_filter_list`` remains as a second layer."""
        wanted = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("project", [])
        for project in wanted:
            if not self.store.project_in_tenant(p.tenant_id, project):
                raise _Deny(403, "PERMISSION_DENIED", "project is not readable by this principal")
            self._authorize(p, project, Permission.READ)

    def _authorize_any(self, p: Principal, perm: Permission) -> None:
        """Pass if the principal holds ``perm`` in at least one visible project (for global, non-tenant resources)."""
        last: _Deny | None = None
        for project in self.store.visible_projects(p.tenant_id, p.user_id or ""):
            try:
                self._authorize(p, project, perm)
                return
            except _Deny as d:
                last = d
        raise last or _Deny(403, "PERMISSION_DENIED", "principal has no project membership")

    def _any_project(self, p: Principal) -> str:
        projects = self.store.visible_projects(p.tenant_id, p.user_id or "")
        if not projects:
            raise _Deny(403, "PERMISSION_DENIED", "principal has no project membership")
        return projects[0]

    def _stamp(self, p: Principal, body: bytes, force: tuple[str, ...]) -> bytes:
        """Overwrite client-supplied actor fields with the verified actor (REST writes)."""
        try:
            obj = json.loads(body)
        except ValueError:
            return body
        if isinstance(obj, dict):
            for f in ACTOR_FIELDS:
                if f in obj or f in force:
                    obj[f] = p.actor
            return json.dumps(obj).encode()
        return body

    async def _read_body(self, receive: Receive, limit: int = MAX_BODY) -> bytes:
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                break
            chunks.append(msg.get("body", b""))
            size += len(chunks[-1])
            if size > limit:
                raise _Deny(413, "PAYLOAD_TOO_LARGE", "request body too large")
            if not msg.get("more_body"):
                break
        return b"".join(chunks)

    # ---- response wrappers ------------------------------------------------------------------------------------
    def _filter_jobs(self, send: Send, allowed: set[str]) -> Send:
        return self._filter_list(send, "jobs", "job_id", allowed)

    def _filter_list(self, send: Send, key: str, field: str, allowed: set[str]) -> Send:
        """Keep only rows of ``obj[key]`` whose ``field`` is allowed; recompute aggregates so counts cannot leak."""
        start: Message | None = None
        buf: list[bytes] = []

        async def _send(msg: Message) -> None:
            nonlocal start
            if msg["type"] == "http.response.start":
                start = msg
                return
            buf.append(msg.get("body", b""))
            if msg.get("more_body"):
                return
            data = b"".join(buf)
            try:
                obj = json.loads(data)
                obj[key] = [j for j in obj.get(key, []) if j.get(field) in allowed]
                if key == "items" and "total" in obj:
                    obj["total"] = len(obj[key])
                    if "counts" in obj:
                        kept = {k: sum(1 for i in obj[key] if i.get("kind") == k) for k in obj["counts"]}
                        obj["counts"] = {k: n for k, n in kept.items() if n}
                if key == "projects":
                    obj["tenants"] = [t for t in obj.get("tenants", []) if any(x["tenant_id"] == t["tenant_id"] for x in obj[key])]
                data = json.dumps(obj).encode()
            except (ValueError, AttributeError):
                data = json.dumps({key: []}).encode()  # fail closed on anything unparseable
            headers = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]  # type: ignore[index]
            await send({**start, "headers": [*headers, (b"content-length", str(len(data)).encode())]})  # type: ignore[arg-type]
            await send({"type": "http.response.body", "body": data})

        return _send

    def _register_jobs(self, send: Send, p: Principal, project: str) -> Send:
        seen: list[bytes] = []

        async def _send(msg: Message) -> None:
            if msg["type"] == "http.response.body" and sum(map(len, seen)) < 262_144:
                seen.append(msg.get("body", b""))
                if not msg.get("more_body"):
                    m = _JOB_ID_IN_RESPONSE.search(b"".join(seen).decode("utf-8", "replace"))
                    if m:
                        self.store.register_resource("job", m.group(1), p.tenant_id, project)
            await send(msg)

        return _send

    async def _reply(self, scope: Scope, receive: Receive, send: Send, status: int, code: str, message: str,
                     headers: dict[str, str] | None = None) -> None:
        await JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)(scope, receive, send)


def identity_auth_from_env(app: ASGIApp, environ: Mapping[str, str], engine: Any = None, *,
                           store: IdentityStore | None = None,
                           quarantine_project: Callable[[str], str | None] | None = None) -> ASGIApp | None:
    """Wrap ``app`` in ``IdentityAuth`` when ``AMBER_IDENTITY_DB`` is set, else return None (legacy path unchanged).

    The static ``AMBER_TOKEN`` is honoured only with ``AMBER_ALLOW_STATIC_TOKEN=1``. OIDC (optional) needs
    ``AMBER_OIDC_ISSUER``, ``AMBER_OIDC_AUDIENCE``, ``AMBER_OIDC_TENANT`` and ``AMBER_OIDC_JWKS_FILE`` (a local
    JWKS document; no network fetch is performed here).
    """
    from pathlib import Path

    from amberd.identity.sso import IssuerConfig

    db = environ.get("AMBER_IDENTITY_DB")
    if not db:
        return None
    store = store or IdentityStore(db)  # cli shares one store with the REST workspace API (E8)
    oidc = None
    if environ.get("AMBER_OIDC_ISSUER"):
        jwks = Path(environ["AMBER_OIDC_JWKS_FILE"])
        oidc = OidcVerifier(IssuerConfig(environ["AMBER_OIDC_ISSUER"], environ["AMBER_OIDC_AUDIENCE"], environ["AMBER_OIDC_TENANT"]),
                            lambda: json.loads(jwks.read_text(encoding="utf-8")))
    return IdentityAuth(app, store=store, budgets=Budgets(store), oidc=oidc, static_token=token_from_env(environ),
                        allow_static_token=environ.get("AMBER_ALLOW_STATIC_TOKEN") == "1",
                        scope_resolver=(engine_scope_resolver(store, engine, quarantine_project=quarantine_project)
                                        if engine is not None else None),
                        rate_limit_per_minute=int(environ.get("AMBER_RATE_LIMIT_PER_MINUTE", "0")) or None)


def engine_scope_resolver(store: IdentityStore, engine: Any, *,
                          quarantine_project: Callable[[str], str | None] | None = None) -> ScopeResolver:
    """Scope resolver for a running engine: jobs come from the identity store; a HITL ticket / artifact inherits its
    job's scope (artifacts with no job are shared and therefore unscoped = invisible to tenant principals)."""
    def tenant_of(project: str | None) -> tuple[str, str] | None:
        if not project:
            return None
        with store.lock:
            row = store.conn.execute("SELECT tenant_id FROM projects WHERE project_id=?", (project,)).fetchone()
        return (row[0], project) if row else None

    async def resolve(kind: str, rid: str) -> tuple[str, str] | None:
        if kind == "mcpconn":  # E8 remote MCP connection rows live in the identity store
            with store.lock:
                try:
                    row = store.conn.execute("SELECT tenant_id, project_id FROM workspace_mcp_connections"
                                             " WHERE connection_id=?", (rid,)).fetchone()
                except sqlite3.OperationalError:
                    row = None
            return (row[0], row[1]) if row else None
        if kind == "quarantine":  # the gmail store knows the project; the identity store knows its tenant
            return tenant_of(quarantine_project(rid)) if quarantine_project else None
        if kind == "hitl":
            row = await engine.store.read(lambda c: c.execute("SELECT job_id FROM hitl_requests WHERE hitl_id=?", (rid,)).fetchone())
        elif kind == "artifact":
            row = await engine.store.read(lambda c: c.execute("SELECT job_id FROM artifacts WHERE artifact_id=?", (rid,)).fetchone())
        else:
            row, kind = None, kind
        if kind != "job" and not row:
            return None
        job_id = rid if kind == "job" else row["job_id"]
        scope_row = store.resource_scope("job", job_id) if job_id else None
        return (scope_row["tenant_id"], scope_row["project_id"]) if scope_row else None
    return resolve
