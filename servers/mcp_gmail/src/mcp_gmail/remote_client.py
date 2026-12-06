"""PRIMARY mailbox source: Google's official managed remote Gmail MCP server over Streamable HTTP.

Docs (read for this module; nothing here has ever called Google): the endpoints, auth model and tool list are in
https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server ; tool schemas in
https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/{search_threads,get_thread,get_message}.

* Endpoints: ``https://gmailmcp.googleapis.com/mcp/v1`` (primary, full tools, form elicitation) and ``/mcp/v1self``
  (fallback for hosts without elicitation). ``RemoteGmailClient`` tries them in the configured order and records the one
  that answered plus the discovered tool names (``connections.endpoint`` / ``toolsets_json``).
* Credentials are INJECTED (``CredentialSource.bearer``): user-delegated OAuth tokens obtained by the host's own MCP
  credential flow. This module runs no consent server. ``SealedCredentials`` keeps them Fernet-encrypted in the
  connection record and calls an injected ``refresher`` when they near expiry. HTTP 401 / auth tool errors become
  ``AuthExpired`` (mailbox -> AUTH_EXPIRED; other mailboxes unaffected).
* READ-ONLY use: only ``search_threads``, ``get_message`` (and ``get_thread`` as a fallback to list message ids) are called.
  ``send_message``/``reply``/``forward``/``create_draft`` and the label and trash tools are never invoked by this package.

ASSUMPTIONS the public docs do NOT establish (documented honestly, verify at the owner gate):
1. No tool exposes history ids / change feeds, so ``supports_history = False``: the cursor is the newest ingested
   ``internalDate`` and each pass lists ``query="after:<epoch>"`` (minus a safety slack) newest-first. Deduplication by
   ``(mailbox_id, provider_message_id)`` makes the overlap harmless. Messages whose ``internalDate`` is older than the
   watermark minus the slack (e.g. imported mail) are not seen until a full re-listing (reset the cursor).
2. ``get_message(messageFormat="RAW")`` populates ``raw`` with the base64url RFC 822 bytes (Gmail API convention; the doc
   only says ``raw`` is "Populated for RAW only"). Standard base64 is tolerated too. Attachments are taken from the raw
   MIME (the server has no attachment tool in the list).
3. ``search_threads`` with ``view="THREAD_VIEW_IDS_ONLY"`` returns ``threads[].messages[].id``; if a thread comes back
   without messages, ``get_thread(messageFormat="MINIMAL")`` is used to enumerate them.
4. Tool results are read from ``structuredContent`` when present, else the first text content parsed as JSON.
5. Pub/Sub push does not exist for this path; polling (or a wake-up from elsewhere) triggers ``sync_mailbox``.
"""
from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from concurrent.futures import Future
from datetime import datetime, timedelta
from typing import Any, Protocol

from amber_connectors_sdk.remote_mcp import AuthExpired as RemoteAuthExpired
from amber_connectors_sdk.remote_mcp import RemoteMCPClient, RemoteMCPError
from mcp_gmail.oauth import SCOPE_READONLY, AuthExpired, Clock, OAuthError, TokenCipher, iso, utcnow
from mcp_gmail.store import GmailStore
from mcp_gmail.sync import GmailHttpError

ENDPOINT_PRIMARY = "https://gmailmcp.googleapis.com/mcp/v1"
ENDPOINT_FALLBACK = "https://gmailmcp.googleapis.com/mcp/v1self"
DEFAULT_ENDPOINTS = (ENDPOINT_PRIMARY, ENDPOINT_FALLBACK)
REQUIRED_TOOLS = frozenset({"search_threads", "get_message"})
PAGE_MAX = 50  # search_threads: "maximum 50"
REFRESH_SKEW = timedelta(seconds=60)
_AUTH_MARKERS = ("UNAUTHENTICATED", "401", "invalid_grant", "invalid credentials", "token expired", "AUTH_EXPIRED")
_NOT_FOUND_MARKERS = ("NOT_FOUND", "404", "not found", "requested entity was not found")


class CredentialSource(Protocol):
    def bearer(self, mailbox_id: str) -> str:
        """A currently valid bearer token, or raise ``AuthExpired``."""


