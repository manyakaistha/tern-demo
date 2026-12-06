"""OPTIONAL direct-REST fallback (the primary path is the remote Gmail MCP server in ``remote_client.py``, which uses
injected credentials and runs no consent flow). Gmail OAuth 2.0 connection lifecycle: PKCE authorization URL, state validation, code exchange, refresh, revoke.

* Least privilege: ``gmail.readonly`` only. ``gmail.send`` is requested ONLY when ``send_enabled=True`` (this package
  never sends mail; the flag exists so the consent screen matches what is enabled).
* Tokens are encrypted at rest (Fernet) inside the connection record keyed by ``(tenant_id, project_id, mailbox)``.
* A refresh that fails with ``invalid_grant`` (user revoked access / token expired by Google) moves ONLY that mailbox to
  ``AUTH_EXPIRED`` and records a health alert; other mailboxes are untouched.
* All HTTP goes through the injected ``HttpTransport``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken

from mcp_gmail.store import GmailStore
from mcp_gmail.transport import HttpTransport

SCOPE_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_SEND = "https://www.googleapis.com/auth/gmail.send"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1"
STATE_TTL = timedelta(minutes=10)
REFRESH_SKEW = timedelta(seconds=60)

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class OAuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class AuthExpired(OAuthError):
    def __init__(self, mailbox_id: str, message: str = "refresh token is no longer valid") -> None:
        super().__init__("AUTH_EXPIRED", message)
        self.mailbox_id = mailbox_id


@dataclass(frozen=True)
class OAuthConfig:
    client_id: str
    client_secret: str | None
    redirect_uri: str
    send_enabled: bool = False
    auth_url: str = AUTH_URL
    token_url: str = TOKEN_URL
    revoke_url: str = REVOKE_URL

    @property
    def scopes(self) -> list[str]:
        return [SCOPE_READONLY, *([SCOPE_SEND] if self.send_enabled else [])]


class TokenCipher:
    """Fernet envelope for token JSON. The key comes from the environment (``AMBER_GMAIL_TOKEN_KEY``) or a generated
    test key; it is never stored next to the data."""

    def __init__(self, key: bytes) -> None:
        self._f = Fernet(key)

    @staticmethod
    def generate_key() -> bytes:
        return Fernet.generate_key()

    def seal(self, tokens: dict[str, object]) -> bytes:
        return self._f.encrypt(json.dumps(tokens, sort_keys=True).encode())

    def open(self, blob: bytes) -> dict[str, object]:
        try:
            return json.loads(self._f.decrypt(bytes(blob)))
        except InvalidToken as e:
            raise OAuthError("TOKEN_DECRYPT_FAILED", "stored token cannot be decrypted with the configured key") from e


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class OAuthFlow:
    def __init__(self, store: GmailStore, cfg: OAuthConfig, transport: HttpTransport, cipher: TokenCipher, *,
                 clock: Clock = utcnow, token_urlsafe: Callable[[int], str] = secrets.token_urlsafe) -> None:
        self.store, self.cfg, self.http, self.cipher, self.clock, self._rand = store, cfg, transport, cipher, clock, token_urlsafe

    # ---- 1. authorization URL (PKCE S256 + single-use state) ---------------------------------------------------
    def begin(self, *, tenant_id: str, project_id: str) -> dict[str, str]:
        now = self.clock()
        state, verifier = self._rand(24), self._rand(48)
        self.store.c.execute("INSERT INTO pending_auth(state, code_verifier, tenant_id, project_id, scopes, created_at, expires_at)"
                             " VALUES (?,?,?,?,?,?,?)", (state, verifier, tenant_id, project_id, " ".join(self.cfg.scopes),
                                                          iso(now), iso(now + STATE_TTL)))
        q = {"client_id": self.cfg.client_id, "redirect_uri": self.cfg.redirect_uri, "response_type": "code",
             "scope": " ".join(self.cfg.scopes), "access_type": "offline", "prompt": "consent", "state": state,
             "code_challenge": _pkce_challenge(verifier), "code_challenge_method": "S256"}
        return {"url": f"{self.cfg.auth_url}?{urlencode(q)}", "state": state}

    # ---- 2. callback: validate state, exchange code, learn the mailbox address -----------------------------------
    def complete(self, *, state: str, code: str) -> str:
        now = self.clock()
        with self.store.tx() as c:  # state is single use even if the exchange below fails
            row = c.execute("SELECT * FROM pending_auth WHERE state=?", (state,)).fetchone()
            if row is not None:
                c.execute("DELETE FROM pending_auth WHERE state=?", (state,))
        if row is None:
            raise OAuthError("INVALID_STATE", "unknown or already used OAuth state")
        if row["expires_at"] < iso(now):
            raise OAuthError("STATE_EXPIRED", "OAuth state expired")
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.cfg.redirect_uri,
                "client_id": self.cfg.client_id, "code_verifier": row["code_verifier"]}
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret
        r = self.http.request("POST", self.cfg.token_url, form=form)
        if r.status != 200 or "access_token" not in r.body:
            raise OAuthError("TOKEN_EXCHANGE_FAILED", f"token endpoint answered {r.status}: {r.body.get('error', 'unknown')}")
        granted = set(str(r.body.get("scope", "")).split())
        if SCOPE_READONLY not in granted:
            raise OAuthError("SCOPE_NOT_GRANTED", "gmail.readonly was not granted")
        if SCOPE_SEND in granted and not self.cfg.send_enabled:
            raise OAuthError("SCOPE_TOO_BROAD", "gmail.send was granted but sending is not enabled for this deployment")
        if not r.body.get("refresh_token"):
            raise OAuthError("NO_REFRESH_TOKEN", "no refresh_token (offline access) was returned")
        access = str(r.body["access_token"])
        prof = self.http.request("GET", f"{GMAIL_API}/users/me/profile", headers={"Authorization": f"Bearer {access}"})
        if prof.status != 200 or "emailAddress" not in prof.body:
            raise OAuthError("PROFILE_FAILED", f"profile lookup answered {prof.status}")
        tokens = {"access_token": access, "refresh_token": r.body["refresh_token"],
                  "expires_at": iso(now + timedelta(seconds=int(r.body.get("expires_in", 3600))))}
        return self.store.upsert_connection(tenant_id=row["tenant_id"], project_id=row["project_id"],
                                            mailbox_address=str(prof.body["emailAddress"]), scopes=" ".join(sorted(granted)),
                                            token_blob=self.cipher.seal(tokens), now=iso(now))

    # ---- 3. access token for API calls (refresh when needed) ------------------------------------------------------
    def access_token(self, mailbox_id: str, *, force_refresh: bool = False) -> str:
        conn = self.store.connection(mailbox_id)
        if conn is None:
            raise OAuthError("UNKNOWN_MAILBOX", mailbox_id)
        if conn["status"] in ("AUTH_EXPIRED", "PAUSED") or conn["token_blob"] is None:
            raise OAuthError(conn["status"], f"mailbox {mailbox_id} is {conn['status']}")
        now = self.clock()
        tokens = self.cipher.open(conn["token_blob"])
        if not force_refresh and str(tokens["expires_at"]) > iso(now + REFRESH_SKEW):
            return str(tokens["access_token"])
        form = {"grant_type": "refresh_token", "refresh_token": str(tokens["refresh_token"]), "client_id": self.cfg.client_id}
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret
        r = self.http.request("POST", self.cfg.token_url, form=form)
        if r.status == 400 and r.body.get("error") == "invalid_grant":
            self.store.save_tokens(mailbox_id, None, iso(now))
            self.store.set_status(mailbox_id, "AUTH_EXPIRED", now=iso(now), error="invalid_grant",
                                  alert=("AUTH_EXPIRED", "refresh failed with invalid_grant; reconnect the mailbox"))
            raise AuthExpired(mailbox_id)
        if r.status != 200 or "access_token" not in r.body:
            raise OAuthError("REFRESH_FAILED", f"token endpoint answered {r.status}")
        tokens["access_token"] = r.body["access_token"]
        tokens["expires_at"] = iso(now + timedelta(seconds=int(r.body.get("expires_in", 3600))))
        if r.body.get("refresh_token"):
            tokens["refresh_token"] = r.body["refresh_token"]
        self.store.save_tokens(mailbox_id, self.cipher.seal(tokens), iso(now))
        return str(tokens["access_token"])

    # ---- 4. disconnect -------------------------------------------------------------------------------------------
    def revoke(self, mailbox_id: str) -> None:
        conn = self.store.connection(mailbox_id)
        if conn is None:
            raise OAuthError("UNKNOWN_MAILBOX", mailbox_id)
        now = iso(self.clock())
        if conn["token_blob"] is not None:
            tokens = self.cipher.open(conn["token_blob"])
            self.http.request("POST", self.cfg.revoke_url, form={"token": str(tokens["refresh_token"])})  # best effort
        self.store.save_tokens(mailbox_id, None, now)
        self.store.set_status(mailbox_id, "AUTH_EXPIRED", now=now, error="revoked by operator",
                              alert=("AUTH_EXPIRED", "connection revoked by an operator"))

    def pause(self, mailbox_id: str) -> None:
        self.store.set_status(mailbox_id, "PAUSED", now=iso(self.clock()), error="paused by operator")

    def resume(self, mailbox_id: str) -> None:
        conn = self.store.connection(mailbox_id)
        if conn is None or conn["token_blob"] is None:
            raise OAuthError("AUTH_EXPIRED", "reconnect the mailbox first")
        self.store.set_status(mailbox_id, "CONNECTED", now=iso(self.clock()))
