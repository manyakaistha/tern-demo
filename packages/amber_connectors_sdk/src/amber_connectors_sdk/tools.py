"""Shared MCP tool registration (FROZEN surface for every server in the suite; change via coordinator).

``register_tool`` is the ONLY way runtime code adds an MCP tool (lint-enforced). It guarantees:

* the handler is ``async`` (E-46: MCPServer runs sync tools in worker threads, breaking SQLite);
* ``inputSchema`` / ``outputSchema`` advertised to clients are the EXACT contract defs from
  ``tools.schema.json`` (input = ``*_in``; output = ``AmberEnvelope`` with ``result`` = ``*_out``), so
  contract pinning (E-40) can hash what a server advertises;
* every input is validated against ``*_in`` (jsonschema) before the handler runs;
* every response is an ``AmberEnvelope`` built by ``amber_schemas.envelope`` (optional ``None`` dropped,
  ``validate_boundary`` against both contract files) and returned as ``structuredContent`` + JSON text;
* failures are envelopes with ``status=ERROR`` and ``error.code`` and ``isError=true``, never free text.
"""
from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from functools import cache
from typing import Annotated, Any

from amber_schemas.envelope import build_envelope, build_error_envelope
from amber_schemas.models import envelope as E
from amber_schemas.models import tools as T
from amber_schemas.validate import (
    ContractViolation, _ref_closure, envelope_schema, tool_def_names, tools_schema, validate_tool_input,
)
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, create_model

log = logging.getLogger("amber.tools")
ERROR_CODES = frozenset(envelope_schema()["$defs"]["error"]["properties"]["code"]["enum"])


@dataclass
class ToolOutcome:
    """What a tool handler returns; ``register_tool`` wraps it into a validated envelope."""

    result: dict[str, Any] | BaseModel
    status: str = "OK"
    hitl: dict[str, Any] | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] | None = None
    confidence: dict[str, Any] | None = None
    job_id: str | None = None
    node_id: str | None = None


