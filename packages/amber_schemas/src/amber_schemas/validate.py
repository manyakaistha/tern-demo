"""Boundary validation against BOTH frozen JSON contracts.

Generated Pydantic does not enforce the envelope's ``if/then`` anchor rules (a ``PDF_SPAN``
citation without ``page``/``bbox`` passes Pydantic), so every MCP boundary must also run
``validate_boundary`` (jsonschema, Draft 2020-12).

Rules (frozen for Wave 1, every server uses them):

* the envelope always validates against ``envelope.schema.json``;
* ``status != "ERROR"``: ``result`` validates against the tool's ``*_out`` def from
  ``tools.schema.json -> x-tool-registry``;
* ``status == "ERROR"``: ``error`` is required and ``result`` must be ``{}`` (an error has no
  partial tool result; ``*_out`` is not checked);
* tool inputs validate against the tool's ``*_in`` def (``validate_tool_input``).
"""
from __future__ import annotations

import hashlib
import json
from functools import cache
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

__all__ = [
    "ContractViolation", "envelope_schema", "tools_schema", "registry", "tool_def_names",
    "validate_envelope", "validate_tool_input", "validate_tool_result", "validate_boundary",
    "contract_hash", "contract_text",
]


class ContractViolation(ValueError):
    """A payload crossed an MCP boundary without satisfying the frozen contracts."""

    def __init__(self, where: str, err: ValidationError | str):
        self.where = where
        self.detail = err.message if isinstance(err, ValidationError) else str(err)
        self.path = "/".join(str(p) for p in err.absolute_path) if isinstance(err, ValidationError) else ""
        super().__init__(f"{where}: {self.detail} (at /{self.path})")


def contract_text(name: str) -> str:
    """Raw text of a frozen contract file (``envelope.schema.json``, ``harness.sql``, ...)."""
    return resources.files("amber_schemas").joinpath("contracts", name).read_text()


@cache
def envelope_schema() -> dict[str, Any]:
    return json.loads(contract_text("envelope.schema.json"))


@cache
def tools_schema() -> dict[str, Any]:
    return json.loads(contract_text("tools.schema.json"))


def registry() -> dict[str, dict[str, dict[str, str]]]:
    """server -> tool -> {"in": "#/$defs/x_in", "out": "#/$defs/x_out"} (46 tools, 11 servers)."""
    return {s: t for s, t in tools_schema()["x-tool-registry"].items() if not s.startswith("_")}


def tool_def_names(server: str, tool: str) -> tuple[str, str]:
    try:
        entry = registry()[server][tool]
    except KeyError as e:
        raise ContractViolation(f"{server}/{tool}", f"tool not in x-tool-registry: {e}") from None
    return entry["in"].rsplit("/", 1)[-1], entry["out"].rsplit("/", 1)[-1]


@cache
def _envelope_validator() -> Draft202012Validator:
    return Draft202012Validator(envelope_schema(), format_checker=FormatChecker())


@cache
def _def_validator(defname: str) -> Draft202012Validator:
    ts = tools_schema()
    if defname not in ts["$defs"]:
        raise ContractViolation(defname, "no such $def in tools.schema.json")
    return Draft202012Validator({"$schema": ts["$schema"], "$defs": ts["$defs"], "$ref": f"#/$defs/{defname}"},
                                format_checker=FormatChecker())


def _check(v: Draft202012Validator, instance: Any, where: str) -> None:
    err = next(iter(sorted(v.iter_errors(instance), key=lambda e: list(e.absolute_path))), None)
    if err is not None:
        raise ContractViolation(where, err)


def validate_envelope(envelope: dict[str, Any]) -> None:
    _check(_envelope_validator(), envelope, "envelope.schema.json")


def validate_tool_input(server: str, tool: str, args: dict[str, Any]) -> None:
    in_def, _ = tool_def_names(server, tool)
    _check(_def_validator(in_def), args, f"tools.schema.json#/$defs/{in_def}")


def validate_tool_result(server: str, tool: str, result: dict[str, Any]) -> None:
    _, out_def = tool_def_names(server, tool)
    _check(_def_validator(out_def), result, f"tools.schema.json#/$defs/{out_def}")


def validate_boundary(server: str, tool: str, envelope: dict[str, Any]) -> None:
    """The one check every response of every tool passes before it leaves a server."""
    validate_envelope(envelope)
    prov = envelope["provenance"]
    if (prov["server"], prov["tool"]) != (server, tool):
        raise ContractViolation(f"{server}/{tool}", f"provenance names {prov['server']}/{prov['tool']}")
    if envelope["status"] == "ERROR":
        if "error" not in envelope:
            raise ContractViolation(f"{server}/{tool}", "status ERROR requires an error object")
        if envelope["result"] != {}:
            raise ContractViolation(f"{server}/{tool}", "status ERROR requires result == {}")
        return
    validate_tool_result(server, tool, envelope["result"])


def _ref_closure(defname: str) -> dict[str, Any]:
    defs = tools_schema()["$defs"]
    seen: dict[str, Any] = {}
    stack = [defname]
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen[d] = defs[d]
        blob = json.dumps(defs[d])
        for part in blob.split('"$ref": "#/$defs/')[1:]:
            stack.append(part.split('"', 1)[0])
    return seen


def contract_hash(server: str, tool: str) -> str:
    """sha256 over the canonical in/out defs and everything they reference (contract pinning, E-40)."""
    in_def, out_def = tool_def_names(server, tool)
    closure = {**_ref_closure(in_def), **_ref_closure(out_def)}
    canon = json.dumps({"in": in_def, "out": out_def, "defs": closure}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()
