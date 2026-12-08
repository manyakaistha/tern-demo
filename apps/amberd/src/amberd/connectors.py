"""Workspace connectors: remote MCP servers the operator (and the assistant) can use (E8 #42, connectors contract).

One ``ConnectorService`` owns the connection rows, the sealed credentials and the calls:

* persistence: ``workspace_mcp_connections`` in the identity store when there is one, otherwise ``<local_dir>/connectors.db``;
* secrets: the Vault when (identity store, vault, tenant) exist, otherwise Fernet-sealed in the local db with the key in
  ``<local_dir>/connectors.key`` (0600). Credentials never leave through any return value;
* discovery and calls: ``RemoteMCPClient`` (a ``tools/call`` is never retried or failed over after it was sent);
* OAuth 2.0 authorization-code + PKCE for the catalog apps whose operator set ``AMBER_OAUTH_<PRESET>_CLIENT_ID``.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from amber_connectors_sdk.remote_mcp import RemoteMCPClient, RemoteMCPError, RemoteMCPOutcomeUnknown
from cryptography.fernet import Fernet, InvalidToken
from jsonschema import Draft202012Validator

log = logging.getLogger("amberd.connectors")

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
OAUTH_TTL_S = 600.0
MAX_PENDING_OAUTH = 200
RESULT_TEXT_MAX = 4000
OAUTH_ENVELOPE = "amber_oauth"  # marks a sealed OAuth token set (JSON); a pasted token is stored as-is
SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_mcp_connections(
  connection_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, preset_id TEXT NOT NULL,
  url TEXT NOT NULL, secret_id TEXT, created_by TEXT NOT NULL, created_at REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'DISCONNECTED', detail TEXT NOT NULL DEFAULT 'not checked yet',
  tools_json TEXT NOT NULL DEFAULT '[]', checked_at REAL);
"""
LOCAL_SECRETS = "CREATE TABLE IF NOT EXISTS local_secrets(secret_id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, created_at REAL NOT NULL);"


def _google(scopes: list[str]) -> dict[str, Any]:
    return {"authorize_url": "https://accounts.google.com/o/oauth2/v2/auth", "token_url": "https://oauth2.googleapis.com/token",
            "scopes": scopes, "extra": {"access_type": "offline", "prompt": "consent"}}


CATALOG: tuple[dict[str, Any], ...] = (
    {"preset_id": "gmail", "label": "Gmail", "category": "Email", "description": "Read and send work email.",
     "url": "https://gmailmcp.googleapis.com/mcp/v1", "auth": "oauth",
     "credential_label": "Google OAuth access token",
     "credential_help": "Create an OAuth client in Google Cloud Console, authorize the Gmail scopes, and paste the access token.",
     "capabilities": ["Search threads", "Read messages", "Send email"],
     "oauth": _google(["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send"])},
    {"preset_id": "m365", "label": "Outlook / Microsoft 365", "category": "Email", "description": "Mail, calendar and files in Microsoft 365.",
     "url": None, "auth": "oauth", "credential_label": "Microsoft Graph access token",
     "credential_help": "Register an app in Microsoft Entra, grant Mail and Calendar permissions, and paste an access token. "
                        "Enter your MCP endpoint under Advanced.",
     "capabilities": ["Read mail", "Send mail", "Calendar events"],
     "oauth": {"authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
               "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
               "scopes": ["offline_access", "Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite"], "extra": {}}},
    {"preset_id": "slack", "label": "Slack", "category": "Chat", "description": "Search channels and post messages.",
     "url": "https://mcp.slack.com/mcp", "auth": "oauth", "credential_label": "Slack user token (xoxp-...)",
     "credential_help": "Create a Slack app, add the channels and chat scopes, install it, and paste the user OAuth token.",
     "capabilities": ["List channels", "Read messages", "Post messages"],
     "oauth": {"authorize_url": "https://slack.com/oauth/v2/authorize", "token_url": "https://slack.com/api/oauth.v2.access",
               "scopes": ["channels:read", "channels:history", "chat:write"], "extra": {}}},
    {"preset_id": "jira", "label": "Jira", "category": "Work tracking", "description": "Search and update Jira issues.",
     "url": "https://mcp.atlassian.com/v2/mcp", "auth": "oauth", "credential_label": "Atlassian API token or OAuth token",
     "credential_help": "Create an API token at id.atlassian.com, or paste an OAuth access token for your site.",
     "capabilities": ["Search issues", "Read issues", "Create and update issues"],
     "oauth": {"authorize_url": "https://auth.atlassian.com/authorize", "token_url": "https://auth.atlassian.com/oauth/token",
               "scopes": ["read:jira-work", "write:jira-work", "offline_access"],
               "extra": {"audience": "api.atlassian.com", "prompt": "consent"}}},
    {"preset_id": "linear", "label": "Linear", "category": "Work tracking", "description": "Read and file Linear issues.",
     "url": "https://mcp.linear.app/mcp", "auth": "oauth", "credential_label": "Linear API key",
     "credential_help": "Create a personal API key under Linear Settings, API, and paste it here.",
     "capabilities": ["Search issues", "Read issues", "Create and update issues"],
     "oauth": {"authorize_url": "https://linear.app/oauth/authorize", "token_url": "https://api.linear.app/oauth/token",
               "scopes": ["read", "write"], "extra": {}}},
    {"preset_id": "custom", "label": "Custom MCP server", "category": "Custom", "description": "Any remote MCP server that speaks Streamable HTTP.",
     "url": None, "auth": "bearer", "credential_label": "Bearer token (optional)",
     "credential_help": "Paste the access token your server expects as a Bearer token, if it needs one.",
     "capabilities": ["Whatever the server offers"]},
)
PUBLIC_FIELDS = ("preset_id", "label", "category", "description", "url", "auth", "credential_label", "credential_help", "capabilities")


