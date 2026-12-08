"""Telemetry span recorder (OTel-shaped rows in telemetry_spans; trace_id = job_id).

Wall-clock ms comes from ``time.perf_counter``; USD cost is computed deterministically from
``config/pricing.yaml`` (never estimated by an LLM). LLM spans also roll up into
``jobs.spent_usd`` / ``jobs.llm_calls`` (budget guard input) and the ``v_job_economics`` view.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from amber_harness.actor_context import CURRENT_ACTOR
from amber_harness.clock import iso
from amber_harness.ids import span_id
from amber_harness.llm import model_tokens


# Append-only snapshots double as the audit log. The write and its actor/version commit together.
USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_price_overrides (
    tenant_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    actor TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    models TEXT NOT NULL CHECK (json_valid(models)),
    mappings TEXT NOT NULL CHECK (json_valid(mappings)),
    PRIMARY KEY (tenant_id, revision)
);
CREATE INDEX IF NOT EXISTS ix_usage_span_time ON telemetry_spans(julianday(started_at))
    WHERE span_kind IN ('LLM','MCP_CALL');
"""

TOKEN_TYPES = ("input", "cache_read", "cache_write", "output")
PRICE_TYPES = (*TOKEN_TYPES, "cache_write_1h")
PROVIDERS = frozenset({"anthropic", "openai", "claude_code", "codex_cli", "groq", "replay"})
SUBSCRIPTION_PROVIDERS = frozenset({"claude_code", "codex_cli"})


def usage_provider(name: str, attrs: dict[str, Any]) -> str:
    for key in ("provider", "llm_provider"):
        if isinstance(value := attrs.get(key), str) and value.strip():
            return value.strip().lower().replace("-", "_")
    parts = re.split(r"[^a-z0-9_]+", name.lower().replace("-", "_"))
    return next((part for part in parts if part in PROVIDERS), "unknown")


