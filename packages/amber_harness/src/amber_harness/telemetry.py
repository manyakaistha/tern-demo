"""Telemetry span recorder (OTel-shaped rows in telemetry_spans; trace_id = job_id).

Wall-clock ms comes from ``time.perf_counter``; USD cost is computed deterministically from
``config/pricing.yaml`` (never estimated by an LLM). LLM spans also roll up into
``jobs.spent_usd`` / ``jobs.llm_calls`` (budget guard input) and the ``v_job_economics`` view.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from amber_harness.clock import iso
from amber_harness.ids import span_id


@dataclass
class Pricing:
    version: str
    models: dict[str, dict[str, float]]
    cache_write_multiplier: float = 1.25

    @classmethod
    def load(cls, path: str | Path) -> Pricing:
        d = yaml.safe_load(Path(path).read_text())
        return cls(d["pricing_version"], d["models"], float(d.get("cache_write_multiplier", 1.25)))

    def cost(self, model: str, *, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0,
             cache_write_tokens: int = 0) -> float:
        if model not in self.models:
            raise KeyError(f"no price for model {model!r} in pricing {self.version}")
        p = self.models[model]
        usd = (input_tokens * p["input"] + output_tokens * p["output"] + cache_read_tokens * p["cache_read"]
               + cache_write_tokens * p["input"] * self.cache_write_multiplier) / 1_000_000
        return round(usd, 8)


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
                      cache_read_tokens: int = 0, cache_write_tokens: int = 0, effort: str | None = None) -> float:
        c = pricing.cost(model, input_tokens=input_tokens, output_tokens=output_tokens,
                         cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens)
        self.model, self.effort = model, effort
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_read_tokens += cache_read_tokens
        self.cache_write_tokens += cache_write_tokens
        self.cost_usd = round(self.cost_usd + c, 8)
        self.attrs["pricing_version"] = pricing.version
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
        if not usage.calls or not usage.models:
            return
        sp = Span(span_id(), trace_id, "LLM", name, None, None, iso(datetime.now(UTC)), model=usage.models[0])
        sp.input_tokens = usage.input_tokens
        sp.output_tokens = usage.output_tokens
        sp.cache_read_tokens = usage.cache_read_tokens
        sp.cache_write_tokens = usage.cache_write_tokens
        if self.pricing and sp.model in self.pricing.models:
            sp.cost_usd = self.pricing.cost(
                sp.model, input_tokens=sp.input_tokens, output_tokens=sp.output_tokens,
                cache_read_tokens=sp.cache_read_tokens, cache_write_tokens=sp.cache_write_tokens,
            )
            sp.attrs["pricing_version"] = self.pricing.version
        else:
            sp.attrs["cost_unavailable"] = True
        if getattr(usage, "subscription", False):
            # Subscription CLI provider: tokens are measured, cost is imputed at list price (never billed).
            sp.attrs["cost_basis"] = "SUBSCRIPTION (imputed at list API price)"
        await self.store.tx(lambda c: self._write(c, sp, duration_ms))

    @staticmethod
    def _write(c: Any, sp: Span, duration_ms: int) -> None:
        c.execute(
            "INSERT INTO telemetry_spans(span_id,trace_id,parent_span_id,node_id,span_kind,name,model,effort,input_tokens,"
            "cache_write_tokens,cache_read_tokens,output_tokens,cost_usd,started_at,ended_at,duration_ms,status,attrs)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sp.span_id, sp.trace_id, sp.parent_span_id, sp.node_id, sp.kind, sp.name, sp.model, sp.effort,
             sp.input_tokens, sp.cache_write_tokens, sp.cache_read_tokens, sp.output_tokens, sp.cost_usd,
             sp.started_at, iso(datetime.now(UTC)), duration_ms, sp.status, json.dumps(sp.attrs, default=str)))
        if sp.kind == "LLM":
            c.execute("UPDATE jobs SET spent_usd=spent_usd+?, llm_calls=llm_calls+1 WHERE job_id=?",
                      (sp.cost_usd, sp.trace_id))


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
    for s in _rows(c, "SELECT span_id,span_kind,name,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,"
                      "cost_usd,attrs FROM telemetry_spans WHERE trace_id=? ORDER BY started_at, span_id", (job_id,)):
        a = _json_obj(s["attrs"])
        if s["span_kind"] == "LLM":
            u = {"input_tokens": s["input_tokens"], "output_tokens": s["output_tokens"],
                 "cache_read_tokens": s["cache_read_tokens"], "cache_write_tokens": s["cache_write_tokens"],
                 "cost_usd": s["cost_usd"], "cost_unavailable": a.get("cost_unavailable"),
                 "pricing_version": a.get("pricing_version"), "cost_basis": a.get("cost_basis"),
                 "replay": a.get("replay") or a.get("replayed"), "cache_hit": a.get("cache_hit")}
            calls.append({"model": s["model"] or "unknown", "runs": 1, "usage": u})
        elif isinstance(a.get("specialist_usage"), dict) and a["specialist_usage"].get("llm_calls"):
            u = dict(a["specialist_usage"])
            u.setdefault("replay", a.get("replay") or a.get("replayed"))
            models = u.get("models") or ["unknown"]
            for m in models:
                calls.append({"model": m, "runs": int(u["llm_calls"]) if len(models) == 1 else 1, "usage": u})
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
                 "runs": sum(m["runs"] for m in models),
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
