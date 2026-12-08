"""Production admission, private installation bootstrap, and minimal health probes."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml
from starlette.responses import JSONResponse

from amberd.identity.models import Role
from amberd.identity.store import IdentityStore
from amberd.identity.vault import Keyring


class ProductionError(ValueError):
    """Unsafe deployment configuration. Messages must never contain credentials."""


def production(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    mode = env.get("AMBER_ENV", "development")
    if mode not in {"development", "test", "production"}:
        raise ProductionError("AMBER_ENV must be development, test, or production")
    return mode == "production"


def public_origin(value: str) -> str:
    try:
        u = urlsplit(value)
        _ = u.port
    except ValueError:
        raise ProductionError("AMBER_PUBLIC_URL is not a valid origin") from None
    if (not u.hostname or u.username or u.password or u.query or u.fragment
            or u.path not in {"", "/"} or u.scheme not in {"http", "https"}):
        raise ProductionError("AMBER_PUBLIC_URL must be an absolute HTTP origin without credentials, path, or query")
    if u.scheme != "https" and u.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ProductionError("AMBER_PUBLIC_URL requires HTTPS outside loopback")
    host = u.hostname.lower()
    if any(ord(c) <= 32 for c in value) or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-:" for c in host):
        raise ProductionError("AMBER_PUBLIC_URL has an invalid host")
    host = f"[{host}]" if ":" in host else host
    port = u.port
    authority = host if port is None or (u.scheme, port) in {("https", 443), ("http", 80)} else f"{host}:{port}"
    return f"{u.scheme}://{authority}"


def positive_number(env: Mapping[str, str], name: str, default: str, *, zero: bool = False) -> float:
    try:
        n = float(env.get(name, default))
        if not math.isfinite(n) or (n < 0 if zero else n <= 0):
            raise ValueError
    except ValueError:
        raise ProductionError(f"{name} must be a finite {'nonnegative' if zero else 'positive'} number") from None
    return n


@dataclass(frozen=True)
class Profile:
    enabled: bool
    origin: str | None = None
    min_free_bytes: int = 0
    required_servers: frozenset[str] = frozenset()


def validate(a: Any, environ: Mapping[str, str] | None = None) -> Profile:
    """No network calls, directory creation, schema initialization, or secret output."""
    env = os.environ if environ is None else environ
    if not production(env):
        return Profile(False)
    problems: list[str] = []
    if getattr(a, "eval_fixtures", False) or getattr(a, "clock_file", None):
        problems.append("production refuses evaluation fixtures and simulated clocks")
    if getattr(a, "transport", "http") != "http":
        problems.append("production requires the authenticated HTTP transport")
    if "AMBER_TOKEN" in env or env.get("AMBER_ALLOW_STATIC_TOKEN", "0") != "0":
        problems.append("production refuses legacy static-token authentication")
    for name in ("AMBER_CHAOS_KILL", "AMBER_EMAIL_CHAOS_FILE", "AMBER_FIXTURE", "AMBER_SCHEDULER_STALL_FILE"):
        if env.get(name):
            problems.append(f"production refuses {name}")
    try:
        origin = public_origin(env.get("AMBER_PUBLIC_URL", ""))
    except ProductionError as exc:
        problems.append(str(exc))
        origin = None
    try:
        rate = positive_number(env, "AMBER_RATE_LIMIT_PER_MINUTE", "0")
        if rate != int(rate):
            problems.append("AMBER_RATE_LIMIT_PER_MINUTE must be an integer")
        minimum = int(positive_number(env, "AMBER_MIN_FREE_DISK_MB", "128") * 1024 * 1024)
        positive_number(env, "AMBER_HEALTH_PROBE_SECONDS", "15")
        positive_number(env, "AMBER_SCHEDULER_STALL_SECONDS", "30")
    except ProductionError as exc:
        problems.append(str(exc))
        minimum = 0
    try:
        Keyring.from_env(env)
    except Exception:
        problems.append("AMBER_VAULT_KEYS must contain valid 32-byte keys")
    db = env.get("AMBER_IDENTITY_DB", "")
    if not db or not Path(db).is_absolute() or not Path(db).is_file():
        problems.append("AMBER_IDENTITY_DB must name an existing absolute database path; run amberd bootstrap first")
    else:
        try:
            with sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True) as c:
                if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError
                admin = c.execute("SELECT 1 FROM memberships m JOIN users u ON u.user_id=m.user_id "
                                  "JOIN projects p ON p.tenant_id=m.tenant_id AND (m.project_id=p.project_id OR m.project_id='*') "
                                  "WHERE u.active=1 AND m.role='admin' LIMIT 1").fetchone()
                if not admin:
                    problems.append("identity database requires an active administrator with a project membership")
        except (sqlite3.Error, ValueError):
            problems.append("identity database is invalid or has not been bootstrapped")
    paths = []
    for name in ("db", "blob_dir"):
        p = Path(getattr(a, name, "") or "")
        if not p.is_absolute() or str(p) == ":memory:":
            problems.append(f"production --{name.replace('_', '-')} requires an absolute persistent path")
        paths.append(p)
    if db and paths[0].absolute() == Path(db).absolute():
        problems.append("identity and harness databases must be separate files")
    for p in paths:
        parent = p if p.is_dir() else p.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK):
            problems.append("persistent state parents must exist and be writable")
            break
    required = frozenset(x.strip() for x in env.get("AMBER_REQUIRED_SERVERS", "").split(",") if x.strip())
    try:
        config = Path(a.config)
        servers = (yaml.safe_load((config / "servers.yaml").read_text()) or {}).get("servers", [])
        active = [s for s in servers if s.get("enabled")]
        names = [s["server"] for s in active]
        if not active:
            problems.append("production requires at least one configured MCP service")
        if len(names) != len(set(names)):
            problems.append("enabled MCP server names must be unique")
        if not required <= set(names):
            problems.append("AMBER_REQUIRED_SERVERS contains a server that is not enabled")
        required = required or frozenset(names)
        for s in active:
            u = urlsplit(s["url"])
            if (u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password or u.query or u.fragment
                    or (u.scheme == "http" and u.hostname not in {"127.0.0.1", "localhost", "::1"})):
                problems.append("MCP service URLs require HTTPS or internal loopback, without credentials or query strings")
            secret_env = s.get("bearer_token_env")
            if secret_env and (not re.fullmatch(r"[A-Z][A-Z0-9_]*", secret_env) or not env.get(secret_env, "").strip()):
                problems.append("an MCP service credential environment variable is missing or invalid")
            if u.hostname not in {"127.0.0.1", "localhost", "::1"} and not secret_env:
                problems.append("remote MCP services require bearer_token_env")
        for file in ("pricing.yaml", "policy.yaml"):
            if not (config / file).is_file():
                problems.append(f"production config requires {file}")
        if not (config / "templates").is_dir():
            problems.append("production config requires a templates directory")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        problems.append("production MCP configuration is unreadable or malformed")
    if problems:
        raise ProductionError("; ".join(dict.fromkeys(problems)))
    return Profile(True, origin, minimum, required)


def _private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def bootstrap(state_dir: str, *, tenant_name: str, project_name: str, admin_subject: str, url: str,
              secrets_dir: str | None = None) -> dict[str, Any]:
    origin = public_origin(url)
    root = Path(state_dir)
    if not root.is_absolute() or (root.exists() and any(root.iterdir())):
        raise ProductionError("bootstrap requires an absolute, empty state directory")
    private = Path(secrets_dir) if secrets_dir else root.with_name(root.name + "-secrets")
    if (not private.is_absolute() or private.resolve().is_relative_to(root.resolve())
            or root.resolve().is_relative_to(private.resolve()) or (private.exists() and any(private.iterdir()))):
        raise ProductionError("bootstrap requires a separate absolute, empty secrets directory outside the data directory")
    for name, value in {"tenant name": tenant_name, "project name": project_name, "administrator subject": admin_subject}.items():
        if not value.strip() or any(ord(c) < 32 for c in value):
            raise ProductionError(f"{name} must be nonempty without control characters")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        root.chmod(0o700)
        private.chmod(0o700)
    (root / "blobs").mkdir(mode=0o700)
    # Precreate privately; SQLite inherits the mode rather than the process umask.
    _private_write(root / "identity.db", "")
    store = IdentityStore(str(root / "identity.db"))
    try:
        tenant = store.create_tenant(tenant_name)
        project = store.create_project(tenant, project_name)
        user = store.create_user(tenant, admin_subject, admin_subject if "@" in admin_subject else None)
        store.grant(tenant, user, project, Role.ADMIN)
        key = store.issue_api_key(tenant, user, ttl_seconds=30 * 86400)
        store.audit(f"user:{user}", "installation.bootstrap", "created", tenant_id=tenant, project_id=project)
    finally:
        store.close()
    _private_write(private / "admin.key", key + "\n")
    # JSON quoting is accepted by the deployment env loader and keeps whitespace literal.
    env = {"AMBER_ENV": "production", "AMBER_IDENTITY_DB": str(root / "identity.db"),
           "AMBER_VAULT_KEYS": "primary:" + Keyring.generate_key(), "AMBER_PUBLIC_URL": origin,
           "AMBER_RATE_LIMIT_PER_MINUTE": "120", "AMBER_MIN_FREE_DISK_MB": "128"}
    _private_write(private / "secrets.env", "".join(f"{k}={json.dumps(v)}\n" for k, v in env.items()))
    result = {"ok": True, "tenant_id": tenant, "project_id": project, "admin_user_id": user,
              "identity_db": str(root / "identity.db"), "credential_file": str(private / "admin.key"),
              "environment_file": str(private / "secrets.env"), "credential_ttl_days": 30,
              "key_id": key[3:].partition(".")[0]}
    _private_write(root / "bootstrap.json", json.dumps(result, indent=2) + "\n")
    return result


def issue_key(identity_db: str, tenant_id: str, user_id: str, out: str, ttl_days: float) -> dict[str, Any]:
    """Local installation administrator operation; never returns the secret through stdout."""
    if not math.isfinite(ttl_days) or not 0 < ttl_days <= 365:
        raise ProductionError("credential lifetime must be greater than zero and at most 365 days")
    db, target = Path(identity_db), Path(out)
    if not db.is_file() or not db.is_absolute() or not target.is_absolute() or not target.parent.is_dir():
        raise ProductionError("credential administration requires an existing absolute database and output parent")
    store = IdentityStore(str(db))
    key = None
    try:
        with store.lock:
            row = store.conn.execute("SELECT active FROM users WHERE tenant_id=? AND user_id=?", (tenant_id, user_id)).fetchone()
            if row is None or not row[0]:
                raise ProductionError("active user not found in the requested tenant")
        if target.exists():
            raise ProductionError("credential output already exists; choose a new file")
        key = store.issue_api_key(tenant_id, user_id, ttl_seconds=ttl_days * 86400)
        try:
            _private_write(target, key + "\n")
        except OSError:
            store.revoke_api_key(key[3:].partition(".")[0])
            raise ProductionError("could not create private credential output") from None
        key_id = key[3:].partition(".")[0]
        store.audit("local:credential-admin", "credential.issued", "created", tenant_id=tenant_id,
                    detail={"key_id": key_id, "user_id": user_id, "ttl_days": ttl_days})
        return {"ok": True, "key_id": key_id, "credential_file": str(target), "ttl_days": ttl_days}
    finally:
        store.close()


def revoke_key(identity_db: str, key_id: str) -> dict[str, Any]:
    if not Path(identity_db).is_absolute() or not Path(identity_db).is_file() or not re.fullmatch(r"[a-f0-9]{16}", key_id):
        raise ProductionError("credential revocation requires an existing absolute identity database and a valid key ID")
    store = IdentityStore(identity_db)
    try:
        with store.lock:
            row = store.conn.execute("SELECT tenant_id FROM api_keys WHERE key_id=?", (key_id,)).fetchone()
            if row is None:
                raise ProductionError("credential key ID not found")
            store.revoke_api_key(key_id)
            store.audit("local:credential-admin", "credential.revoked", "revoked", tenant_id=row[0], detail={"key_id": key_id})
        return {"ok": True, "key_id": key_id, "revoked": True}
    finally:
        store.close()


def add_user(identity_db: str, tenant_id: str, project_id: str, subject: str, role: str,
             out: str, ttl_days: float) -> dict[str, Any]:
    if (not math.isfinite(ttl_days) or not 0 < ttl_days <= 365 or not subject.strip()
            or any(ord(c) < 32 for c in subject)):
        raise ProductionError("user subject and credential lifetime are invalid")
    if not Path(identity_db).is_absolute() or not Path(identity_db).is_file() or not Path(out).is_absolute():
        raise ProductionError("user administration requires absolute identity and credential paths")
    if Path(out).exists() or not Path(out).parent.is_dir():
        raise ProductionError("choose a new credential file in an existing private directory")
    store = IdentityStore(identity_db)
    try:
        if not store.project_in_tenant(tenant_id, project_id):
            raise ProductionError("project not found in the requested tenant")
        if store.find_user(tenant_id, subject):
            raise ProductionError("user already exists; use issue-key to rotate credentials")
        user = store.create_user(tenant_id, subject, subject if "@" in subject else None)
        store.grant(tenant_id, user, project_id, Role(role))
        store.audit("local:credential-admin", "user.created", "created", tenant_id=tenant_id, project_id=project_id,
                    detail={"user_id": user, "role": role})
    finally:
        store.close()
    result = issue_key(identity_db, tenant_id, user, out, ttl_days)
    return {**result, "user_id": user, "tenant_id": tenant_id, "project_id": project_id, "role": role}


def deactivate_user(identity_db: str, tenant_id: str, user_id: str) -> dict[str, Any]:
    if not Path(identity_db).is_absolute() or not Path(identity_db).is_file():
        raise ProductionError("user administration requires an existing absolute identity path")
    store = IdentityStore(identity_db)
    try:
        with store.lock:
            if not store.conn.execute("SELECT 1 FROM users WHERE user_id=? AND tenant_id=?", (user_id, tenant_id)).fetchone():
                raise ProductionError("user not found in the requested tenant")
            store.set_user_active(tenant_id, user_id, False)
            store.audit("local:credential-admin", "user.deactivated", "deactivated", tenant_id=tenant_id, detail={"user_id": user_id})
        return {"ok": True, "user_id": user_id, "active": False}
    finally:
        store.close()


class Operations:
    def __init__(self, engine: Any, scheduler: asyncio.Task | None, endpoints: Mapping[str, Any], profile: Profile) -> None:
        self.engine, self.scheduler, self.endpoints, self.profile = engine, scheduler, endpoints, profile
        self.started_at = time.monotonic()
        self.stopping = False
        self._probe_lock = asyncio.Lock()
        self._last_probe = float("-inf")
        self._probe_interval = positive_number(os.environ, "AMBER_HEALTH_PROBE_SECONDS", "15")
        self._scheduler_stall_seconds = positive_number(os.environ, "AMBER_SCHEDULER_STALL_SECONDS", "30")
        self._probe_ok: dict[str, bool] = {}

    async def refresh_services(self, *, force: bool = False) -> None:
        if self._probe_lock.locked() or (not force and time.monotonic() - self._last_probe < self._probe_interval):
            return
        async with self._probe_lock:
            if not force and time.monotonic() - self._last_probe < self._probe_interval:
                return
            self._last_probe = time.monotonic()
            async def probe(name: str, endpoint: Any) -> None:
                try:
                    self._probe_ok[name] = await asyncio.wait_for(endpoint.check_health(), 4)
                except (Exception, TimeoutError):
                    self._probe_ok[name] = False
            await asyncio.gather(*(probe(name, ep) for name, ep in self.endpoints.items()))

    async def snapshot(self) -> dict[str, Any]:
        if self.profile.enabled and not self.stopping:
            await self.refresh_services()
        tick_started = getattr(self.engine, "_scheduler_tick_started", None)
        wake_requested = getattr(self.engine, "_wake_requested_at", None)
        now = time.monotonic()
        stalled = (
            (tick_started is not None and (now - tick_started) >= self._scheduler_stall_seconds)
            or (self.scheduler is not None and wake_requested is not None
                and (now - wake_requested) >= self._scheduler_stall_seconds)
        )
        checks: dict[str, bool] = {
            "scheduler": (self.engine.started
                          and (self.scheduler is None or not self.scheduler.done())
                          and not self.stopping
                          and not stalled)
        }
        try:
            db_raw = str(self.engine.store.path)
            if db_raw != ":memory:":
                db_path = Path(db_raw)
                if not (os.access(db_path, os.R_OK | os.W_OK) and os.access(db_path.parent, os.R_OK | os.W_OK)):
                    raise PermissionError("database path is not readable and writable")

            def _check_db(c: sqlite3.Connection) -> bool:
                c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                prev_timeout = int(c.execute("PRAGMA busy_timeout").fetchone()[0])
                try:
                    c.execute("PRAGMA busy_timeout=100")
                    c.execute("BEGIN IMMEDIATE")
                    c.execute("ROLLBACK")
                finally:
                    c.execute(f"PRAGMA busy_timeout={prev_timeout}")
                return True

            checks["database"] = await asyncio.wait_for(self.engine.store.read(_check_db), 2)
        except Exception:
            checks["database"] = False
        try:
            base = Path(self.engine.store.path).parent
            free = shutil.disk_usage(base).free
            checks["disk"] = free >= self.profile.min_free_bytes
        except OSError:
            free = None
            checks["disk"] = False
        services = {name: {"pinned": ep.pinned, "healthy": ep.healthy and self._probe_ok.get(name, not self.profile.enabled),
                          "circuit_open": ep.breaker_open}
                    for name, ep in self.endpoints.items()}
        checks["required_services"] = all(services.get(name, {}).get("healthy", False)
                                         for name in self.profile.required_servers)
        return {"status": "ready" if all(checks.values()) else "not_ready", "checks": checks, "services": services,
                "storage_free_bytes": free, "minimum_free_bytes": self.profile.min_free_bytes,
                "uptime_seconds": round(time.monotonic() - self.started_at), "deployment": "single_owner",
                "profile": "production" if self.profile.enabled else "development"}


class ProductionBoundary:
    """Public probes are minimal. Customer routes remain behind identity middleware."""

    def __init__(self, app: Any, operations: Operations) -> None:
        self.app, self.operations = app, operations

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path in {"/health/live", "/health/ready"} and scope["method"] in {"GET", "HEAD"}:
            snapshot = await self.operations.snapshot() if path.endswith("ready") else None
            ok = snapshot is None or snapshot["status"] == "ready"
            await JSONResponse({"status": "live" if snapshot is None else snapshot["status"]},
                               status_code=200 if ok else 503,
                               headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        if self.operations.profile.enabled:
            origin = [v.decode("latin-1") for k, v in scope["headers"] if k.lower() == b"origin"]
            if origin and (len(origin) != 1 or origin[0] != self.operations.profile.origin):
                await JSONResponse({"error": {"code": "ORIGIN_DENIED", "message": "Origin is not allowed"}},
                                   status_code=403)(scope, receive, send)
                return
        async def secured(message: Any) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []),
                           (b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                           (b"cache-control", b"no-store"), (b"x-frame-options", b"DENY")]}
            await send(message)
        await self.app(scope, receive, secured)
