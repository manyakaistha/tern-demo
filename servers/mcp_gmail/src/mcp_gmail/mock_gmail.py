"""Deterministic in-process mock of Google OAuth + the Gmail REST subset the adapter uses. TEST SUPPORT ONLY.

It implements ``HttpTransport`` so the real ``OAuthFlow`` / ``GmailClient`` code runs unmodified against it:
PKCE (S256) is verified for real, access tokens are opaque and can be invalidated, ``history.list`` pages and answers
404 below its floor, ``messages.list`` supports ``q=after:<epoch>`` and ``pageToken``. It never opens a socket.
``SimulatedCrash`` derives from ``BaseException`` so it models a process kill (no ``except Exception`` can swallow it).
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp_gmail.transport import HttpResponse

BASE_MS = 1_790_000_000_000  # fixed epoch (ms) for deterministic internalDate


class SimulatedCrash(BaseException):
    """The worker process died mid-sync."""


def make_email(*, frm: str, to: list[str], subject: str, body: str | None = None, html: str | None = None, message_id: str,
               in_reply_to: str | None = None, references: list[str] | None = None, auth_domain: str | None = "auto",
               attachments: list[tuple[str, str, bytes]] | None = None, extra: dict[str, str] | None = None) -> bytes:
    """Deterministic RFC822 bytes. ``auth_domain='auto'`` stamps a passing Gmail ``Authentication-Results`` for the From
    domain; ``None`` omits it (an unauthenticated message); any other value authenticates THAT domain (a spoof)."""
    m = EmailMessage(policy=SMTP)
    if auth_domain is not None:
        d = frm.rsplit("@", 1)[1] if auth_domain == "auto" else auth_domain
        m["Authentication-Results"] = f"mx.google.com; dkim=pass header.i=@{d} header.s=s1; spf=pass smtp.mailfrom={d}; dmarc=pass header.from={d}"
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, ", ".join(to), subject, message_id
    m["Date"] = "Tue, 01 Dec 2026 09:00:00 +0000"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    if references:
        m["References"] = " ".join(references)
    for k, v in (extra or {}).items():
        m[k] = v
    if html is not None and body is not None:
        m.set_content(body)
        m.add_alternative(html, subtype="html")
    elif html is not None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(body or "")
    for fname, mime, data in attachments or []:
        mt, _, st = mime.partition("/")
        m.add_attachment(data, maintype=mt, subtype=st, filename=fname)
    if attachments or (html is not None and body is not None):
        m.set_boundary("amber-" + hashlib.sha256(message_id.encode()).hexdigest()[:24])
    return m.as_bytes()


@dataclass
class _Box:
    email: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    hid: int = 1000
    floor: int = 0


class MockGmail:
    def __init__(self, *, client_id: str = "test-client", token_ttl: int = 3600) -> None:
        self.client_id, self.token_ttl = client_id, token_ttl
        self.boxes: dict[str, _Box] = {}
        self.calls: list[tuple[str, str]] = []
        self._codes: dict[str, dict[str, Any]] = {}
        self._access: dict[str, str] = {}      # access token -> email
        self._refresh: dict[str, str] = {}     # refresh token -> email
        self._n = 0
        self._crash_after_gets: int | None = None
        self._gets_done = 0
        self._inject: list[dict[str, Any]] = []

    # ---- fixture controls -------------------------------------------------------------------------------------
    def box(self, email: str) -> _Box:
        return self.boxes.setdefault(email, _Box(email))

    def deliver(self, email: str, raw: bytes, *, thread_id: str | None = None, labels: tuple[str, ...] = ("INBOX",)) -> str:
        b = self.box(email)
        self._n += 1
        mid = f"m{self._n:05d}"
        b.hid += 1
        msg = {"id": mid, "threadId": thread_id or f"t{self._n:05d}", "labelIds": list(labels), "historyId": str(b.hid),
               "internalDate": str(BASE_MS + self._n * 60_000), "raw": base64.urlsafe_b64encode(raw).decode().rstrip("=")}
        b.messages.append(msg)
        b.history.append({"id": str(b.hid), "messagesAdded": [{"message": {"id": mid, "threadId": msg["threadId"]}}]})
        return mid

    def replay_history_record(self, email: str, provider_id: str) -> None:
        """Duplicate delivery: Gmail/pubsub shows the same messageAdded again under a new history id."""
        b = self.box(email)
        b.hid += 1
        m = next(x for x in b.messages if x["id"] == provider_id)
        b.history.append({"id": str(b.hid), "messagesAdded": [{"message": {"id": provider_id, "threadId": m["threadId"]}}]})

    def expire_history(self, email: str) -> None:
        b = self.box(email)
        b.floor = b.hid + 1  # any startHistoryId below this now 404s

    def delete_message(self, email: str, provider_id: str) -> None:
        b = self.box(email)
        b.messages = [m for m in b.messages if m["id"] != provider_id]

    def revoke_user(self, email: str) -> None:
        for t in [t for t, e in self._refresh.items() if e == email]:
            del self._refresh[t]
        for t in [t for t, e in self._access.items() if e == email]:
            del self._access[t]

    def expire_access_tokens(self, email: str) -> None:
        for t in [t for t, e in self._access.items() if e == email]:
            del self._access[t]

    def crash_after_message_gets(self, n: int) -> None:
        self._crash_after_gets, self._gets_done = n, 0

    def inject_failure(self, path_contains: str, status: int, times: int = 1) -> None:
        self._inject.append({"p": path_contains, "s": status, "n": times})

    def count(self, needle: str) -> int:
        return sum(1 for _, u in self.calls if needle in u)

    def issue_access_token(self, email: str) -> str:
        """A live bearer token for ``email`` (what the host's MCP credential flow would hand the adapter)."""
        self.box(email)
        return self._tokens(email, ["https://www.googleapis.com/auth/gmail.readonly"], None)["access_token"]

    def authorize(self, auth_url: str, email: str, *, scopes: list[str] | None = None, refresh: bool = True) -> tuple[str, str]:
        """The user consents in a browser: returns ``(code, state)`` as the redirect would carry them."""
        q = {k: v[0] for k, v in parse_qs(urlparse(auth_url).query).items()}
        assert q["client_id"] == self.client_id and q["code_challenge_method"] == "S256" and q["access_type"] == "offline"
        code = f"code-{len(self._codes) + 1}"
        self._codes[code] = {"email": email, "challenge": q["code_challenge"], "redirect": q["redirect_uri"],
                             "scopes": scopes if scopes is not None else q["scope"].split(), "refresh": refresh}
        return code, q["state"]

    # ---- transport ----------------------------------------------------------------------------------------------
    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None, params: dict[str, Any] | None = None,
                form: dict[str, str] | None = None) -> HttpResponse:
        u = urlparse(url)
        path = u.path
        self.calls.append((method, f"{u.netloc}{path}"))
        for inj in self._inject:
            if inj["n"] > 0 and inj["p"] in path:
                inj["n"] -= 1
                return HttpResponse(inj["s"], {"error": {"code": inj["s"], "message": "injected"}})
        if u.netloc == "oauth2.googleapis.com":
            return self._oauth(path, form or {})
        if u.netloc == "gmail.googleapis.com":
            return self._gmail(path, headers or {}, params or {})
        return HttpResponse(404, {"error": "unknown host (mock refuses to go anywhere else)"})

    def _tokens(self, email: str, scopes: list[str], refresh: str | None) -> dict[str, Any]:
        self._n += 1
        at = f"at-{self._n}"
        self._access[at] = email
        body: dict[str, Any] = {"access_token": at, "expires_in": self.token_ttl, "scope": " ".join(scopes), "token_type": "Bearer"}
        if refresh:
            body["refresh_token"] = refresh
        return body

    def _oauth(self, path: str, f: dict[str, str]) -> HttpResponse:
        if path == "/token" and f.get("grant_type") == "authorization_code":
            c = self._codes.pop(f.get("code", ""), None)
            if c is None or f.get("client_id") != self.client_id or f.get("redirect_uri") != c["redirect"]:
                return HttpResponse(400, {"error": "invalid_grant"})
            ver = f.get("code_verifier", "")
            if base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode() != c["challenge"]:
                return HttpResponse(400, {"error": "invalid_grant", "error_description": "PKCE verifier mismatch"})
            rt = None
            if c["refresh"]:
                rt = f"rt-{c['email']}-{len(self._refresh) + 1}"
                self._refresh[rt] = c["email"]
            return HttpResponse(200, self._tokens(c["email"], c["scopes"], rt))
        if path == "/token" and f.get("grant_type") == "refresh_token":
            email = self._refresh.get(f.get("refresh_token", ""))
            if email is None:
                return HttpResponse(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return HttpResponse(200, self._tokens(email, ["https://www.googleapis.com/auth/gmail.readonly"], None))
        if path == "/revoke":
            self._refresh.pop(f.get("token", ""), None)
            return HttpResponse(200, {})
        return HttpResponse(404, {"error": "not found"})

    def _gmail(self, path: str, headers: dict[str, str], p: dict[str, Any]) -> HttpResponse:
        email = self._access.get(headers.get("Authorization", "").removeprefix("Bearer "))
        if email is None:
            return HttpResponse(401, {"error": {"code": 401, "message": "Invalid Credentials"}})
        b = self.box(email)
        rest = path.removeprefix("/gmail/v1/users/me")
        if rest == "/profile":
            return HttpResponse(200, {"emailAddress": email, "messagesTotal": len(b.messages), "historyId": str(b.hid)})
        if rest == "/messages":
            msgs = sorted(b.messages, key=lambda m: -int(m["internalDate"]))
            q = str(p.get("q") or "")
            if q.startswith("after:"):
                cutoff = int(q[6:]) * 1000
                msgs = [m for m in msgs if int(m["internalDate"]) > cutoff]
            return self._page([{"id": m["id"], "threadId": m["threadId"]} for m in msgs], "messages", p)
        if rest.startswith("/messages/"):
            if self._crash_after_gets is not None and self._gets_done >= self._crash_after_gets:
                self._crash_after_gets = None
                self._gets_done = 0
                raise SimulatedCrash("process killed mid-sync")
            self._gets_done += 1
            m = next((x for x in b.messages if x["id"] == rest.rsplit("/", 1)[1]), None)
            return HttpResponse(404, {"error": {"code": 404}}) if m is None else HttpResponse(200, dict(m))
        if rest == "/history":
            start = int(p["startHistoryId"])
            if start < b.floor:
                return HttpResponse(404, {"error": {"code": 404, "message": "Requested entity was not found."}})
            recs = [r for r in b.history if int(r["id"]) > start]
            out = self._page(recs, "history", p)
            out.body["historyId"] = str(b.hid)
            return out
        return HttpResponse(404, {"error": "not found"})

    @staticmethod
    def _page(items: list[dict[str, Any]], key: str, p: dict[str, Any]) -> HttpResponse:
        size = int(p.get("maxResults", 100))
        off = int(p["pageToken"]) if p.get("pageToken") else 0
        body: dict[str, Any] = {key: items[off:off + size]}
        if off + size < len(items):
            body["nextPageToken"] = str(off + size)
        return HttpResponse(200, body)