@dataclass
class Pricing:
    version: str
    models: dict[str, dict[str, float | None]]
    cache_write_multiplier: float = 1.25
    mappings: dict[str, str] = field(default_factory=dict)
    source_notes: dict[str, str | None] = field(default_factory=dict)
    overridden: frozenset[str] = frozenset()
    automatic: Any = None  # optional AutoPriceCatalog (override > file > automatic)

    @classmethod
    def load(cls, path: str | Path, *, automatic: Any = None) -> Pricing:
        d = yaml.safe_load(Path(path).read_text())
        models = {model: {k: rate for k, rate in entry.items() if k in PRICE_TYPES}
                  for model, entry in d["models"].items()}
        notes = {model: entry.get("source_note", d.get("source_note")) for model, entry in d["models"].items()}
        return cls(d["pricing_version"], models, float(d.get("cache_write_multiplier", 1.25)),
                   d.get("mappings") or {}, notes, automatic=automatic)

    def rates(self, model: str, *, provider: str | None = None) -> dict[str, float] | None:
        visited = set()
        while model in self.mappings:
            if model in visited:
                return None
            visited.add(model)
            model = self.mappings[model]
        if model in self.models:
            return self._model_rates(model)
        if self.automatic is not None:
            mp = self.automatic.lookup(model, provider=provider)
            if mp is not None:
                return self._rates_from_dict(mp.to_pricing_dict())
        return None

    def _model_rates(self, model: str) -> dict[str, float]:
        return self._rates_from_dict(self.models[model])

    def _rates_from_dict(self, p: Mapping[str, float | None]) -> dict[str, float]:
        input_price = float(p["input"])
        cache_write = p.get("cache_write")
        cache_write = input_price * self.cache_write_multiplier if cache_write is None else float(cache_write)
        return {"input": input_price, "output": float(p["output"]), "cache_read": float(p["cache_read"]),
                "cache_write": cache_write,
                "cache_write_1h": float(p["cache_write_1h"]) if p.get("cache_write_1h") is not None else cache_write}

    def cost(self, model: str, *, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0,
             cache_write_tokens: int = 0, cache_write_1h_tokens: int = 0, provider: str | None = None) -> float:
        rates = self.rates(model, provider=provider)
        if rates is None:
            raise KeyError(f"no price for model {model!r} in pricing {self.version}")
        return round(sum(cost_by_type(rates, input_tokens=input_tokens, output_tokens=output_tokens,
                                      cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                      cache_write_1h_tokens=cache_write_1h_tokens).values()), 8)

    def usage_cost(self, usage: Any, *, provider: str | None = None) -> float | None:
        """Price each model's own tokens; one missing model makes the call unpriced."""
        if getattr(usage, "replay", False):
            return 0.0
        total = 0.0
        for model, tokens in model_tokens(usage).items():
            rates = self.rates(model, provider=provider)
            if rates is None:
                return None
            total += sum(cost_by_type(rates, **{k: v for k, v in tokens.items() if k != "reasoning_tokens"}).values())
        return round(total, 8)

    def _with_overrides(self, revision: int, models: dict[str, Any], mappings: dict[str, str]) -> Pricing:
        return Pricing(f"{self.version}+overrides-{revision}", self.models | models, self.cache_write_multiplier,
                       self.mappings | mappings, self.source_notes, frozenset(models), automatic=self.automatic)

    @staticmethod
    def _overrides(c: Any, tenant_id: str) -> tuple[int, dict[str, Any], dict[str, str]]:
        row = c.execute(
            "SELECT revision, models, mappings FROM usage_price_overrides WHERE tenant_id=? ORDER BY revision DESC LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return (row[0], json.loads(row[1]), json.loads(row[2])) if row else (0, {}, {})

    def effective(self, c: Any, tenant_id: str = "default") -> Pricing:
        revision, models, mappings = self._overrides(c, tenant_id)
        return self._with_overrides(revision, models, mappings) if revision else self

    def update(self, c: Any, tenant_id: str, actor: str, *, models: dict[str, Any], mappings: dict[str, str],
               reset: list[str]) -> Pricing:
        revision, old_models, old_mappings = self._overrides(c, tenant_id)
        next_models = {k: v for k, v in old_models.items() if k not in reset} | models
        next_mappings = {k: v for k, v in old_mappings.items() if k not in reset} | mappings
        if (next_models, next_mappings) == (old_models, old_mappings):
            return self._with_overrides(revision, old_models, old_mappings) if revision else self
        updated = self._with_overrides(revision + 1, next_models, next_mappings)
        for model in models:
            if not all(math.isfinite(rate) for rate in updated._model_rates(model).values()):
                raise ValueError(f"effective rates for {model!r} must be finite")
        for alias in updated.mappings:
            if updated.rates(alias) is None:
                raise ValueError(f"mapping {alias!r} must resolve to a priced model without a cycle")
        c.execute("INSERT INTO usage_price_overrides VALUES (?,?,?,?,?,?)",
                  (tenant_id, revision + 1, actor, iso(datetime.now(UTC)),
                   json.dumps(next_models, sort_keys=True), json.dumps(next_mappings, sort_keys=True)))
        return updated

    def catalog(self, extra_models: Iterable[str] = (), *,
                providers: Mapping[str, str | None] | None = None) -> dict[str, Any]:
        models: dict[str, Any] = {}
        for model in sorted(self.models):
            # Catalog entries are actual model prices. Aliases are listed separately.
            price = self._model_rates(model)
            override = model in self.overridden
            models[model] = {**price, "source": "override" if override else "file",
                             "source_note": "Workspace override" if override else self.source_notes.get(model) or "Configured price file"}
        if self.automatic is not None:
            candidates = list(dict.fromkeys(
                m for m in (*extra_models, *self.mappings.values())
                if isinstance(m, str) and m and m != "unknown" and m not in self.models and m not in self.mappings
            ))
            auto_catalog = self.automatic.catalog if candidates else {}
            if candidates and auto_catalog:
                from amber_harness.price_sync import merge_prices, normalize_provider_hint

                norm_providers = {
                    k: norm for k, v in (providers or {}).items()
                    if (norm := normalize_provider_hint(v)) is not None
                }
                resolved = merge_prices(
                    model_ids=candidates,
                    automatic_catalog=auto_catalog,
                    fetched_at=self.automatic.fetched_at,
                    cache_write_multiplier=self.cache_write_multiplier,
                    providers=norm_providers,
                )
                for model, mp in resolved.sources.items():
                    entry: dict[str, Any] = {
                        "input": mp.input,
                        "output": mp.output,
                        "cache_read": mp.cache_read if mp.cache_read is not None else mp.input,
                        "cache_write": mp.cache_write,
                        "cache_write_1h": mp.cache_write_1h,
                        "source": "automatic",
                        "source_note": mp.source_note or (
                            f"LiteLLM catalog ({mp.fetched_date})" if mp.fetched_date else "LiteLLM catalog"
                        ),
                    }
                    if mp.fetched_date is not None:
                        entry["fetched_date"] = mp.fetched_date
                    if mp.fetched_at is not None:
                        entry["fetched_at"] = mp.fetched_at
                    models[model] = entry
        return {"pricing_version": self.version, "models": dict(sorted(models.items())),
                "mappings": dict(sorted(self.mappings.items()))}


def cost_by_type(rates: dict[str, float], **tokens: int) -> dict[str, float]:
    one_hour = min(tokens.get("cache_write_tokens", 0), max(0, tokens.get("cache_write_1h_tokens", 0)))
    costs = {kind: (tokens.get(f"{kind}_tokens", 0) / 1_000_000) * rates[kind] for kind in TOKEN_TYPES}
    costs["cache_write"] = (tokens.get("cache_write_tokens", 0) - one_hour) / 1_000_000 * rates["cache_write"]
    costs["cache_write_1h"] = one_hour / 1_000_000 * rates.get("cache_write_1h", rates["cache_write"])
    return costs


@dataclass
class Span:
    span_id: str
    trace_id: str
    kind: str
    name: str
    node_id: str | None
    parent_span_id: str | None
    started_at: str
    attrs: dict[str, Any] = field(default_factory=dict)
    model: str | None = None
    effort: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    status: str = "OK"

    def add_llm_usage(self, pricing: Pricing, model: str, *, input_tokens: int, output_tokens: int,
                      cache_read_tokens: int = 0, cache_write_tokens: int = 0, cache_write_1h_tokens: int = 0,
                      effort: str | None = None) -> float:
        c = pricing.cost(model, input_tokens=input_tokens, output_tokens=output_tokens,
                         cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                         cache_write_1h_tokens=cache_write_1h_tokens)
        self.model, self.effort = model, effort
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_read_tokens += cache_read_tokens
        self.cache_write_tokens += cache_write_tokens
        self.attrs["cache_write_1h_tokens"] = self.attrs.get("cache_write_1h_tokens", 0) + cache_write_1h_tokens
        self.cost_usd = round(self.cost_usd + c, 8)
        self.attrs.update(pricing_version=pricing.version, price_rates=pricing.rates(model))
        return c


class SpanRecorder:
    def __init__(self, store: Any, pricing: Pricing | None) -> None:
        self.store = store
        self.pricing = pricing

    @asynccontextmanager
    async def span(self, trace_id: str, kind: str, name: str, *, node_id: str | None = None,
                   parent_span_id: str | None = None, attrs: dict[str, Any] | None = None,
                   span_id_: str | None = None) -> AsyncIterator[Span]:
        sp = Span(span_id_ or span_id(), trace_id, kind, name, node_id, parent_span_id, iso(datetime.now(UTC)), dict(attrs or {}))
        t0 = time.perf_counter()
        try:
            yield sp
        except BaseException as e:
            if isinstance(e, asyncio.CancelledError):
                sp.status = "CANCELLED"
            elif not getattr(e, "_amber_ok", False):  # Suspend is a normal outcome, not an error
                sp.status = "ERROR"
                sp.attrs.setdefault("error", f"{type(e).__name__}: {e}"[:500])
            raise
        finally:
            dur = int((time.perf_counter() - t0) * 1000)
            await self.store.tx(lambda c: self._write(c, sp, dur))

    async def observe_llm(self, trace_id: str, name: str, usage: Any, duration_ms: int) -> None:
        """Persist usage from a configured call whose job ID became available after the reply."""
        provider = usage_provider(name, {"provider": getattr(usage, "provider", None)})
        replay = getattr(usage, "replay", False) or provider == "replay"
        if not usage.calls and not replay:
            return
        model = usage.models[0] if len(usage.models) == 1 else "unknown"
        sp = Span(span_id(), trace_id, "LLM", name, None, None, iso(datetime.now(UTC)), model=model)
        tokens = {f"{kind}_tokens": getattr(usage, f"{kind}_tokens") for kind in TOKEN_TYPES}
        tokens["cache_write_1h_tokens"] = getattr(usage, "cache_write_1h_tokens", 0)
        reasoning = getattr(usage, "reasoning_tokens", 0)
        reported = getattr(usage, "reported_cost_usd", None)
        subscription = getattr(usage, "subscription", False) or provider in SUBSCRIPTION_PROVIDERS
        sp.attrs.update(provider=provider, reasoning_tokens=reasoning, reported_cost_usd=reported,
                        llm_calls=usage.calls or 1)
        breakdown = getattr(usage, "by_model", {})
        if breakdown and not replay:
            sp.attrs["by_model"] = breakdown
        actor = CURRENT_ACTOR.get()
        tenant = actor.tenant_id if actor and actor.actor != "legacy_static" else None

        def write(c: Any) -> None:
            if replay:
                sp.attrs.update(
                    basis="replay", replay=True, reasoning_tokens=0, reported_cost_usd=None,
                    **{f"recorded_{key}": getattr(usage, f"recorded_{key}", 0) or value for key, value in tokens.items()},
                    recorded_reasoning_tokens=getattr(usage, "recorded_reasoning_tokens", 0) or reasoning,
                )
                recorded = getattr(usage, "recorded_by_model", {}) or breakdown
                if recorded:
                    sp.attrs["recorded_by_model"] = recorded
            else:
                for key, count in tokens.items():
                    if key == "cache_write_1h_tokens":
                        sp.attrs[key] = count
                    else:
                        setattr(sp, key, count)
                job = c.execute("SELECT tenant_id FROM jobs WHERE job_id=?", (trace_id,)).fetchone()
                pricing = self.pricing.effective(c, tenant or (job[0] if job else "default")) if self.pricing else None
                cost = pricing.usage_cost(usage, provider=provider) if pricing else None
                if cost is not None:
                    sp.cost_usd = cost
                    sp.attrs.update(pricing_version=pricing.version)
                    if breakdown:
                        sp.attrs["price_rates_by_model"] = {m: pricing.rates(m, provider=provider) for m in breakdown}
                    else:
                        sp.attrs["price_rates"] = pricing.rates(model, provider=provider)
                else:
                    sp.attrs["cost_unavailable"] = True
                if subscription:
                    sp.attrs["cost_basis"] = "SUBSCRIPTION (imputed at list API price)"
                if cost is None and breakdown:
                    sp.attrs["basis"] = "unpriced"
                elif reported is not None and (not subscription or cost is None):
                    sp.attrs["basis"] = "reported"
                elif cost is None:
                    sp.attrs["basis"] = "unpriced"
                else:
                    sp.attrs["basis"] = "imputed" if subscription else "billed"
            self._write(c, sp, duration_ms)

        await self.store.tx(write)

    @staticmethod
    def _write(c: Any, sp: Span, duration_ms: int) -> None:
        c.execute(
            "INSERT INTO telemetry_spans(span_id,trace_id,parent_span_id,node_id,span_kind,name,model,effort,input_tokens,"
            "cache_write_tokens,cache_read_tokens,output_tokens,cost_usd,started_at,ended_at,duration_ms,status,attrs)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sp.span_id, sp.trace_id, sp.parent_span_id, sp.node_id, sp.kind, sp.name, sp.model, sp.effort,
             sp.input_tokens, sp.cache_write_tokens, sp.cache_read_tokens, sp.output_tokens, sp.cost_usd,
             sp.started_at, iso(datetime.now(UTC)), duration_ms, sp.status, json.dumps(sp.attrs, default=str)))
        if sp.kind == "LLM" and sp.attrs.get("basis") != "replay":
            c.execute("UPDATE jobs SET spent_usd=spent_usd+?, llm_calls=llm_calls+? WHERE job_id=?",
                      (sp.cost_usd, sp.attrs.get("llm_calls", 1), sp.trace_id))


