"""Isolated SQLite identity store. Every resource read/write is scoped by ``tenant_id`` (+ ``project_id``)."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from secrets import compare_digest

from amberd.identity.models import WILDCARD_PROJECT, AuthError, Principal, Role

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants(tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS projects(
  project_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id), name TEXT NOT NULL,
  UNIQUE(project_id, tenant_id));
CREATE TABLE IF NOT EXISTS users(
  user_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id), subject TEXT NOT NULL,
  email TEXT, active INTEGER NOT NULL DEFAULT 1, UNIQUE(tenant_id, subject));
CREATE TABLE IF NOT EXISTS memberships(
  user_id TEXT NOT NULL REFERENCES users(user_id), tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  project_id TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY(user_id, project_id, role));
CREATE TABLE IF NOT EXISTS api_keys(
  key_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id), tenant_id TEXT NOT NULL,
  secret_hash TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL, revoked_at REAL);
CREATE TABLE IF NOT EXISTS audit_actors(
  audit_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, tenant_id TEXT,
  project_id TEXT, action TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS resources(
  kind TEXT NOT NULL, resource_id TEXT NOT NULL, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
  PRIMARY KEY(kind, resource_id));
"""


class ScopeError(Exception):
    """A resource or project does not belong to the stated tenant (cross-boundary reference)."""


