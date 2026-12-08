"""Workspace usage from persisted LLM and specialist spans."""
from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from amber_harness.clock import parse_iso
from amber_harness.telemetry import (
    SUBSCRIPTION_PROVIDERS,
    TOKEN_TYPES,
    PRICE_TYPES,
    Pricing,
    _json_obj,
    cost_by_type,
    usage_provider,
)

TOTAL_TOKEN_FIELDS = tuple(f"{kind}_tokens" for kind in TOKEN_TYPES)
TOKEN_FIELDS = (*TOTAL_TOKEN_FIELDS, "cache_write_1h_tokens", "reasoning_tokens")
BASES = ("billed", "imputed", "reported", "replay", "unpriced")


@dataclass
class Usage:
    model: str
    provider: str
    basis: str
    calls: int
    tokens: dict[str, int]
    error: bool
    cost: float = 0.0
    reported: float | None = None
    components: dict[str, float] = field(default_factory=dict)
    cache_savings: float = 0.0
    list_price: float | None = None
    parts: list[Usage] = field(default_factory=list)


def _single_usage(row: Any, base: Pricing, pricing: Pricing) -> Usage | None:
    attrs = _json_obj(row["attrs"])
    if row["span_kind"] == "LLM":
        fields = {**dict(row), **attrs}
        calls = int(fields.get("llm_calls") or 1)
        model = row["model"] or attrs.get("model") or "unknown"
    else:
        specialist = _json_obj(attrs.get("specialist_usage"))
        calls = int(specialist.get("llm_calls") or 0)
        if not calls:
            return None
        fields = {**attrs, **specialist}
        models = specialist.get("models") or []
        # A multi-model envelope supplies one aggregate. It cannot attribute those tokens to an individual model.
        model = specialist.get("model") or (models[0] if len(models) == 1 else "unknown")
    provider = usage_provider(row["name"], fields)
    tokens = {key: int(fields.get(key) or 0) for key in TOKEN_FIELDS}
    error = row["status"] in ("ERROR", "TIMEOUT", "INTERRUPTED")
    legacy_basis = str(fields.get("cost_basis") or "").lower()
    basis = fields.get("basis")
    replay = (basis == "replay" or legacy_basis.startswith("replay") or provider == "replay"
              or any(fields.get(flag) for flag in ("replay", "replayed", "cache_hit")))
    if replay:
        recorded = {key: int(fields.get(f"recorded_{key}", tokens[key]) or 0) for key in TOKEN_FIELDS}
        return Usage(model, "replay", "replay", calls, recorded, error)

    subscription = (basis == "imputed" or legacy_basis.startswith("subscription")
                    or provider in SUBSCRIPTION_PROVIDERS or fields.get("subscription"))
    reported = fields.get("reported_cost_usd")
    stored = fields.get("cost_usd")
    if basis == "reported" and reported is None:
        reported = stored
    rates = pricing.rates(model, provider=provider)
    call = Usage(model, provider, "unpriced", calls, tokens, error,
                 reported=float(reported) if reported is not None else None)
    billable_tokens = {key: tokens[key] for key in (*TOTAL_TOKEN_FIELDS, "cache_write_1h_tokens")}
    if basis == "reported" or (reported is not None and not subscription and basis not in ("billed", "unpriced")):
        call.basis = "reported" if reported is not None else "unpriced"
        if call.basis == "reported" and (reference := base.rates(model, provider=provider)) is not None:
            reference = fields.get("price_rates") or reference
            call.list_price = sum(cost_by_type(reference, **billable_tokens).values())
    elif subscription and rates is not None:
        call.basis = "imputed"
        call.components = cost_by_type(rates, **billable_tokens)
        call.cost = sum(call.components.values())
        call.cache_savings = tokens["cache_read_tokens"] / 1_000_000 * (rates["input"] - rates["cache_read"])
    elif reported is not None and subscription:
        call.basis = "reported"
    elif not subscription and basis != "unpriced" and not fields.get("cost_unavailable") and stored is not None:
        # A historical zero needs a recorded or recognizable price. The schema's default zero is not evidence of a price.
        version = fields.get("pricing_version")
        recorded_rates = fields.get("price_rates")
        if recorded_rates is None and version in (None, base.version):
            recorded_rates = base.rates(model, provider=provider)
        components = cost_by_type(recorded_rates, **billable_tokens) if recorded_rates else {}
        matching_price = bool(components) and abs(sum(components.values()) - float(stored)) <= 0.0000005
        if basis == "billed" or stored > 0 or (matching_price and fields.get("pricing_version")):
            call.basis, call.cost = "billed", float(stored)
            # Older specialist envelopes round to six places and may omit token types entirely.
            if matching_price:
                call.components = components
                call.cache_savings = (tokens["cache_read_tokens"] / 1_000_000
                                      * (recorded_rates["input"] - recorded_rates["cache_read"]))
        elif rates is not None:
            call.basis = "billed"
            call.components = cost_by_type(rates, **billable_tokens)
            call.cost = sum(call.components.values())
            call.cache_savings = tokens["cache_read_tokens"] / 1_000_000 * (rates["input"] - rates["cache_read"])
    elif not subscription and rates is not None:
        # No live cost was recorded (e.g. model absent from pricing.yaml); fill from current automatic/override rates.
        call.basis = "billed"
        call.components = cost_by_type(rates, **billable_tokens)
        call.cost = sum(call.components.values())
        call.cache_savings = tokens["cache_read_tokens"] / 1_000_000 * (rates["input"] - rates["cache_read"])
    return call