def interrupt_orphan_calls(c: Any) -> list[str]:
    """Boot (R-35): a specialist call whose ``MCP_CALL_STARTED`` has no span never finished (the process died mid-call).
    Record an ``INTERRUPTED`` span under the same span id, plus an ``MCP_CALL_INTERRUPTED`` event. The span carries no
    ``specialist_usage`` and no cost: an attempt that never returned an envelope is not counted as paid. Idempotent."""
    from amber_harness.events import emit  # local: events imports nothing from here, keep the module edge one-way

    orphans = c.execute(
        "SELECT e.seq, e.job_id, e.node_id, e.payload, e.created_at FROM event_log e WHERE e.event_type='MCP_CALL_STARTED'"
        " AND NOT EXISTS (SELECT 1 FROM telemetry_spans s WHERE s.span_id=json_extract(e.payload,'$.span_id'))"
        " ORDER BY e.seq").fetchall()
    out = []
    for seq, job_id, node_id, payload, created_at in orphans:
        p = json.loads(payload)
        attrs = json.dumps({"interrupted": True, "started_seq": seq, "attempt": p.get("attempt"),
                            "reason": "process stopped before the specialist call returned"})
        row = (p["span_id"], job_id, p.get("parent_span_id"), node_id, "MCP_CALL", f"{p['server']}/{p['tool']}",
               created_at, iso(datetime.now(UTC)))
        sql = ("INSERT INTO telemetry_spans(span_id,trace_id,parent_span_id,node_id,span_kind,name,started_at,ended_at,"
               "status,attrs) VALUES (?,?,?,?,?,?,?,?,?,?)")
        try:
            c.execute(sql, (*row, "INTERRUPTED", attrs))
        except sqlite3.IntegrityError:  # a database created before the INTERRUPTED status existed
            c.execute(sql, (*row, "CANCELLED", attrs))
        emit(c, job_id, "MCP_CALL_INTERRUPTED", node_id=node_id, causation_seq=seq,
             payload={"span_id": p["span_id"], "server": p["server"], "tool": p["tool"], "started_seq": seq},
             dedupe_key=f"mcp_call_interrupted:{p['span_id']}")
        out.append(p["span_id"])
    return out


