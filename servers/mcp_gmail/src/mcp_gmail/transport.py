"""Injectable HTTP transport. EVERY Google interaction (OAuth + Gmail REST) goes through ``HttpTransport``.

Automated tests inject ``mcp_gmail.mock_gmail.MockGmail``. ``UrllibTransport`` is the only code that can reach the
network; nothing in the library or the tests constructs it. The owner gate (live OAuth consent + two dummy Gmail
accounts) is the only place it runs.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class HttpResponse:
    status: int
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)


class HttpTransport(Protocol):
    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                params: dict[str, Any] | None = None, form: dict[str, str] | None = None) -> HttpResponse: ...


class UrllibTransport:
    """Real transport (stdlib only). Not used by any automated test."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout

    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                params: dict[str, Any] | None = None, form: dict[str, str] | None = None) -> HttpResponse:
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        h = dict(headers or {})
        if data is not None:
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=data, headers=h, method=method)  # noqa: S310 - https URLs from config
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310
                raw, status, hdrs = r.read(), r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            raw, status, hdrs = e.read(), e.code, dict(e.headers)
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"_raw": raw.decode("utf-8", "replace")[:500]}
        return HttpResponse(status, body if isinstance(body, dict) else {"_value": body}, hdrs)