class ToolFailure(Exception):
    """Raise from a handler to return an ERROR envelope with this code."""

    def __init__(self, code: str, message: str, retryable: bool = False, job_id: str | None = None,
                 warnings: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable, self.job_id = code, message, retryable, job_id
        self.warnings = list(warnings) if warnings else None


ToolFn = Callable[[dict[str, Any]], Awaitable[ToolOutcome]]


def _camel(defname: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in defname.split("_"))


@cache
def contract_input_schema(server: str, tool: str) -> dict[str, Any]:
    in_def, _ = tool_def_names(server, tool)
    closure = _ref_closure(in_def)
    return {**closure[in_def], "$defs": {k: v for k, v in closure.items() if k != in_def}} if len(closure) > 1 \
        else dict(closure[in_def])


@cache
def contract_output_schema(server: str, tool: str) -> dict[str, Any]:
    """AmberEnvelope with ``result`` pinned to the tool's ``*_out`` def (both contract files merged)."""
    _, out_def = tool_def_names(server, tool)
    env = json.loads(json.dumps(envelope_schema()))
    env.pop("$id", None)
    env.pop("$schema", None)
    tool_defs = _ref_closure(out_def)
    clash = set(tool_defs) & set(env["$defs"])
    if clash:
        raise RuntimeError(f"$defs name clash between contract files: {sorted(clash)}")
    env["properties"]["result"] = {"$ref": f"#/$defs/{out_def}"}
    env["$defs"] = {**env["$defs"], **tool_defs}
    env["title"] = f"AmberEnvelope[{out_def}]"
    return env


@cache
def typed_envelope_model(server: str, tool: str) -> type[BaseModel]:
    """Generated AmberEnvelope with ``result`` typed as the generated ``*_out`` model (SDK-side check)."""
    _, out_def = tool_def_names(server, tool)
    out_model = getattr(T, _camel(out_def), None) or getattr(T, out_def, None)
    if out_model is None:
        return E.AmberEnvelope
    return create_model(f"{_camel(out_def)}Envelope", __base__=E.AmberEnvelope, result=(out_model, ...))


def _error_code(e: BaseException) -> tuple[str, str, bool]:
    code = getattr(e, "code", None)
    if isinstance(code, str) and code in ERROR_CODES:
        return code, getattr(e, "message", str(e)), bool(getattr(e, "retryable", False))
    if isinstance(e, ContractViolation):
        return "SCHEMA_VALIDATION_FAILED", str(e), False
    if isinstance(e, ValueError):
        return "INVALID_INPUT", str(e), False
    return "INTERNAL", f"{type(e).__name__}: {e}", False


def register_tool(server: MCPServer, *, server_name: str, tool: str, fn: ToolFn, description: str,
                  tool_version: str = "0.1.0", annotations: ToolAnnotations | None = None,
                  bind_request: Callable[[Any, Any], AbstractContextManager[Any]] | None = None) -> None:
    """``bind_request(http_request_or_None, jsonrpc_id)`` (optional, additive) returns a context manager entered around
    ``fn(args)`` only; the request is the per-message HTTP request of the MCP transport. Not part of the advertised schema."""
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"{server_name}/{tool}: MCP tool handlers must be async (E-46)")
    in_schema = contract_input_schema(server_name, tool)
    # The advertised schema marks required fields. Let the handler validate them so
    # clients receive an AmberEnvelope for missing inputs as well.
    params = [inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY,
                                default=None, annotation=Any)
              for n in in_schema.get("properties", {})]
    if bind_request is not None:  # the injected Context is excluded from the advertised schema (parameters are overridden)
        params.append(inspect.Parameter("amber_ctx", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))
    env_model = typed_envelope_model(server_name, tool)

    async def _handler(amber_ctx: Any = None, **kwargs: Any) -> Annotated[CallToolResult, env_model]:  # type: ignore[valid-type]
        t0 = time.perf_counter()
        args = {k: v for k, v in kwargs.items() if v is not None}

        def ms() -> int:
            return int((time.perf_counter() - t0) * 1000)
        try:
            try:
                validate_tool_input(server_name, tool, args)
            except ContractViolation as bad:
                raise ToolFailure("INVALID_INPUT", str(bad)) from bad
            if bind_request is None:
                out = await fn(args)
            else:
                req, rid = None, None
                try:  # no request context (in-process call_tool) -> None: the caller's own binding stays in force
                    rc = amber_ctx.request_context if amber_ctx is not None else None
                    req, rid = (getattr(rc, "request", None), rc.request_id) if rc is not None else (None, None)
                except (ValueError, AttributeError):
                    pass
                with bind_request(req, rid):
                    out = await fn(args)
            env = build_envelope(server=server_name, tool=tool, tool_version=tool_version, input_obj=args,
                                 result=out.result, status=out.status, hitl=out.hitl, citations=out.citations,
                                 warnings=out.warnings, confidence=out.confidence, job_id=out.job_id,
                                 node_id=out.node_id, latency_ms=ms())
        except Exception as e:  # every failure becomes a typed, contract-valid ERROR envelope
            code, msg, retryable = _error_code(e)
            if code == "INTERNAL":
                log.exception("%s/%s failed", server_name, tool)
            env = build_error_envelope(server=server_name, tool=tool, tool_version=tool_version, input_obj=args,
                                       code=code, message=msg, retryable=retryable,
                                       warnings=getattr(e, "warnings", None), job_id=getattr(e, "job_id", None),
                                       latency_ms=ms())
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(env))], structured_content=env,
                              is_error=env["status"] == "ERROR")

    _handler.__signature__ = inspect.Signature(params, return_annotation=Annotated[CallToolResult, env_model])  # type: ignore[attr-defined]
    _handler.__annotations__ = {"return": Annotated[CallToolResult, env_model], **{p.name: (Context if p.name == "amber_ctx" else Any) for p in params}}
    _handler.__name__ = tool
    server.add_tool(_handler, name=tool, description=description, annotations=annotations, structured_output=True)
    registered = server._tool_manager.get_tool(tool)  # noqa: SLF001 - advertise the exact contract schemas
    registered.parameters = in_schema
    registered.fn_metadata.output_schema = contract_output_schema(server_name, tool)
