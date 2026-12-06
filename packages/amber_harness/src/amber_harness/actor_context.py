"""Who is making the current inbound request (tenant / project / verified actor), for admission-time authority and budgets.

The identity layer (``amberd.auth.IdentityAuth``) records the scope it resolved for each request in the ASGI scope state
(``STATE_KEY`` for REST, ``STATE_KEY_MCP[<jsonrpc id>]`` per MCP message). ``register_tool`` binds ``CURRENT_ACTOR`` from that
state for the duration of one tool call (``bind_from_request``). It is never set in middleware: MCP tool calls run in tasks
spawned from the session manager's task group, which would inherit the FIRST request's context. Unset means "no identity layer in front of this call": with identity
configured that is treated as no authority (fail closed), with identity absent it changes nothing.
"""
from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ActorScope:
    actor: str          # "user:<id>" or "legacy_static"
    tenant_id: str
    project_id: str | None


CURRENT_ACTOR: contextvars.ContextVar[ActorScope | None] = contextvars.ContextVar("amber_current_actor", default=None)


@contextlib.contextmanager
def acting_as(scope: ActorScope | None) -> Iterator[None]:
    tok = CURRENT_ACTOR.set(scope)
    try:
        yield
    finally:
        CURRENT_ACTOR.reset(tok)


STATE_KEY = "amber_actor"            # ASGI scope["state"]: the scope resolved for a REST request
STATE_KEY_MCP = "amber_actors"       # ASGI scope["state"]: {str(jsonrpc id): ActorScope} for the messages of one MCP POST


def bind_from_request(request: Any, request_id: Any):
    """Context manager for one tool call that arrived over HTTP (``request`` is its Starlette request, else ``None``).

    Over HTTP the actor is exactly what ``IdentityAuth`` resolved for THIS message, or ``None`` (fail closed) -- never a
    value inherited from whatever context the session task was spawned in. With no HTTP request (in-process call, REST
    forwarding) the surrounding ``CURRENT_ACTOR`` is left alone.
    """
    if request is None:
        return contextlib.nullcontext()
    state = (getattr(request, "scope", None) or {}).get("state") or {}
    found = (state.get(STATE_KEY_MCP) or {}).get(str(request_id))
    return acting_as(found if isinstance(found, ActorScope) else None)