def job_spend(c: Any, job_id: str) -> dict[str, Any]:
    """What a job has spent, rebuilt from persisted rows only (so a restart cannot reset it): harness-side LLM spans
    (``jobs.spent_usd``) plus the cost specialists reported in their envelopes (``MCP_CALL`` span ``specialist_usage``).
    ``unpriced`` counts model calls whose cost is UNKNOWN (no price for the model); they are never summed as $0."""
    j = c.execute("SELECT spent_usd, max_usd FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if j is None:
        return {"spent_usd": 0.0, "llm_usd": 0.0, "specialist_usd": 0.0, "max_usd": 0.0, "unpriced": 0}
    spec = c.execute("SELECT COALESCE(SUM(json_extract(attrs,'$.specialist_usage.cost_usd')),0) FROM telemetry_spans"
                     " WHERE trace_id=? AND span_kind='MCP_CALL'", (job_id,)).fetchone()[0]
    unpriced = c.execute(
        "SELECT COUNT(*) FROM telemetry_spans WHERE trace_id=? AND ((span_kind='LLM' AND json_extract(attrs,'$.cost_unavailable')=1)"
        " OR (span_kind='MCP_CALL' AND COALESCE(json_extract(attrs,'$.specialist_usage.llm_calls'),0)>0"
        " AND (json_extract(attrs,'$.specialist_usage.cost_usd') IS NULL"
        " OR json_extract(attrs,'$.specialist_usage.cost_unavailable')=1)))", (job_id,)).fetchone()[0]
    return {"spent_usd": float(j[0] or 0.0) + float(spec or 0.0), "llm_usd": float(j[0] or 0.0), "specialist_usd": float(spec or 0.0),
            "max_usd": float(j[1]), "unpriced": int(unpriced)}


def job_economics(c: Any, job_id: str) -> dict[str, Any]:
    r = c.execute("SELECT llm_calls, input_tokens, output_tokens, cost_usd, node_busy_ms FROM v_job_economics WHERE job_id=?",
                  (job_id,)).fetchone()
    j = c.execute("SELECT max_usd, created_at, updated_at FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    return {"cost_usd": float(r[3] or 0.0) if r else 0.0, "llm_calls": int(r[0] or 0) if r else 0,
            "wall_ms": int(r[4] or 0) if r else 0, "max_usd": float(j[0])}


# ---------------------------------------------------------------------------------------------------------------------
# Feature 67: honest usage / cost reporting. A cost is MEASURED only when tokens, a priced model and a pricing version
# are all recorded for a live run. Anything else says why it is not, and never collapses to a $0.00 "measured" figure.
# ---------------------------------------------------------------------------------------------------------------------
COST_STATUSES = ("MEASURED", "ESTIMATE", "UNAVAILABLE", "INCONCLUSIVE")


def _rows(c: Any, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = c.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def _json_obj(v: Any) -> dict[str, Any]:
    try:
        d = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _classify_usage(u: dict[str, Any], default_pricing_version: str | None) -> tuple[str, str | None, str | None]:
    """(status, reason, pricing_version) for one usage record (an LLM span or a specialist ``specialist_usage``)."""
    pv = u.get("pricing_version") or None
    basis = str(u.get("cost_basis") or "")
    if u.get("replay") or u.get("replayed") or u.get("cache_hit") or basis.upper().startswith("REPLAY"):
        return "INCONCLUSIVE", "replay/offline run: not a live run, so any cost is not a measurement", pv
    if u.get("cost_unavailable"):
        return "UNAVAILABLE", "model has no entry in the pricing table", pv
    if not (u.get("input_tokens") or u.get("output_tokens") or u.get("cache_read_tokens") or u.get("cache_write_tokens")):
        return "UNAVAILABLE", "no token usage was recorded for this call", pv
    pv = pv or default_pricing_version
    if not pv:
        return "UNAVAILABLE", "no pricing table version recorded for this call", None
    if u.get("cost_usd") is None:
        return "UNAVAILABLE", "no cost recorded for this call", pv
    if basis.upper().startswith("SUBSCRIPTION"):
        return "ESTIMATE", "subscription CLI: tokens measured, cost imputed at list API price (never billed)", pv
    return "MEASURED", None, pv


def cost_report(c: Any, job_id: str, *, pricing: Pricing | None = None) -> dict[str, Any]:
    """Per-model and job-total cost status for one job, read from ``telemetry_spans``.

    LLM spans carry their own tokens/cost; specialist MCP spans carry ``attrs.specialist_usage``. ``cost_usd`` is ``None``
    (not 0.0) whenever the status is UNAVAILABLE or INCONCLUSIVE; ``priced_subset_usd`` is the sum of the calls that did
    have a priced, live figure.
    """
    default_pv = pricing.version if pricing else None
    calls: list[dict[str, Any]] = []
    total_runs = 0
    for s in _rows(c, "SELECT span_id,span_kind,name,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,"
                      "cost_usd,attrs FROM telemetry_spans WHERE trace_id=? ORDER BY started_at, span_id", (job_id,)):
        a = _json_obj(s["attrs"])
        if s["span_kind"] == "LLM":
            u = {"input_tokens": s["input_tokens"], "output_tokens": s["output_tokens"],
                 "cache_read_tokens": s["cache_read_tokens"], "cache_write_tokens": s["cache_write_tokens"],
                 "cost_usd": s["cost_usd"], **a}
            models = [s["model"] or "unknown"]
        elif isinstance(a.get("specialist_usage"), dict) and a["specialist_usage"].get("llm_calls"):
            u = dict(a["specialist_usage"])
            u.setdefault("replay", a.get("replay") or a.get("replayed"))
            models = u.get("models") or ["unknown"]
        else:
            continue
        runs = int(u.get("llm_calls") or 1)
        total_runs += runs
        replay = u.get("replay") or u.get("replayed") or u.get("basis") == "replay"
        breakdown = u.get("recorded_by_model" if replay else "by_model")
        if breakdown:
            for m, tokens in breakdown.items():
                per = {**u, **(dict.fromkeys(tokens, 0) if replay else tokens)}
                if not replay:
                    rates = (u.get("price_rates_by_model") or {}).get(m)
                    if rates is None and pricing is not None:
                        rates = pricing.rates(m, provider=u.get("provider"))
                    per["cost_unavailable"] = rates is None
                    per["cost_usd"] = (sum(cost_by_type(rates, **tokens).values()) if rates is not None else None)
                calls.append({"model": m, "runs": runs, "usage": per})
        else:
            for m in models:
                calls.append({"model": m, "runs": runs if len(models) == 1 else 1, "usage": u})
    groups: dict[str, dict[str, Any]] = {}
    for call in calls:
        u = call["usage"]
        st, reason, pv = _classify_usage(u, default_pv)
        g = groups.setdefault(call["model"], {"runs": 0, "input_tokens": 0, "output_tokens": 0, "statuses": set(),
                                              "reasons": set(), "pricing_versions": set(), "priced": 0.0})
        g["runs"] += call["runs"]
        g["input_tokens"] += int(u.get("input_tokens") or 0)
        g["output_tokens"] += int(u.get("output_tokens") or 0)
        g["statuses"].add(st)
        if reason:
            g["reasons"].add(reason)
        if pv:
            g["pricing_versions"].add(pv)
        if st in ("MEASURED", "ESTIMATE"):
            g["priced"] += float(u.get("cost_usd") or 0.0)

    def combine(statuses: set[str]) -> str:
        for st in ("INCONCLUSIVE", "UNAVAILABLE", "ESTIMATE"):
            if st in statuses:
                return st
        return "MEASURED"

    models = []
    for name, g in sorted(groups.items()):
        st = combine(g["statuses"])
        models.append({"model": name, "runs": g["runs"], "input_tokens": g["input_tokens"],
                       "output_tokens": g["output_tokens"], "status": st,
                       "cost_usd": round(g["priced"], 8) if st in ("MEASURED", "ESTIMATE") else None,
                       "priced_subset_usd": round(g["priced"], 8), "pricing_versions": sorted(g["pricing_versions"]),
                       "reason": "; ".join(sorted(g["reasons"])) or None})
    if not models:
        total = {"status": "UNAVAILABLE", "cost_usd": None, "priced_subset_usd": 0.0, "runs": 0,
                 "reason": "no LLM usage recorded for this job", "pricing_versions": [default_pv] if default_pv else []}
    else:
        st = combine({m["status"] for m in models})
        priced = round(sum(m["priced_subset_usd"] for m in models), 8)
        total = {"status": st, "cost_usd": priced if st in ("MEASURED", "ESTIMATE") else None, "priced_subset_usd": priced,
                 "runs": total_runs,
                 "reason": "; ".join(sorted({m["reason"] for m in models if m["reason"]})) or None,
                 "pricing_versions": sorted({v for m in models for v in m["pricing_versions"]})}
    return {"job_id": job_id, "statuses": list(COST_STATUSES), "models": models, "total": total}


# ---------------------------------------------------------------------------------------------------------------------
# Feature 66: one correlation view per job. trace_id == job_id; each ledgered effect is joined to the node it came from,
# the specialist calls (span_id == specialist_call_id) and spans on that node and its approval node, the approval ticket,
# the single-use receipt that released it, and the provider effect id (the ledger ``external_ref``). ``correlation_id`` is
# the ledger idempotency key: the one value every layer of an effect already shares.
# ---------------------------------------------------------------------------------------------------------------------
def _trace_bundle(c: Any, job_id: str) -> dict[str, Any]:
    if not _rows(c, "SELECT 1 AS x FROM jobs WHERE job_id=?", (job_id,)):
        raise KeyError(f"job {job_id} not found")
    events = _rows(c, "SELECT seq,event_type,node_id,actor,causation_seq,payload,created_at FROM event_log WHERE job_id=?"
                      " ORDER BY seq", (job_id,))
    spans = _rows(c, "SELECT span_id,parent_span_id,node_id,span_kind,name,status,started_at FROM telemetry_spans"
                     " WHERE trace_id=? ORDER BY started_at, span_id", (job_id,))
    tickets = {t["hitl_id"]: t for t in _rows(
        c, "SELECT hitl_id,node_id,status,title,resolved_by,resolved_at FROM hitl_requests WHERE job_id=?", (job_id,))}
    receipts = _rows(c, "SELECT receipt_id,hitl_id,approval_node_id,effect_node_id,approver,status,consumed_idem_key,minted_at,"
                        "consumed_at FROM dispatch_receipts WHERE job_id=? ORDER BY minted_at, receipt_id", (job_id,))
    by_key = {r["consumed_idem_key"]: r for r in receipts if r["consumed_idem_key"]}
    ledger = _rows(c, "SELECT idem_key,node_id,connector,action,mode,status,external_ref,committed_at FROM idempotency_ledger"
                      " WHERE job_id=? ORDER BY prepared_at, idem_key", (job_id,))
    started = {_json_obj(e["payload"]).get("span_id"): e["seq"] for e in events if e["event_type"] == "MCP_CALL_STARTED"}
    chains = []
    for eff in ledger:
        rc = by_key.get(eff["idem_key"])
        nodes = {eff["node_id"]} | ({rc["approval_node_id"]} if rc else set())
        node_spans = [s for s in spans if s["node_id"] in nodes]
        calls = [{"specialist_call_id": s["span_id"], "node_id": s["node_id"], "name": s["name"], "status": s["status"],
                  "started_seq": started.get(s["span_id"])} for s in node_spans if s["span_kind"] == "MCP_CALL"]
        tk = tickets.get(rc["hitl_id"]) if rc else None
        evs = [e["seq"] for e in events if e["node_id"] in nodes]
        chain: dict[str, Any] = {
            "correlation_id": eff["idem_key"], "trace_id": job_id, "job_id": job_id, "node_id": eff["node_id"],
            "approval_node_id": rc["approval_node_id"] if rc else None,
            "approval_ticket_id": tk["hitl_id"] if tk else None,
            "approval_receipt_id": rc["receipt_id"] if rc else None,
            "provider_effect_id": eff["external_ref"], "effect": dict(eff), "approval": tk, "receipt": rc,
            "node_span_ids": [s["span_id"] for s in node_spans if s["span_kind"] == "NODE"],
            "specialist_calls": calls, "event_seqs": evs}
        if eff["status"] == "COMMITTED":
            need = (("receipt", rc), ("approval_ticket", tk), ("provider_effect_id", eff["external_ref"]), ("node_events", evs))
            chain["missing"] = [k for k, v in need if not v]
            chain["complete"] = not chain["missing"]
        chains.append(chain)
    committed = [x for x in chains if x["effect"]["status"] == "COMMITTED"]
    return {"trace_id": job_id, "job_id": job_id, "correlation_key": "idempotency_ledger.idem_key",
            "counts": {"events": len(events), "spans": len(spans), "tickets": len(tickets), "receipts": len(receipts),
                       "effects": len(ledger), "committed_effects": len(committed),
                       "incomplete_committed_effects": sum(not x["complete"] for x in committed)},
            "events": [{k: e[k] for k in ("seq", "event_type", "node_id", "actor", "causation_seq")} for e in events],
            "spans": spans, "tickets": list(tickets.values()), "receipts": receipts, "chains": chains}


def build_trace_bundle(store: Any, job_id: str) -> dict[str, Any]:
    """Synchronous bundle from a sqlite3 connection (or a path to harness.db, opened read-only). For a live
    ``HarnessStore`` use :func:`build_trace_bundle_async`, which runs on the store's owner thread."""
    if isinstance(store, str | Path):
        c = sqlite3.connect(f"file:{Path(store).resolve().as_posix()}?mode=ro", uri=True)
        try:
            return _trace_bundle(c, job_id)
        finally:
            c.close()
    return _trace_bundle(store, job_id)


async def build_trace_bundle_async(store: Any, job_id: str) -> dict[str, Any]:
    return await store.read(lambda c: _trace_bundle(c, job_id))