class IdentityStore:
    def __init__(self, path: str = ":memory:", *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # ---- entities ---------------------------------------------------------------------------------------------
    def create_tenant(self, name: str, tenant_id: str | None = None) -> str:
        tid = tenant_id or f"t_{uuid.uuid4().hex[:12]}"
        with self.lock:
            self.conn.execute("INSERT INTO tenants VALUES(?,?,?)", (tid, name, self.clock()))
        return tid

    def create_project(self, tenant_id: str, name: str, project_id: str | None = None) -> str:
        pid = project_id or f"p_{uuid.uuid4().hex[:12]}"
        if pid == WILDCARD_PROJECT:
            raise ValueError("reserved project id")
        with self.lock:
            self.conn.execute("INSERT INTO projects VALUES(?,?,?)", (pid, tenant_id, name))
        return pid

    def project_in_tenant(self, tenant_id: str, project_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM projects WHERE project_id=? AND tenant_id=?",
                                 (project_id, tenant_id)).fetchone() is not None

    def create_user(self, tenant_id: str, subject: str, email: str | None = None) -> str:
        uid = f"u_{uuid.uuid4().hex[:12]}"
        with self.lock:
            self.conn.execute("INSERT INTO users VALUES(?,?,?,?,1)", (uid, tenant_id, subject, email))
        return uid

    def find_user(self, tenant_id: str, subject: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE tenant_id=? AND subject=?", (tenant_id, subject)).fetchone()

    def set_user_active(self, tenant_id: str, user_id: str, active: bool) -> None:
        with self.lock:
            self.conn.execute("UPDATE users SET active=? WHERE user_id=? AND tenant_id=?", (int(active), user_id, tenant_id))

    def grant(self, tenant_id: str, user_id: str, project_id: str, role: Role) -> None:
        if project_id != WILDCARD_PROJECT and not self.project_in_tenant(tenant_id, project_id):
            raise ScopeError(f"project {project_id} is not in tenant {tenant_id}")
        if not self.conn.execute("SELECT 1 FROM users WHERE user_id=? AND tenant_id=?", (user_id, tenant_id)).fetchone():
            raise ScopeError(f"user {user_id} is not in tenant {tenant_id}")
        with self.lock:
            self.conn.execute("INSERT OR IGNORE INTO memberships VALUES(?,?,?,?)", (user_id, tenant_id, project_id, role.value))

    def revoke_grants(self, tenant_id: str, user_id: str) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM memberships WHERE user_id=? AND tenant_id=?", (user_id, tenant_id))

    def roles_for(self, tenant_id: str, user_id: str, project_id: str) -> set[Role]:
        """Roles held in ``project_id`` (project-specific plus tenant-wide). Always tenant-filtered; inactive users: none."""
        rows = self.conn.execute(
            "SELECT m.role FROM memberships m JOIN users u ON u.user_id=m.user_id AND u.tenant_id=m.tenant_id "
            "WHERE m.user_id=? AND m.tenant_id=? AND u.active=1 AND m.project_id IN (?, ?)",
            (user_id, tenant_id, project_id, WILDCARD_PROJECT)).fetchall()
        return {Role(r["role"]) for r in rows}

    def visible_projects(self, tenant_id: str, user_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT m.project_id FROM memberships m JOIN users u ON u.user_id=m.user_id "
            "WHERE m.user_id=? AND m.tenant_id=? AND u.active=1", (user_id, tenant_id)).fetchall()
        ids = {r["project_id"] for r in rows}
        if WILDCARD_PROJECT in ids:
            return [r["project_id"] for r in self.conn.execute("SELECT project_id FROM projects WHERE tenant_id=?", (tenant_id,))]
        return sorted(ids)

    # ---- API keys ---------------------------------------------------------------------------------------------
    def issue_api_key(self, tenant_id: str, user_id: str, *, ttl_seconds: float | None = None) -> str:
        """Return ``ak_<key_id>.<secret>`` once; only a SHA-256 of the 256-bit secret is stored."""
        key_id, secret = uuid.uuid4().hex[:16], secrets.token_urlsafe(32)
        now = self.clock()
        with self.lock:
            self.conn.execute("INSERT INTO api_keys VALUES(?,?,?,?,?,?,NULL)",
                              (key_id, user_id, tenant_id, hashlib.sha256(secret.encode()).hexdigest(), now,
                               now + ttl_seconds if ttl_seconds else None))
        return f"ak_{key_id}.{secret}"

    def revoke_api_key(self, key_id: str) -> None:
        with self.lock:
            self.conn.execute("UPDATE api_keys SET revoked_at=? WHERE key_id=?", (self.clock(), key_id))

    def authenticate_api_key(self, presented: str) -> Principal:
        if not presented.startswith("ak_") or "." not in presented:
            raise AuthError("malformed API key")
        key_id, _, secret = presented[3:].partition(".")
        row = self.conn.execute(
            "SELECT k.*, u.active FROM api_keys k JOIN users u ON u.user_id=k.user_id WHERE k.key_id=?", (key_id,)).fetchone()
        digest = hashlib.sha256(secret.encode()).hexdigest()
        if row is None or not compare_digest(digest, row["secret_hash"]):
            raise AuthError("invalid API key")
        if row["revoked_at"] is not None or not row["active"] or (row["expires_at"] and row["expires_at"] <= self.clock()):
            raise AuthError("API key revoked, expired, or user deactivated")
        return Principal(actor=f"user:{row['user_id']}", tenant_id=row["tenant_id"], user_id=row["user_id"], auth_method="api_key")

    # ---- resources (jobs, HITL tickets, artifacts, events...) -------------------------------------------------
    def register_resource(self, kind: str, resource_id: str, tenant_id: str, project_id: str) -> None:
        if not self.project_in_tenant(tenant_id, project_id):
            raise ScopeError(f"project {project_id} is not in tenant {tenant_id}")
        with self.lock:
            cur = self.conn.execute("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)", (kind, resource_id, tenant_id, project_id))
            if cur.rowcount == 0:
                row = self.resource_scope(kind, resource_id)
                if (row["tenant_id"], row["project_id"]) != (tenant_id, project_id):
                    raise ScopeError(f"{kind} {resource_id} is already owned by another scope")

    def resource_scope(self, kind: str, resource_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT tenant_id, project_id FROM resources WHERE kind=? AND resource_id=?",
                                 (kind, resource_id)).fetchone()

    def list_resources(self, kind: str, tenant_id: str, project_ids: list[str]) -> list[str]:
        """Scoped listing / search: only ids registered under ``tenant_id`` and one of ``project_ids``."""
        if not project_ids:
            return []
        marks = ",".join("?" * len(project_ids))
        return [r["resource_id"] for r in self.conn.execute(
            f"SELECT resource_id FROM resources WHERE kind=? AND tenant_id=? AND project_id IN ({marks}) ORDER BY resource_id",
            (kind, tenant_id, *project_ids))]

    # ---- audit ------------------------------------------------------------------------------------------------
    def audit(self, actor: str, action: str, outcome: str, *, tenant_id: str | None = None,
              project_id: str | None = None, detail: dict | None = None) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO audit_actors(ts,actor,tenant_id,project_id,action,outcome,detail) VALUES(?,?,?,?,?,?,?)",
                              (self.clock(), actor, tenant_id, project_id, action, outcome, json.dumps(detail or {}, sort_keys=True)))

    def audit_rows(self, tenant_id: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit_actors WHERE tenant_id=? ORDER BY audit_id", (tenant_id,)).fetchall()
