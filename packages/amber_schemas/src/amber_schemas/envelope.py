"""Builders for ``AmberEnvelope`` (frozen shared surface for every server in the suite).

Every builder goes generated-model -> ``model_dump(mode="json", by_alias=True)`` (``AmberBase``
drops unset optional ``None``) -> ``validate_boundary`` (jsonschema, both contract files).
A builder therefore never returns an envelope that would fail the contract.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel

from amber_schemas.models import envelope as E
from amber_schemas.validate import validate_boundary

SCHEMA_VERSION = "amber.envelope/1.0"
ErrorCode = str  # one of envelope.schema.json#/$defs/error/properties/code/enum


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def fingerprint(obj: Any) -> str:
    """sha256 hex of the canonical JSON of ``obj`` (provenance.input_fingerprint)."""
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def _dump(x: Any) -> Any:
    if isinstance(x, BaseModel):
        return x.model_dump(mode="json", by_alias=True)
    return x


def build_envelope(
    *,
    server: str,
    tool: str,
    tool_version: str,
    input_obj: Any,
    result: BaseModel | dict[str, Any],
    status: str = "OK",
    citations: list[dict[str, Any]] | None = None,
    confidence: dict[str, Any] | None = None,
    hitl: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    warnings: list[dict[str, Any]] | None = None,
    error: dict[str, Any] | None = None,
    job_id: str | None = None,
    node_id: str | None = None,
    latency_ms: int = 0,
) -> dict[str, Any]:
    env = E.AmberEnvelope(
        schema_version=SCHEMA_VERSION,
        status=status,
        result=_dump(result),
        citations=citations or [],
        confidence=confidence or {"score": 1.0, "band": "HIGH", "method": "deterministic", "components": {}},
        hitl=hitl or {"required": False},
        telemetry=telemetry or {"latency_ms": max(0, int(latency_ms)), "llm_calls": 0, "input_tokens": 0,
                                "output_tokens": 0, "cost_usd": 0.0},
        provenance={"server": server, "tool": tool, "tool_version": tool_version,
                    "input_fingerprint": fingerprint(input_obj), "job_id": job_id, "node_id": node_id},
        warnings=warnings,
        error=error,
    )
    out = env.model_dump(mode="json", by_alias=True)
    validate_boundary(server, tool, out)
    return out


def build_error_envelope(
    *,
    server: str,
    tool: str,
    tool_version: str,
    input_obj: Any,
    code: ErrorCode,
    message: str,
    retryable: bool = False,
    warnings: list[dict[str, Any]] | None = None,
    job_id: str | None = None,
    latency_ms: int = 0,
) -> dict[str, Any]:
    return build_envelope(
        server=server, tool=tool, tool_version=tool_version, input_obj=input_obj, result={},
        status="ERROR", error={"code": code, "message": message[:2000], "retryable": retryable},
        confidence={"score": 0.0, "band": "LOW", "method": "deterministic", "components": {}},
        warnings=warnings, job_id=job_id, latency_ms=latency_ms,
    )