class SealedCredentials:
    """Encrypted tokens in the connection record; ``refresher(mailbox_id, tokens) -> tokens | None`` is host-injected."""

    def __init__(self, store: GmailStore, cipher: TokenCipher, *, refresher: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None,
                 clock: Clock = utcnow) -> None:
        self.store, self.cipher, self.refresher, self.clock = store, cipher, refresher, clock

    def register(self, *, tenant_id: str, project_id: str, mailbox_address: str, access_token: str, expires_at: datetime | None = None,
                 refresh_token: str | None = None, endpoints: tuple[str, ...] = DEFAULT_ENDPOINTS, scopes: tuple[str, ...] = (SCOPE_READONLY,)) -> str:
        now = self.clock()
        tokens: dict[str, Any] = {"access_token": access_token, "expires_at": iso(expires_at) if expires_at else None}
        if refresh_token:
            tokens["refresh_token"] = refresh_token
        mid = self.store.upsert_connection(tenant_id=tenant_id, project_id=project_id, mailbox_address=mailbox_address,
                                           scopes=" ".join(scopes), token_blob=self.cipher.seal(tokens), now=iso(now))
        self.store.set_source(mid, source="MCP", endpoint=endpoints[0])
        return mid

    def bearer(self, mailbox_id: str) -> str:
        conn = self.store.connection(mailbox_id)
        if conn is None or conn["token_blob"] is None:
            raise AuthExpired(mailbox_id, "no stored credentials")
        tokens = self.cipher.open(conn["token_blob"])
        exp = tokens.get("expires_at")
        if exp is None or str(exp) > iso(self.clock() + REFRESH_SKEW):
            return str(tokens["access_token"])
        fresh = None
        if self.refresher is not None:
            try:
                fresh = self.refresher(mailbox_id, tokens)
            except OAuthError:
                fresh = None
        if not fresh:
            self.store.save_tokens(mailbox_id, None, iso(self.clock()))
            raise AuthExpired(mailbox_id, "credentials expired and could not be refreshed")
        self.store.save_tokens(mailbox_id, self.cipher.seal({**tokens, **fresh}), iso(self.clock()))
        return str(fresh["access_token"])


# ---------------------------------------------------------------------------------------------------------------------
# MCP session seam. EVERYTHING that depends on the MCP transport, HTTP status codes and auth detection lives in this block;
# it is backed by the shared ``amber_connectors_sdk.remote_mcp.RemoteMCPClient`` (E3) through ``remote_mcp_session``, and a
# different ``SessionOpener`` can still be injected; ``RemoteGmailClient`` below only speaks ``McpSession``.
# ---------------------------------------------------------------------------------------------------------------------
class McpAuthError(Exception):
    """The endpoint rejected the credentials (HTTP 401/403, or an auth error from a tool)."""