def _combine(parts: list[Usage], *, reported: float | None = None) -> Usage:
    """A CLI call stays one call even when several models contributed tokens."""
    first = parts[0]
    call = Usage(first.model, first.provider, first.basis, first.calls,
                 {key: sum(p.tokens[key] for p in parts) for key in TOKEN_FIELDS}, first.error,
                 reported=reported, parts=parts)
    if any(p.basis == "unpriced" for p in parts):
        call.basis = "unpriced"
        return call
    call.cost = sum(p.cost for p in parts)
    call.components = {key: sum(p.components.get(key, 0.0) for p in parts) for key in PRICE_TYPES}
    call.cache_savings = sum(p.cache_savings for p in parts)
    return call


def _usage(row: Any, base: Pricing, pricing: Pricing) -> Usage | None:
    attrs = _json_obj(row["attrs"])
    fields = attrs if row["span_kind"] == "LLM" else _json_obj(attrs.get("specialist_usage"))
    replay = fields.get("replay") or fields.get("basis") == "replay" or fields.get("provider") == "replay"
    breakdown = fields.get("recorded_by_model" if replay else "by_model")
    if not breakdown:
        return _single_usage(row, base, pricing)
    parts = []
    for model, tokens in breakdown.items():
        per = {k: v for k, v in fields.items()
               if k not in {"by_model", "recorded_by_model", "reported_cost_usd", "cost_usd", "price_rates",
                            "cost_unavailable", "basis"}}
        per.update(tokens, model=model, models=[model])
        if replay:
            per.update(basis="replay", **{f"recorded_{k}": v for k, v in tokens.items()})
        elif (rates := (fields.get("price_rates_by_model") or {}).get(model)) is not None:
            per["price_rates"] = rates
            per["cost_usd"] = sum(cost_by_type(rates, **{k: int(tokens.get(k) or 0)
                                                      for k in (*TOTAL_TOKEN_FIELDS, "cache_write_1h_tokens")}).values())
        split = dict(row) | {"model": model, "cost_usd": None}
        split["attrs"] = json.dumps(per if row["span_kind"] == "LLM" else {"specialist_usage": per})
        part = _single_usage(split, base, pricing)
        if part is not None:
            parts.append(part)
    if not parts:
        return None
    reported = fields.get("reported_cost_usd")
    return _combine(parts, reported=float(reported) if reported is not None and not replay else None)