class ConnectorError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def deployment_host_denied(url: str) -> str | None:
    """In production only operator-approved MCP hosts (AMBER_MCP_ALLOWED_HOSTS) may be connected, checked or called."""
    from amberd.production import production
    if production():
        allowed = {h.strip().lower() for h in os.environ.get("AMBER_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()}
        if (urlsplit(url).hostname or "").lower() not in allowed:
            return "this MCP host is not approved in AMBER_MCP_ALLOWED_HOSTS by the deployment operator"
    return None


def preset(preset_id: str | None) -> dict[str, Any] | None:
    return next((p for p in CATALOG if p["preset_id"] == preset_id), None)


def _client_id(p: dict[str, Any]) -> str | None:
    return os.environ.get(f"AMBER_OAUTH_{p['preset_id'].upper()}_CLIENT_ID") or None


def valid_mcp_url(url: str) -> str | None:
    """None when acceptable, else the reason. https only (http only to loopback, for local mocks); no userinfo;
    no private/link-local IP literals (metadata endpoints). Hostnames are not resolved here."""
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        u.port  # noqa: B018 (raises on a bad port)
    except ValueError:
        return "malformed URL"
    if u.username or u.password:
        return "credentials must not be embedded in the URL"
    if not host:
        return "an MCP endpoint URL with a host is required"
    loop = host in LOOPBACK
    if u.scheme != "https" and not (u.scheme == "http" and loop):
        return "an https:// MCP endpoint URL is required"
    try:
        ip = ipaddress.ip_address(host)
        if not loop and (ip.is_private or ip.is_link_local or ip.is_loopback or ip.is_reserved or ip.is_unspecified):
            return "private or link-local addresses are not allowed"
    except ValueError:
        pass
    return None


_READ_VERBS = frozenset("get list search read fetch find query describe lookup view show count".split())
_WRITE_VERBS = frozenset(("send post create update delete remove write archive move modify set add reply forward draft upload share "
                          "invite cancel approve pay run execute trigger merge close assign publish edit patch put insert mark "
                          "label star trash").split())


def _name_tokens(name: str) -> list[str]:
    import re
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    return [t.lower() for t in re.split(r"[\s_.\-/:]+", spaced) if t]


def is_safe_read(tool: dict[str, Any] | None) -> bool:
    """The ONE read/write policy. The server's readOnlyHint is untrusted, so it only counts when the tool name also
    starts with a read verb and contains no write/side-effect verb. Unknown tool -> False (fail closed)."""
    if not tool or tool.get("read_only") is not True:
        return False
    toks = _name_tokens(tool.get("name", ""))
    return bool(toks) and toks[0] in _READ_VERBS and not any(t in _WRITE_VERBS for t in toks)


def _tools_of(row: Any) -> list[dict[str, Any]]:
    """Stored tool dicts; rows written before schemas were stored hold plain names."""
    out = []
    for t in json.loads(row["tools_json"] or "[]"):
        out.append(t if isinstance(t, dict) else {"name": str(t), "description": "", "input_schema": {"type": "object"}, "read_only": None})
    return out


class ConnectorService:
    def __init__(self, *, identity_store: Any = None, vault: Any = None, local_dir: Path | None = None) -> None:
        self.identity_store, self.vault = identity_store, vault
        self._pending: dict[str, dict[str, Any]] = {}  # OAuth state -> start params; single use, 10 minute TTL
        self._pending_lock = threading.Lock()
        self._key_path = Path(local_dir) / "connectors.key" if local_dir else None
        self._fernet: Fernet | None = None
        if identity_store is not None:
            self._conn, self._lock = identity_store.conn, identity_store.lock
            with self._lock:
                self._conn.executescript(SCHEMA)
        else:
            if local_dir:
                Path(local_dir).mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(Path(local_dir) / "connectors.db") if local_dir else ":memory:",
                                         check_same_thread=False, isolation_level=None, timeout=10)
            self._conn.row_factory = sqlite3.Row
            self._lock = threading.RLock()
            with self._lock:
                self._conn.executescript(SCHEMA + LOCAL_SECRETS)

    # ------------------------------------------------------------------ catalog / reads
    def catalog(self) -> list[dict[str, Any]]:
        return [{**{k: p.get(k) for k in PUBLIC_FIELDS}, "capabilities": list(p["capabilities"]),
                 "oauth_available": bool(p.get("oauth") and _client_id(p))} for p in CATALOG]

    def _rows(self) -> list[Any]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM workspace_mcp_connections ORDER BY created_at, connection_id")]

    def _row(self, connection_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM workspace_mcp_connections WHERE connection_id=?", (connection_id,)).fetchone()
        return dict(r) if r else None

    @staticmethod
    def _public(c: dict[str, Any]) -> dict[str, Any]:
        tools = _tools_of(c)
        p = preset(c["preset_id"])
        return {"connection_id": c["connection_id"], "project_id": c["project_id"], "preset_id": c["preset_id"],
                "label": p["label"] if p else c["preset_id"], "url": c["url"], "credential_present": bool(c.get("secret_id")),
                "status": "CHECKED" if c.get("checked_at") else "CONFIGURED", "stub": False,
                "health": {"state": c["state"], "detail": c["detail"], "checked_at": c.get("checked_at")},
                "toolsets": [{"name": "tools", "tools": sorted(t["name"] for t in tools), "scopes": []}] if tools else [],
                "tools": [{"name": t["name"], "description": t.get("description", ""), "read_only": is_safe_read(t),
                           "server_read_only": t.get("read_only") is True} for t in tools],
                "connected_by": c["created_by"], "created_at": c["created_at"]}  # never carries the credential

    def list(self, project: str | None = None) -> list[dict[str, Any]]:
        return [self._public(c) for c in self._rows() if project is None or c["project_id"] == project]

    def get(self, connection_id: str) -> dict[str, Any] | None:
        row = self._row(connection_id)
        return self._public(row) if row else None

    # ------------------------------------------------------------------ sealed secrets
    def _local_fernet(self) -> Fernet:
        if self._fernet is None:
            key: bytes | None = None
            if self._key_path is not None and self._key_path.exists():
                key = self._key_path.read_bytes().strip()
            if key is None:
                key = Fernet.generate_key()
                if self._key_path is not None:
                    fd = os.open(self._key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(key)
            self._fernet = Fernet(key)
        return self._fernet

    def _seal(self, tenant: str, project: str, name: str, value: str, by: str) -> str:
        if self.identity_store is not None:
            return self.vault.put(tenant, project, f"mcp:{name}", value.encode(), owner_user_id=by, scopes=["mcp"])
        sid = "ls_" + uuid.uuid4().hex[:12]
        ct = self._local_fernet().encrypt(value.encode())
        with self._lock:
            self._conn.execute("INSERT INTO local_secrets VALUES(?,?,?)", (sid, ct, time.time()))
        return sid

    def _unseal(self, row: dict[str, Any]) -> str | None:
        sid = row.get("secret_id")
        if not sid:
            return None
        if self.identity_store is not None:
            if self.vault is None:
                return None
            return self.vault.get(row["tenant_id"], row["project_id"], sid).decode()
        with self._lock:
            r = self._conn.execute("SELECT ciphertext FROM local_secrets WHERE secret_id=?", (sid,)).fetchone()
        if r is None:
            raise ConnectorError("CREDENTIAL_MISSING", "the stored credential is gone; reconnect")
        try:
            return self._local_fernet().decrypt(bytes(r[0])).decode()
        except InvalidToken:
            raise ConnectorError("CREDENTIAL_MISSING", "the stored credential cannot be decrypted; reconnect") from None

    def _destroy(self, row: dict[str, Any]) -> None:
        sid = row.get("secret_id")
        if not sid:
            return
        if self.identity_store is not None:
            if self.vault is not None:
                try:
                    self.vault.revoke(row["tenant_id"], row["project_id"], sid)
                except Exception:  # noqa: BLE001 - already revoked / vanished: nothing left to destroy
                    log.warning("vault revoke failed for %s", row["connection_id"], exc_info=True)
            return
        with self._lock:
            self._conn.execute("DELETE FROM local_secrets WHERE secret_id=?", (sid,))

    @staticmethod
    def _bearer(secret: str | None) -> str | None:
        if secret and secret.startswith('{"' + OAUTH_ENVELOPE + '"'):
            return json.loads(secret).get("access_token")
        return secret

    # ------------------------------------------------------------------ connect / disconnect
    def _tenant_of(self, project: str) -> str | None:
        if self.identity_store is None or not project:
            return None
        with self.identity_store.lock:
            r = self.identity_store.conn.execute("SELECT tenant_id FROM projects WHERE project_id=?", (project,)).fetchone()
        if r is None:
            raise ConnectorError("NOT_FOUND", "project not found")
        return r[0]

    def connect(self, *, preset_id: str, url: str | None, credential: str | None, project: str, by: str) -> dict[str, Any]:
        p = preset(preset_id)
        url = str(url or (p or {}).get("url") or "").strip()
        if bad := valid_mcp_url(url) or deployment_host_denied(url):
            raise ConnectorError("INVALID_INPUT", bad)
        tenant = self._tenant_of(project)
        if self.identity_store is not None and credential and (tenant is None or self.vault is None):
            raise ConnectorError("UNAVAILABLE", "no credential vault: set AMBER_IDENTITY_DB and AMBER_VAULT_KEYS and name a project (X-Amber-Project)")
        cid = "mcp_" + uuid.uuid4().hex[:12]
        secret_id = self._seal(tenant or "", project, cid, str(credential), by) if credential else None
        row = {"connection_id": cid, "tenant_id": tenant or "", "project_id": project, "preset_id": p["preset_id"] if p else "custom",
               "url": url, "secret_id": secret_id, "created_by": by, "created_at": time.time(), "state": "DISCONNECTED",
               "detail": "not checked yet", "tools_json": "[]", "checked_at": None}
        with self._lock:
            self._conn.execute(
                "INSERT INTO workspace_mcp_connections(connection_id,tenant_id,project_id,preset_id,url,secret_id,created_by,created_at,"
                "state,detail,tools_json,checked_at) VALUES(:connection_id,:tenant_id,:project_id,:preset_id,:url,:secret_id,"
                ":created_by,:created_at,:state,:detail,:tools_json,:checked_at)", row)
        return self._public(row)

    def disconnect(self, connection_id: str) -> bool:
        row = self._row(connection_id)
        if row is None:
            return False
        with self._lock:
            self._conn.execute("DELETE FROM workspace_mcp_connections WHERE connection_id=?", (connection_id,))
        self._destroy(row)
        return True

    # ------------------------------------------------------------------ remote client
    def _client(self, connection_id: str, *, timeout_s: float) -> RemoteMCPClient:
        async def token() -> str | None:
            row = self._row(connection_id)  # re-read: a refresh swaps the sealed secret
            return self._bearer(self._unseal(row)) if row else None

        async def refresh() -> str | None:
            try:
                return await self._refresh(connection_id)
            except Exception:  # noqa: BLE001 - a failed refresh just leaves the connection AUTH_EXPIRED
                log.warning("token refresh failed for %s", connection_id, exc_info=True)
                return None

        row = self._row(connection_id)
        if denied := deployment_host_denied(row["url"]):
            raise ConnectorError("HOST_NOT_APPROVED", denied)
        return RemoteMCPClient(connection_id, [row["url"]], credentials=token, timeout_s=timeout_s,
                               refresh=refresh if (preset(row["preset_id"]) or {}).get("oauth") else None)

    def _store_check(self, connection_id: str, state: str, detail: str, tools: list[dict[str, Any]]) -> None:
        with self._lock:
            self._conn.execute("UPDATE workspace_mcp_connections SET state=?, detail=?, tools_json=?, checked_at=? WHERE connection_id=?",
                               (state, detail[:300], json.dumps(tools), time.time(), connection_id))

    async def check(self, connection_id: str) -> dict[str, Any]:
        """initialize + tools/list; records health and the full tool schemas. Failures are reported in the state, not raised."""
        if self._row(connection_id) is None:
            raise ConnectorError("NOT_FOUND", "connection not found")
        client = self._client(connection_id, timeout_s=10.0)
        tools: list[dict[str, Any]] = []
        try:
            report = await client.check_health()
            if report.state == "CONNECTED":
                tools = [{"name": t.name, "description": t.description, "input_schema": t.input_schema, "read_only": t.read_only}
                         for t in sorted(await client.list_tools(), key=lambda t: t.name)]
            state, detail = report.state, report.detail
        except RemoteMCPError as exc:
            state, detail = client.state, str(exc)
        except Exception as exc:  # noqa: BLE001 - vault errors (revoked/tampered) and anything else: reported, never raised to the UI
            state, detail = "ERROR", f"{type(exc).__name__}: {str(exc)[:200]}"
        self._store_check(connection_id, state, detail, tools)
        return self._public(self._row(connection_id))  # type: ignore[arg-type]

    async def agent_tools(self, project: str | None = None) -> list[dict[str, Any]]:
        out = []
        for c in self._rows():
            if c["state"] != "CONNECTED" or (project is not None and c["project_id"] != project):
                continue
            label = (preset(c["preset_id"]) or {}).get("label", c["preset_id"])
            out += [{"connection_id": c["connection_id"], "connector": c["preset_id"], "label": label, "tool": t["name"],
                     "description": t.get("description", ""), "read_only": is_safe_read(t),
                     "server_read_only": t.get("read_only") is True,
                     "input_schema": t.get("input_schema") or {"type": "object"}} for t in _tools_of(c)]
        return out

    async def call(self, connection_id: str, tool: str, arguments: dict[str, Any], *, actor: str, auto: bool = False,
                   allow_write: bool = False) -> dict[str, Any]:
        row = self._row(connection_id)
        if row is None:
            raise ConnectorError("NOT_FOUND", "connection not found")
        spec = next((t for t in _tools_of(row) if t["name"] == tool), None)
        if spec is None:
            raise ConnectorError("NOT_FOUND", f"{tool!r} is not a tool of this connection; check the connection again")
        if not is_safe_read(spec) and not allow_write:
            raise ConnectorError("APPROVAL_REQUIRED", f"{tool!r} may change data and needs approval")
        if not isinstance(arguments, dict):
            raise ConnectorError("INVALID_ARGUMENTS", "arguments must be an object")
        errs = sorted(Draft202012Validator(spec.get("input_schema") or {"type": "object"}).iter_errors(arguments),
                      key=lambda e: list(e.absolute_path))
        if errs:
            raise ConnectorError("INVALID_ARGUMENTS", "; ".join(f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}" for e in errs[:3])[:500])
        log.info("connector call %s %s by=%s auto=%s read_only=%s", connection_id, tool, actor, auto, is_safe_read(spec))
        res: dict[str, Any] = {"ok": False, "is_error": True, "text": "", "structured": None, "outcome_unknown": False,
                               "connection_id": connection_id, "tool": tool, "called_at": time.time()}
        client = self._client(connection_id, timeout_s=30.0)
        try:
            r = await client.call_tool(tool, arguments)  # never retried after send
            res.update(ok=not r.is_error, is_error=r.is_error, text=r.text, structured=r.structured)
        except RemoteMCPOutcomeUnknown as exc:
            res.update(text=str(exc), outcome_unknown=True)
        except RemoteMCPError as exc:
            res.update(text=str(exc))
            if exc.code == "AUTH_EXPIRED":
                self._store_check(connection_id, "AUTH_EXPIRED", str(exc), _tools_of(row))
        except Exception as exc:  # noqa: BLE001 - vault/credential problems: reported as a failed call
            res.update(text=f"{type(exc).__name__}: {str(exc)[:200]}")
        res["text"] = str(res["text"])[:RESULT_TEXT_MAX]
        return res

    # ------------------------------------------------------------------ OAuth 2.0 authorization code + PKCE
    async def oauth_start(self, *, preset_id: str, project: str, redirect_uri: str, by: str = "oauth") -> dict[str, Any]:
        p = preset(preset_id)
        cfg, client_id = (p or {}).get("oauth"), _client_id(p) if p else None
        if p is None or not cfg or not client_id:
            raise ConnectorError("OAUTH_NOT_CONFIGURED", f"set AMBER_OAUTH_{str(preset_id).upper()}_CLIENT_ID (and _CLIENT_SECRET) to enable OAuth for this app")
        if urlsplit(redirect_uri).scheme not in ("http", "https"):
            raise ConnectorError("INVALID_INPUT", "redirect_uri must be an http(s) URL")
        tenant = self._tenant_of(project)
        if self.identity_store is not None and (tenant is None or self.vault is None):
            raise ConnectorError("UNAVAILABLE", "OAuth needs a project and a credential vault")
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        now = time.time()
        with self._pending_lock:
            for k in [k for k, v in self._pending.items() if v["expires"] < now]:
                del self._pending[k]
            if len(self._pending) >= MAX_PENDING_OAUTH:
                raise ConnectorError("UNAVAILABLE", "too many OAuth sign-ins in progress; try again shortly")
            self._pending[state] = {"preset_id": p["preset_id"], "project": project, "redirect_uri": redirect_uri,
                                    "verifier": verifier, "by": by, "expires": now + OAUTH_TTL_S}
        q = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": " ".join(cfg["scopes"]),
             "state": state, "code_challenge": challenge, "code_challenge_method": "S256", **cfg.get("extra", {})}
        return {"url": f"{cfg['authorize_url']}?{urlencode(q)}"}

    def oauth_cancel(self, state: str) -> None:
        with self._pending_lock:
            self._pending.pop(state, None)

    async def _token_request(self, preset_id: str, form: dict[str, str]) -> dict[str, Any]:
        p = preset(preset_id)
        cfg, client_id = (p or {}).get("oauth"), _client_id(p) if p else None
        if not cfg or not client_id:
            raise ConnectorError("OAUTH_NOT_CONFIGURED", "OAuth is not configured for this app")
        data = {**form, "client_id": client_id}
        if sec := os.environ.get(f"AMBER_OAUTH_{preset_id.upper()}_CLIENT_SECRET"):
            data["client_secret"] = sec
        try:
            async with httpx.AsyncClient(timeout=15.0) as http:
                r = await http.post(cfg["token_url"], data=data, headers={"Accept": "application/json"})
            body = r.json() if r.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            raise ConnectorError("OAUTH_EXCHANGE_FAILED", f"token endpoint unreachable ({type(exc).__name__})") from None
        access = body.get("access_token") or (body.get("authed_user") or {}).get("access_token") if isinstance(body, dict) else None
        if r.status_code != 200 or not access:
            why = str(body.get("error_description") or body.get("error") or r.status_code)[:150] if isinstance(body, dict) else str(r.status_code)
            raise ConnectorError("OAUTH_EXCHANGE_FAILED", f"the provider refused the sign-in ({why})")
        return {"access_token": access, "refresh_token": body.get("refresh_token"),
                "expires_at": time.time() + float(body["expires_in"]) if str(body.get("expires_in", "")).replace(".", "", 1).isdigit() else None}

    async def oauth_callback(self, *, state: str, code: str) -> dict[str, Any]:
        with self._pending_lock:
            pend = self._pending.pop(state, None)  # single use, whatever happens next
        if pend is None or pend["expires"] < time.time():
            raise ConnectorError("OAUTH_STATE_INVALID", "this sign-in link is unknown, expired or already used; start again")
        tok = await self._token_request(pend["preset_id"], {"grant_type": "authorization_code", "code": code,
                                                              "redirect_uri": pend["redirect_uri"], "code_verifier": pend["verifier"]})
        conn = self.connect(preset_id=pend["preset_id"], url=None, credential=json.dumps({OAUTH_ENVELOPE: 1, **tok}),
                            project=pend["project"], by=pend["by"])
        return await self.check(conn["connection_id"])

    async def _refresh(self, connection_id: str) -> str | None:
        row = self._row(connection_id)
        raw = self._unseal(row) if row else None
        if not raw or not raw.startswith('{"' + OAUTH_ENVELOPE + '"'):
            return None
        env = json.loads(raw)
        if not env.get("refresh_token"):
            return None
        tok = await self._token_request(row["preset_id"], {"grant_type": "refresh_token", "refresh_token": env["refresh_token"]})
        tok["refresh_token"] = tok["refresh_token"] or env["refresh_token"]  # providers may omit it on refresh
        new = self._seal(row["tenant_id"], row["project_id"], connection_id, json.dumps({OAUTH_ENVELOPE: 1, **tok}), row["created_by"])
        with self._lock:
            self._conn.execute("UPDATE workspace_mcp_connections SET secret_id=? WHERE connection_id=?", (new, connection_id))
        self._destroy(row)
        return tok["access_token"]