class McpTransportError(Exception):
    """Anything else that stops a call (connection refused, protocol error, timeout)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class McpSession(Protocol):
    tools: list[str]

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """``(result json, tool error text)``; raises McpAuthError / McpTransportError."""


SessionOpener = Callable[[str, str], AbstractAsyncContextManager[McpSession]]  # (endpoint, bearer) -> session


def _result_json(res: Any) -> dict[str, Any]:
    if getattr(res, "structured_content", None):
        return dict(res.structured_content)
    for c in getattr(res, "content", []) or []:
        text = getattr(c, "text", None)
        if text:
            try:
                v = json.loads(text)
            except ValueError:
                continue
            return v if isinstance(v, dict) else {"_value": v}
    return {}


def _result_text(res: Any) -> str:
    return " ".join(getattr(c, "text", "") or "" for c in getattr(res, "content", []) or [])[:300]


class _RemoteSession:
    """``McpSession`` over the shared ``amber_connectors_sdk.remote_mcp.RemoteMCPClient`` (one short-lived MCP session per call)."""

    def __init__(self, client: RemoteMCPClient, tools: list[str]) -> None:
        self.client, self.tools = client, tools

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        try:
            res = await self.client.call_tool(tool, args)
        except RemoteAuthExpired as e:
            raise McpAuthError(f"{tool}: {e.message}") from e
        except RemoteMCPError as e:
            raise McpTransportError(f"{tool}: {e.code}: {e.message}"[:200]) from e
        if res.is_error:
            text = res.text[:300]
            if any(m.lower() in text.lower() for m in _AUTH_MARKERS):
                raise McpAuthError(f"{tool}: {text}")
            return {}, text
        if res.structured:
            return dict(res.structured), None
        try:
            v = json.loads(res.text)
        except ValueError:
            return {}, None
        return (v if isinstance(v, dict) else {"_value": v}), None


@asynccontextmanager
async def remote_mcp_session(endpoint: str, bearer: str, *, timeout: float = 60.0) -> AsyncIterator[McpSession]:
    """Default opener: the shared remote MCP client (E3) with this mailbox's injected bearer. HTTP 401 -> ``McpAuthError``
    (the client reports it as ``AuthExpired``); every other failure -> ``McpTransportError``."""
    async def creds() -> str:
        return bearer

    client = RemoteMCPClient("gmail", [endpoint], credentials=creds, timeout_s=timeout)
    try:
        tools = [t.name for t in await client.list_tools()]
    except RemoteAuthExpired as e:
        raise McpAuthError(f"{endpoint} rejected the credentials (HTTP 401)") from e
    except RemoteMCPError as e:
        raise McpTransportError(f"{endpoint}: {e.code}: {e.message}"[:200]) from e
    yield _RemoteSession(client, tools)


class RemoteGmailClient:
    """``MailSource`` over the remote Gmail MCP server. Sync facade; MCP I/O runs on a private loop thread."""

    supports_history = False

    def __init__(self, store: GmailStore, mailbox_id: str, credentials: CredentialSource, *,
                 endpoints: tuple[str, ...] = DEFAULT_ENDPOINTS, opener: SessionOpener = remote_mcp_session, timeout: float = 60.0) -> None:
        self.store, self.mailbox_id, self.creds, self.opener = store, mailbox_id, credentials, opener
        self.endpoints, self.timeout = tuple(endpoints), timeout
        self.endpoint: str | None = None
        self.tools: list[str] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session_obj: McpSession | None = None
        self._stop: asyncio.Event | None = None
        self._main: Future[None] | None = None

    # ---- lifecycle ---------------------------------------------------------------------------------------------
    def _ensure(self) -> None:
        if self._session_obj is not None:
            return
        token = self.creds.bearer(self.mailbox_id)  # may raise AuthExpired before any network use
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name=f"mcp-gmail-{self.mailbox_id}")
        self._thread.start()
        last: BaseException | None = None
        for ep in self.endpoints:
            ready: Future[McpSession] = Future()
            self._main = asyncio.run_coroutine_threadsafe(self._hold(ep, token, ready), self._loop)
            try:
                self._session_obj = ready.result(self.timeout)
            except McpAuthError as e:
                self._shutdown_loop()
                raise AuthExpired(self.mailbox_id, str(e)) from e
            except Exception as e:  # noqa: BLE001 - endpoint down / not available: try the fallback endpoint
                last = e
                continue
            self.endpoint, self.tools = ep, list(self._session_obj.tools)
            self.store.set_source(self.mailbox_id, source="MCP", endpoint=ep, toolsets=self.tools)
            missing = REQUIRED_TOOLS - set(self.tools)
            if missing:
                self.close()
                raise GmailHttpError(501, {"error": f"{ep} does not expose required tools {sorted(missing)}"})
            return
        self._shutdown_loop()
        raise GmailHttpError(503, {"error": f"no Gmail MCP endpoint reachable ({self.endpoints}): {type(last).__name__}: {str(last)[:200]}"})

    async def _hold(self, endpoint: str, token: str, ready: Future[McpSession]) -> None:
        self._stop = asyncio.Event()
        try:
            async with self.opener(endpoint, token) as session:
                ready.set_result(session)
                await self._stop.wait()
        except BaseException as e:  # noqa: BLE001 - surfaced to the caller via ``ready``
            if not ready.done():
                ready.set_exception(e)

    def _shutdown_loop(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(5)
            self._loop = self._thread = None

    def close(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
            if self._main is not None:
                try:
                    self._main.result(10)
                except Exception:  # noqa: BLE001 - closing must not mask the sync result
                    pass
        self._shutdown_loop()
        self._session_obj = None

    # ---- tool calls ----------------------------------------------------------------------------------------------
    def _call(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        self._ensure()
        assert self._loop is not None and self._session_obj is not None
        try:
            return asyncio.run_coroutine_threadsafe(self._session_obj.call(tool, args), self._loop).result(self.timeout)
        except McpAuthError as e:
            raise AuthExpired(self.mailbox_id, str(e)) from e
        except McpTransportError as e:
            raise GmailHttpError(e.status or 502, {"error": str(e)}) from e
        except TimeoutError as e:
            raise GmailHttpError(504, {"error": f"{tool} timed out"}) from e

    def baseline(self) -> str | None:
        return None  # no profile/history tool: poll-only (see module assumption 1)

    def history(self, *, start: str, page_token: str | None, max_results: int) -> dict[str, Any]:
        raise NotImplementedError("the remote Gmail MCP server exposes no history tool")

    def list_messages(self, *, page_token: str | None, q: str | None, max_results: int) -> dict[str, Any]:
        args: dict[str, Any] = {"pageSize": min(max_results, PAGE_MAX), "view": "THREAD_VIEW_IDS_ONLY"}
        if page_token:
            args["pageToken"] = page_token
        if q:
            args["query"] = q
        body, err = self._call("search_threads", args)
        if err:
            raise GmailHttpError(502, {"error": f"search_threads: {err}"})
        ids: list[dict[str, str]] = []
        for t in body.get("threads", []):
            msgs = t.get("messages")
            if not msgs and "get_thread" in self.tools:
                tb, terr = self._call("get_thread", {"threadId": t["id"], "messageFormat": "MINIMAL"})
                if terr:
                    raise GmailHttpError(502, {"error": f"get_thread: {terr}"})
                msgs = tb.get("messages", [])
            ids.extend({"id": str(m["id"])} for m in msgs or [])
        out: dict[str, Any] = {"messages": ids}
        if body.get("nextPageToken"):
            out["nextPageToken"] = body["nextPageToken"]
        return out

    def get_raw(self, provider_id: str) -> dict[str, Any] | None:
        body, err = self._call("get_message", {"messageId": provider_id, "messageFormat": "RAW"})
        if err:
            if any(m.lower() in err.lower() for m in _NOT_FOUND_MARKERS):
                return None
            raise GmailHttpError(502, {"error": f"get_message: {err}"})
        if not body.get("raw"):
            raise GmailHttpError(502, {"error": "get_message returned no raw payload"})
        return {"raw": body["raw"], "threadId": body.get("threadId"), "labelIds": body.get("labelIds") or [],
                "internalDate": body.get("internalDate", "0"), "historyId": body.get("historyId")}