@dataclass
class Totals:
    calls: int = 0
    tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))
    recorded: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))
    bases: dict[str, int] = field(default_factory=lambda: dict.fromkeys(BASES, 0))
    billed_usd: float = 0.0
    imputed_usd: float = 0.0
    reported_usd: float = 0.0
    reported_list_price: float | None = None
    unallocated_cost: float = 0.0
    components: dict[str, float] = field(default_factory=lambda: dict.fromkeys(PRICE_TYPES, 0.0))
    cache_savings: float = 0.0
    error_calls: int = 0

    def add(self, call: Usage) -> None:
        self.calls += call.calls
        self.bases[call.basis] += call.calls
        self.error_calls += call.calls if call.error else 0
        target = self.recorded if call.basis == "replay" else self.tokens
        for kind, count in call.tokens.items():
            target[kind] += count
        if call.basis == "billed":
            self.billed_usd += call.cost
            if not call.components:
                self.unallocated_cost += call.cost
        elif call.basis == "imputed":
            self.imputed_usd += call.cost
        if call.reported is not None:
            self.reported_usd += call.reported
        if call.list_price is not None:
            self.reported_list_price = (self.reported_list_price or 0.0) + call.list_price
        for kind, cost in call.components.items():
            self.components[kind] += cost
        self.cache_savings += call.cache_savings

    def compact(self) -> dict[str, Any]:
        # Aggregates report the known subtotal. When every live call is unpriced there is no dollar figure.
        cost = self.billed_usd + self.imputed_usd
        unknown = self.bases["unpriced"]
        return {"calls": self.calls, "total_tokens": sum(self.tokens[k] for k in TOTAL_TOKEN_FIELDS),
                "cost_usd": None if unknown and unknown + self.bases["replay"] == self.calls else round(cost, 8),
                "unpriced_calls": unknown, "replay_calls": self.bases["replay"],
                "recorded_total_tokens": sum(self.recorded[k] for k in TOTAL_TOKEN_FIELDS),
                "billed_usd": round(self.billed_usd, 8), "imputed_usd": round(self.imputed_usd, 8),
                "reported_usd": round(self.reported_usd, 8)}

    def full(self) -> dict[str, Any]:
        input_total = sum(self.tokens[k] for k in TOTAL_TOKEN_FIELDS if k != "output_tokens")
        return {**self.compact(), **self.tokens, **{f"recorded_{k}": v for k, v in self.recorded.items()},
                "cost_by_type": {k: round(v, 8) for k, v in self.components.items()},
                "unallocated_cost_usd": round(self.unallocated_cost, 8),
                "reported_list_price_usd": (round(self.reported_list_price, 8)
                                            if self.reported_list_price is not None else None),
                "cache_savings_usd": round(self.cache_savings, 8),
                "cache_hit_rate": self.tokens["cache_read_tokens"] / input_total if input_total else 0.0,
                "basis_calls": self.bases, "error_calls": self.error_calls}


def observed_usage_models(c: Any, *, jobs: Iterable[str] | None = None) -> dict[str, str | None]:
    """Distinct models (with provider hint) that appear in persisted LLM and specialist usage spans."""
    args: list[Any] = []
    query = """
        SELECT s.span_kind, s.name, s.model, s.attrs
        FROM telemetry_spans s
        WHERE s.span_kind IN ('LLM','MCP_CALL')
          AND (s.span_kind='LLM' OR (s.span_kind='MCP_CALL' AND json_extract(s.attrs,'$.specialist_usage.llm_calls')>0))
    """
    if jobs is not None:
        job_list = list(jobs)
        if not job_list:
            return {}
        query += " AND s.trace_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(job_list))
    found: dict[str, str | None] = {}
    for row in c.execute(query, args):
        attrs = _json_obj(row["attrs"])
        if row["span_kind"] == "LLM":
            model = row["model"] or attrs.get("model")
            models = [model] if isinstance(model, str) and model and model != "unknown" else []
            prov = usage_provider(row["name"], attrs)
            models.extend((attrs.get("by_model") or attrs.get("recorded_by_model") or {}).keys())
        else:
            specialist = _json_obj(attrs.get("specialist_usage"))
            if not int(specialist.get("llm_calls") or 0):
                continue
            raw_models = specialist.get("models") or []
            single = specialist.get("model")
            candidates = ([single] if isinstance(single, str) and single else []) + [
                m for m in raw_models if isinstance(m, str) and m
            ]
            models = [m for m in candidates if m != "unknown"]
            models.extend((specialist.get("by_model") or specialist.get("recorded_by_model") or {}).keys())
            prov = usage_provider(row["name"], {**attrs, **specialist})
        hint = None if prov in ("unknown", "replay") else prov
        for m in models:
            if m not in found or (found[m] is None and hint is not None):
                found[m] = hint
    return found


