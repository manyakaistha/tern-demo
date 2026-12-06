"""Contract assertions shared by tests/ and evals/ (no runtime code imports this)."""
from __future__ import annotations

from functools import cache
from typing import Any

from amber_schemas.validate import envelope_schema, tools_schema


@cache
def nullable_property_names() -> frozenset[str]:
    """Property names whose schema explicitly allows ``null`` in either contract file."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in (node.get("properties") or {}).items():
                t = v.get("type") if isinstance(v, dict) else None
                if t == "null" or (isinstance(t, list) and "null" in t):
                    names.add(k)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(envelope_schema())
    walk(tools_schema())
    return frozenset(names)


def null_paths(instance: Any, path: str = "") -> list[str]:
    out: list[str] = []
    if instance is None:
        return [path or "/"]
    if isinstance(instance, dict):
        for k, v in instance.items():
            out += null_paths(v, f"{path}/{k}")
    elif isinstance(instance, list):
        for i, v in enumerate(instance):
            out += null_paths(v, f"{path}/{i}")
    return out


def unexpected_nulls(instance: Any) -> list[str]:
    """Null values anywhere in ``instance`` except at properties the schema declares nullable."""
    allowed = nullable_property_names()
    return [p for p in null_paths(instance) if p.rsplit("/", 1)[-1] not in allowed]
