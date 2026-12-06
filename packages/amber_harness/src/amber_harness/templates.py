"""Deterministic template compiler (the non-LLM half of blueprint 4.1 step 3).

A template is YAML: ``job_type``, ``description``, ``params`` (GoalSpec keys it needs), ``optional_params`` (keys that scope the job when present; absent ones
substitute as null and a node with ``when: <param>`` is left out when that param is absent), ``derived``
(e.g. ``quorum: {majority_of: vendor_pool}``) and ``nodes``. Node fields:
``id`` / ``type`` / ``params`` / ``after`` (ids; ``prefix:*`` globs) / ``for_each`` (a list param;
``{item}`` is substituted). Strings ``"{name}"`` are replaced by the typed value; other ``{name}``
occurrences are string-formatted. ``{for_each: p, value: "..."}`` inside params expands to a list.

The LLM planner (Wave 3) only ever *chooses* a template and fills GoalSpec; this compiler and
``graph.validate_plan`` decide what actually runs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from amber_harness.graph import validate_plan

_FULL = re.compile(r"^\{(\w+)\}$")


class TemplateError(ValueError):
    def __init__(self, message: str, missing: list[str] | None = None):
        super().__init__(message)
        self.missing = missing or []


@dataclass(frozen=True)
class Template:
    job_type: str
    description: str
    params: list[str]
    derived: dict[str, Any]
    nodes: list[dict[str, Any]]
    optional_params: tuple[str, ...] = ()


def load_templates(directory: str | Path) -> dict[str, Template]:
    out: dict[str, Template] = {}
    d = Path(directory)
    if not d.exists():
        return out
    for p in sorted(d.glob("*.yaml")):
        raw = yaml.safe_load(p.read_text())
        t = Template(raw["job_type"], raw["description"], list(raw.get("params", [])), dict(raw.get("derived", {})),
                     list(raw["nodes"]), tuple(raw.get("optional_params", [])))
        out[t.job_type] = t
    return out


def _subst(v: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(v, str):
        m = _FULL.match(v)
        if m and m.group(1) in ctx:
            return ctx[m.group(1)]
        return v.format_map(_SafeDict(ctx)) if "{" in v else v
    if isinstance(v, list):
        return [_subst(x, ctx) for x in v]
    if isinstance(v, dict):
        if set(v) == {"for_each", "value"}:
            return [_subst(v["value"], {**ctx, "item": it}) for it in ctx[v["for_each"]]]
        return {k: _subst(x, ctx) for k, x in v.items()}
    return v


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def compile_template(t: Template, goal_spec: dict[str, Any], *, dry_run: bool = False,
                     side_effecting_types: set[str] | None = None) -> dict[str, Any]:
    missing = [p for p in t.params if goal_spec.get(p) in (None, "", [], "PREQUALIFIED")]
    if missing:
        raise TemplateError(f"{t.job_type} needs grounded values for {missing}", missing)
    ctx: dict[str, Any] = dict(goal_spec)
    for name in t.optional_params:
        if ctx.get(name) in (None, "", []):
            ctx[name] = None
    for name, rule in t.derived.items():
        if "majority_of" in rule:
            ctx[name] = len(ctx[rule["majority_of"]]) // 2 + 1
        else:
            raise TemplateError(f"unknown derived rule for {name}: {rule}")
    nodes: list[dict[str, Any]] = []
    raw_after: dict[str, list[str]] = {}
    skipped: set[str] = set()
    for spec in t.nodes:
        if "when" in spec and not ctx.get(spec["when"]):
            skipped.add(spec["id"])
            continue
        items = ctx[spec["for_each"]] if "for_each" in spec else [None]
        for it in items:
            local = {**ctx, "item": it} if it is not None else ctx
            nid = _subst(spec["id"], local)
            params = _subst(spec.get("params", {}), local)
            if dry_run and spec["type"] in (side_effecting_types or set()):
                params["mode"] = "DRAFT"
            nodes.append({"id": nid, "type": spec["type"], "params": params})
            raw_after[nid] = [_subst(a, local) for a in spec.get("after", []) if a not in skipped]
    ids = [n["id"] for n in nodes]
    edges: list[list[str]] = []
    for nid, afters in raw_after.items():
        for a in afters:
            srcs = [i for i in ids if i.startswith(a[:-1])] if a.endswith("*") else [a]
            edges += [[s, nid] for s in srcs]
    validate_plan(ids, [tuple(e) for e in edges])  # type: ignore[misc]
    return {"nodes": nodes, "edges": edges}