WORKSPACE_TRACE = "assistant"


def usage_report(c: Any, *, base: Pricing, tenant_id: str, start: datetime, end: datetime,
                 bucket: str, projects: dict[str, str], project: str | None, default_project: str,
                 scoped: bool, provider: str | None = None, model: str | None = None) -> dict[str, Any]:
    pricing = base.effective(c, tenant_id)
    totals = Totals()
    providers: dict[str, Totals] = defaultdict(Totals)
    models: dict[tuple[str, str, str], Totals] = defaultdict(Totals)
    series: dict[tuple[str, str], Totals] = defaultdict(Totals)
    jobs: dict[str, Totals] = defaultdict(Totals)
    titles = {}
    # Ask Tern chat spans (trace WORKSPACE_TRACE) belong to no job and carry no tenant: only unscoped, whole-workspace
    # reports (local mode, the static token) include them, never a project or tenant-scoped one.
    args: list[Any] = [start.isoformat(), end.isoformat(), WORKSPACE_TRACE, int(not scoped and project is None)]
    query = """
        SELECT s.*, j.goal_text AS title
        FROM telemetry_spans s LEFT JOIN jobs j ON j.job_id=s.trace_id
        WHERE julianday(s.started_at) BETWEEN julianday(?) AND julianday(?)
          AND (j.job_id IS NOT NULL OR (s.trace_id=? AND ?))
          AND s.span_kind IN ('LLM','MCP_CALL')
          AND (s.span_kind='LLM' OR (s.span_kind='MCP_CALL' AND json_extract(s.attrs,'$.specialist_usage.llm_calls')>0))
    """
    if scoped:
        query += " AND s.trace_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(list(projects)))
    for row in c.execute(query, args):
        job_id = row["trace_id"]
        if project is not None and projects.get(job_id, default_project) != project:
            continue
        # julianday has millisecond resolution. Enforce the half-open window with the full stored precision.
        started = parse_iso(row["started_at"]).astimezone(UTC)
        if not start <= started < end:
            continue
        usage = _usage(row, base, pricing)
        if usage is None or (provider is not None and usage.provider != provider):
            continue
        if model is not None:
            if usage.parts:
                selected = [p for p in usage.parts if p.model == model]
                if not selected:
                    continue
                usage = _combine(selected)
            elif usage.model != model:
                continue
        bucket_start = started.replace(hour=0 if bucket == "day" else started.hour, minute=0, second=0, microsecond=0)
        stamp = bucket_start.isoformat(timespec="seconds").replace("+00:00", "Z")
        groups = [totals, providers[usage.provider], series[stamp, usage.provider]]
        if row["title"] is not None:  # a job's span; workspace chat spans have no job row
            titles[job_id] = row["title"]
            groups.append(jobs[job_id])
        for group in groups:
            group.add(usage)
        for part in usage.parts or [usage]:
            models[part.model, part.provider, part.basis].add(part)

    return {
        "window": {"from": start.isoformat().replace("+00:00", "Z"), "to": end.isoformat().replace("+00:00", "Z"),
                   "bucket": bucket},
        "pricing_version": pricing.version,
        "imputed_at_current_prices": True,
        "totals": totals.full(),
        "by_provider": [{"provider": key, **group.full()} for key, group in sorted(providers.items())],
        "by_model": [{"model": m, "provider": p, "basis": b, "priced": b in ("billed", "imputed", "reported"), **group.full()}
                     for (m, p, b), group in sorted(models.items())],
        "series": [{"bucket_start": stamp, "provider": p, **group.compact()} for (stamp, p), group in sorted(series.items())],
        "by_job": [{"job_id": job, "title": titles[job], "project": projects.get(job, default_project), **group.compact()}
                   for job, group in sorted(jobs.items())],
        "unpriced": [{"model": m, "provider": p, "calls": group.calls, "total_tokens": group.compact()["total_tokens"]}
                     for (m, p, b), group in sorted(models.items()) if b == "unpriced"],
    }
