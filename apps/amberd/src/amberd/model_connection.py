"""Settings -> Model connections: which model answers Ask Tern, chosen in the UI with no restart.

The choice (provider + model) is one row per tenant (``""`` in local mode) in the assistant store's
``assistant_settings`` under ``model_connection``; every change is logged in ``assistant_settings_log`` and, with an
identity store, audited. A saved choice wins over ``AMBER_ASSISTANT_PROVIDER`` / ``AMBER_LLM_PROVIDERS``; with nothing
saved the environment still decides.

The Anthropic API key is never stored in the database, never logged and never returned: it lives in a mode-0600 file
next to the harness database, is read on each call and handed to the Anthropic client explicitly (never ``os.environ``,
which other code reads and the CLI providers strip). ``GET`` reports only ``{"configured", "last4"}``.

Routes (admin-only writes are enforced by ``amberd.auth``: ``ADMIN_CONNECTIONS`` under identity, the static token is
the administrator, local open mode is a single local operator):
``GET``/``PUT /api/settings/model-connection``, ``POST /api/settings/model-connection/test``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from amber_harness.actor_context import ActorScope, STATE_KEY
from amber_harness.core import EngineError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from amberd import assistant_store as db
from amberd.assistant_providers import CONNECTION_PROVIDERS, MODEL, _codex_attempt, _structured, chat_models, connection_llm

log = logging.getLogger(__name__)

KEY = "model_connection"
CLAUDE_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")
NEVER_OFFERED = frozenset({"gpt-6.2-sol"})
TEST_SYSTEM = 'Connection check. Reply with exactly {"ok": "yes"}.'
TEST_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {"ok": {"type": "string", "maxLength": 20}},
               "required": ["ok"]}
_LOGIN = {"claude_cli": ("claude", ["auth", "status"]), "codex": ("codex", ["login", "status"])}
_STRIPPED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "GROQ_API_KEY", "XAI_API_KEY")


def codex_models() -> list[str]:
    models = chat_models("codex")
    names = [models["standard"] or MODEL, models["unrestricted"] or MODEL, MODEL, "gpt-6.1-sol"]
    return [m for m in dict.fromkeys(names) if m and m not in NEVER_OFFERED]


def models_for(provider: str) -> list[str]:
    return codex_models() if provider == "codex" else list(CLAUDE_MODELS)


# ------------------------------------------------------------------------------------------------ API key file
def key_path(store: Any, tenant: str) -> Path:
    base = Path(store.path).parent if str(store.path) != ":memory:" else Path(tempfile.gettempdir())
    suffix = "" if not tenant else "-" + hashlib.sha256(tenant.encode()).hexdigest()[:16]
    return base / f"amber-anthropic-key{suffix}.secret"


def read_key(store: Any, tenant: str) -> str | None:
    try:
        value = key_path(store, tenant).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def write_key(store: Any, tenant: str, value: str) -> None:
    path = key_path(store, tenant)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)  # also when the file already existed with wider bits
        os.write(fd, value.encode("utf-8"))
    finally:
        os.close(fd)


def remove_key(store: Any, tenant: str) -> None:
    path = key_path(store, tenant)
    if path.is_file():
        path.unlink()


def key_view(key: str | None) -> dict[str, Any]:
    return {"configured": bool(key), "last4": key[-4:] if key and len(key) >= 8 else None}


# ------------------------------------------------------------------------------------------------ the saved choice
def parse(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    try:
        value = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("provider") not in CONNECTION_PROVIDERS:
        return None
    return {"provider": value["provider"], "model": value.get("model"),
            "updated_by": row["updated_by"], "updated_at": row["updated_at"]}


def _login_status(provider: str) -> dict[str, Any]:
    """Outcome of ``claude auth status`` / ``codex login status``: logged in or not. The output is never returned."""
    if provider not in _LOGIN:
        return {"checked": False, "logged_in": None, "detail": "Not applicable: this connection uses an API key."}
    name, args = _LOGIN[provider]
    exe = shutil.which(name)
    if not exe:
        return {"checked": True, "logged_in": False, "detail": f"The {name} CLI is not installed on this machine."}
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED}
    with tempfile.TemporaryDirectory(prefix="amber-login-") as cwd:
        try:
            done = subprocess.run([exe, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"checked": True, "logged_in": None, "detail": f"Login check failed ({type(exc).__name__})."}
    if done.returncode == 0:
        return {"checked": True, "logged_in": True, "detail": "Logged in."}
    login = "claude auth login" if name == "claude" else "codex login"
    return {"checked": True, "logged_in": False, "detail": f"Not logged in. Run `{login}` on this machine."}


def _usage_view(usage: Any) -> dict[str, int] | None:
    if usage is None:
        return None
    return {k: int(getattr(usage, k, 0) or 0)
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}


class ModelConnectionApi:
    def __init__(self, assistant: Any) -> None:
        self.assistant = assistant
        self.store = assistant.store

    # ------------------------------------------------------------------------------------------ helpers
    def tenant(self, request: Request | None) -> str:
        tenant = self.assistant.autonomy_tenant(request)
        if tenant is None:
            raise EngineError("NOT_FOUND", "Workspace not available")
        return tenant

    async def current(self, request: Request | None) -> dict[str, Any] | None:
        """The saved connection with its key loaded, read on every call (live switch); None = use the environment."""
        await self.assistant.initialize()
        tenant = self.assistant.autonomy_tenant(request)
        if tenant is None:
            return None
        saved = parse(await self.store.read(lambda c: db.setting(c, tenant, KEY)))
        if saved and saved["provider"] == "anthropic_key":
            saved["api_key"] = read_key(self.store, tenant)
        return saved

    def actor(self, request: Request, body: dict) -> str:
        actor = (request.scope.get("state") or {}).get(STATE_KEY)
        if isinstance(actor, ActorScope):
            return actor.actor
        return str(body.get("updated_by") or "local user").strip()[:200] or "local user"

    async def view(self, request: Request) -> dict[str, Any]:
        from amberd.assistant_providers import assistant_status

        tenant = self.tenant(request)
        saved = parse(await self.store.read(lambda c: db.setting(c, tenant, KEY)))
        key = read_key(self.store, tenant)
        connection = None if saved is None else saved | ({"api_key": key} if saved["provider"] == "anthropic_key" else {})
        chat = assistant_status(False, connection)["chat"]
        active = {"provider": chat["provider"], "model": chat.get("model") or (chat.get("models") or {}).get("standard"),
                  "source": chat.get("source"), "updated_by": saved and saved["updated_by"],
                  "updated_at": saved and saved["updated_at"]}
        return {
            "active": active,
            "available": bool(chat["available"]),
            "connections": [
                {"id": "claude_cli", "label": "Claude CLI (subscription)",
                 "needs": "The claude CLI installed and logged in on the machine running Tern (claude auth login).",
                 "models": list(CLAUDE_MODELS), "default_model": CLAUDE_MODELS[0], "installed": bool(shutil.which("claude"))},
                {"id": "anthropic_key", "label": "Claude API key",
                 "needs": "An Anthropic API key. Stored in a private file next to the database; usage is billed to that key.",
                 "models": list(CLAUDE_MODELS), "default_model": CLAUDE_MODELS[0], "key": key_view(key)},
                {"id": "codex", "label": "Codex CLI (subscription)",
                 "needs": "The codex CLI installed and logged in on the machine running Tern (codex login).",
                 "models": codex_models(), "default_model": codex_models()[0], "installed": bool(shutil.which("codex"))},
            ],
        }

    # ------------------------------------------------------------------------------------------ routes
    async def settings(self, request: Request) -> Response:
        await self.assistant.initialize()
        if request.method in ("GET", "HEAD"):
            return JSONResponse(await self.view(request))
        tenant = self.tenant(request)
        body = await self.assistant.read_body(request, 4000)
        changes: dict[str, Any] = {}
        if "api_key" in body:
            value = body["api_key"]
            if not isinstance(value, str) or not value.strip() or len(value) > 500 or any(ch.isspace() for ch in value.strip()):
                raise EngineError("INVALID_INPUT", "api_key must be a single non-empty token")
            write_key(self.store, tenant, value.strip())
            changes["key"] = "replaced"
        elif body.get("remove_key") is True:
            remove_key(self.store, tenant)
            changes["key"] = "removed"
        if "provider" in body:
            provider, model = body["provider"], body.get("model")
            if provider is not None:
                if provider not in CONNECTION_PROVIDERS:
                    raise EngineError("INVALID_INPUT", f"provider must be one of {', '.join(CONNECTION_PROVIDERS)} or null")
                model = model or models_for(provider)[0]
                if model not in models_for(provider):
                    raise EngineError("INVALID_INPUT", f"model must be one of {', '.join(models_for(provider))}")
            changes.update(provider=provider, model=model if provider else None)
        if not changes:
            raise EngineError("INVALID_INPUT", "nothing to change: send provider/model, api_key or remove_key")
        by, now = self.actor(request, body), time.time()

        def write(c):
            before = parse(db.setting(c, tenant, KEY))
            if "provider" in changes:
                if changes["provider"] is None:
                    c.execute("DELETE FROM assistant_settings WHERE tenant=? AND key=?", (tenant, KEY))
                else:
                    db.put_setting(c, tenant, KEY, json.dumps({"provider": changes["provider"], "model": changes["model"]}),
                                   by, now)
            # The log never carries the key, only that it was replaced or removed.
            c.execute("INSERT INTO assistant_settings_log VALUES (?, ?, ?, ?, ?, ?)",
                      (tenant, KEY, json.dumps({k: v for k, v in changes.items()}), by, now,
                       json.dumps({"previous": before and {k: before[k] for k in ("provider", "model")}})))

        await self.store.tx(write)
        log.warning("Model connection changed by %s: %s", by, json.dumps(changes))
        identity = self.assistant.api.identity_store
        if identity is not None:
            identity.audit(by, "assistant.model_connection", changes.get("provider") or "unchanged", tenant_id=tenant,
                           detail=changes)
        return JSONResponse(await self.view(request))

    async def test(self, request: Request) -> Response:
        await self.assistant.initialize()
        tenant = self.tenant(request)
        body = await self.assistant.read_body(request, 2000)
        provider = body.get("provider")
        if provider not in CONNECTION_PROVIDERS:
            raise EngineError("INVALID_INPUT", f"provider must be one of {', '.join(CONNECTION_PROVIDERS)}")
        model = body.get("model") or models_for(provider)[0]
        if model not in models_for(provider):
            raise EngineError("INVALID_INPUT", f"model must be one of {', '.join(models_for(provider))}")
        login = await asyncio.to_thread(_login_status, provider)
        if provider == "anthropic_key":
            key = read_key(self.store, tenant)
            login = {"checked": True, "logged_in": bool(key),
                     "detail": f"Key ending {key_view(key)['last4']} saved." if key else "No API key saved."}
        started, usage, error = time.monotonic(), None, None
        try:
            if provider == "codex":
                meta: dict = {}
                data = await asyncio.wait_for(_codex_attempt(json.dumps({"message": "ping"}), model, 45, TEST_SYSTEM,
                                                             schema_obj=TEST_SCHEMA, meta=meta), 50)
                usage = meta.get("usage")
            else:
                if provider == "anthropic_key" and not key:
                    raise RuntimeError("No API key saved. Paste a key and save it first.")
                connection = {"provider": provider, "api_key": key if provider == "anthropic_key" else None}
                data, usage = await _structured(connection_llm(connection, model), TEST_SYSTEM,
                                                json.dumps({"message": "ping"}), TEST_SCHEMA, 60)
            if not isinstance(data, dict) or not isinstance(data.get("ok"), str):
                raise RuntimeError("The model answered without the expected JSON.")
        except Exception as exc:
            error = _error_text(exc)
            usage = usage or getattr(exc, "usage", None)
        latency = int((time.monotonic() - started) * 1000)
        if usage is not None:
            await self.assistant.record_usage(f"assistant.connection_test.{provider}", usage, latency)
        return JSONResponse({"ok": error is None, "provider": provider, "model": model, "latency_ms": latency,
                             "error": error, "usage": _usage_view(usage), "login": login})


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "The model did not answer in time."
    text = str(exc).strip() or type(exc).__name__
    # Defence in depth: never echo anything that looks like a key back to the page.
    words = [("[redacted]" if len(w) > 24 and w.replace("-", "").replace("_", "").isalnum() and any(c.isdigit() for c in w)
              else w) for w in text.split()]
    return " ".join(words)[:300]
