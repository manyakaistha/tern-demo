"""Regenerate fixtures/usage_api/*.json (contract: docs/production/USAGE_API.md). Usage: python fixtures/usage_api/generate.py fixtures/usage_api"""
import json, random, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
out = Path(sys.argv[1])
PRICES = {
    "claude-sonnet-5-5": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75, "source": "file", "source_note": "vendor price page, 2026-11-03"},
    "gpt-5.5-codex": {"input": 1.25, "output": 10.0, "cache_read": 0.125, "cache_write": None, "source": "file", "source_note": "vendor price page, 2026-11-01"},
    "claude-haiku-5-5": {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25, "source": "override", "source_note": "negotiated rate, set 2026-12-01"},
    "gpt-5.5-mini": {"input": 0.25, "output": 2.0, "cache_read": 0.025, "cache_write": None, "source": "file", "source_note": "vendor price page, 2026-11-01"},
}
MAPPINGS = {"sonnet-latest": "claude-sonnet-5-5"}
MODELS = [  # model, provider, basis, scale
    ("claude-sonnet-5-5", "claude_code", "imputed", 1.0),
    ("gpt-5.5-codex", "codex_cli", "imputed", 0.8),
    ("claude-haiku-5-5", "anthropic", "billed", 0.5),
    ("gpt-5.5-mini", "openai", "billed", 0.3),
    ("llama-4-scout", "groq", "unpriced", 0.35),
    ("claude-sonnet-5-5", "replay", "replay", 0.2),
]
TOK = ["input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "total_tokens"]
USD = ["cost_usd", "billed_usd", "imputed_usd", "reported_usd", "cache_savings_usd"]
def zero():
    return {"calls": 0, **{k: 0 for k in TOK}, **{k: 0.0 for k in USD}, "cost_by_type": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0},
            "cache_hit_rate": 0.0, "replay_calls": 0, "unpriced_calls": 0, "error_calls": 0}
def add(a, b):
    for k in ["calls", "replay_calls", "unpriced_calls", "error_calls", *TOK, *USD]: a[k] += b[k]
    for k in a["cost_by_type"]: a["cost_by_type"][k] += b["cost_by_type"][k]
def finish(a):
    for k in USD: a[k] = round(a[k], 6)
    for k in a["cost_by_type"]: a["cost_by_type"][k] = round(a["cost_by_type"][k], 6)
    denom = a["input_tokens"] + a["cache_read_tokens"] + a["cache_write_tokens"]
    a["cache_hit_rate"] = round(a["cache_read_tokens"] / denom, 4) if denom else 0.0
    return a
def record(rng, model, provider, basis, scale, size):
    calls = max(1, int(rng.randint(2, 14) * scale * size))
    r = zero(); r["calls"] = calls
    if basis == "replay":
        r["replay_calls"] = calls; return r
    r["input_tokens"] = int(calls * rng.randint(1500, 5000))
    r["cache_read_tokens"] = int(calls * rng.randint(8000, 40000))
    r["cache_write_tokens"] = int(calls * rng.randint(500, 3000)) if model not in ("gpt-5.5-codex", "gpt-5.5-mini") else 0
    r["output_tokens"] = int(calls * rng.randint(400, 2500))
    r["reasoning_tokens"] = int(r["output_tokens"] * 0.3) if provider in ("codex_cli", "openai") else 0
    r["total_tokens"] = r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"] + r["output_tokens"]
    r["error_calls"] = 1 if rng.random() < 0.05 else 0
    if basis == "unpriced":
        r["unpriced_calls"] = calls; return r
    p = PRICES[model]; cw = p["cache_write"] if p["cache_write"] is not None else p["input"]
    cbt = {"input": r["input_tokens"] * p["input"] / 1e6, "cache_read": r["cache_read_tokens"] * p["cache_read"] / 1e6,
           "cache_write": r["cache_write_tokens"] * cw / 1e6, "output": r["output_tokens"] * p["output"] / 1e6}
    r["cost_by_type"] = cbt; cost = sum(cbt.values()); r["cost_usd"] = cost
    r["billed_usd" if basis == "billed" else "imputed_usd"] = cost
    if basis == "billed": r["reported_usd"] = cost * 1.004
    r["cache_savings_usd"] = r["cache_read_tokens"] * (p["input"] - p["cache_read"]) / 1e6
    return r
def build(bucket, end, n, seed):
    rng = random.Random(seed); size = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    start = end - n * size; totals = zero(); by_model = {}; by_provider = {}; series = {}
    for i in range(n):
        t = start + i * size
        busy = 0.15 if bucket == "hour" and (t.hour < 7 or t.hour > 21) else 1.0
        for model, provider, basis, scale in MODELS:
            if rng.random() < (0.25 if bucket == "day" else 0.35): continue  # sparse series
            rec = record(rng, model, provider, basis, scale, busy * (1 if bucket == "hour" else 6))
            add(totals, rec)
            add(by_model.setdefault((model, provider), {"model": model, "provider": provider, "basis": basis, "priced": basis not in ("unpriced",), **zero()}), rec)
            add(by_provider.setdefault(provider, {"provider": provider, **zero()}), rec)
            s = series.setdefault((t, provider), {"bucket_start": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "provider": provider, "cost_usd": 0.0, "total_tokens": 0, "calls": 0})
            s["cost_usd"] += rec["cost_usd"]; s["total_tokens"] += rec["total_tokens"]; s["calls"] += rec["calls"]
    for s in series.values(): s["cost_usd"] = round(s["cost_usd"], 6)
    um = [m for m in by_model.values() if m["basis"] == "unpriced"]
    jobs = [("job_01JPROC7Q2", "Procure door hardware package, Level 3", "tower-b"), ("job_01JSUBM4K8", "Chase late submittals for curtain wall", "tower-b"),
            ("job_01JPROC9X1", "Procure rebar for podium slab", "harbour-yard")]
    weights = [0.55, 0.3, 0.15]
    return {"window": {"from": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "bucket": bucket},
            "pricing_version": "anthropic-2026-11-03+overrides-3", "totals": finish(totals),
            "by_provider": [finish(v) for v in by_provider.values()], "by_model": [finish(v) for v in by_model.values()],
            "series": sorted(series.values(), key=lambda s: (s["bucket_start"], s["provider"])),
            "by_job": [{"job_id": j, "title": t, "project": p, "cost_usd": round(totals["cost_usd"] * w, 6), "total_tokens": int(totals["total_tokens"] * w), "calls": int(totals["calls"] * w)} for (j, t, p), w in zip(jobs, weights)],
            "unpriced": [{"model": m["model"], "provider": m["provider"], "calls": m["calls"], "total_tokens": m["total_tokens"]} for m in um]}
day = build("day", datetime(2026, 12, 9, tzinfo=timezone.utc), 30, 7)
hour = build("hour", datetime(2026, 12, 8, 14, tzinfo=timezone.utc), 24, 11)
empty = {"window": {"from": "2026-11-09T00:00:00Z", "to": "2026-12-09T00:00:00Z", "bucket": "day"}, "pricing_version": "anthropic-2026-11-03+overrides-3",
         "totals": finish(zero()), "by_provider": [], "by_model": [], "series": [], "by_job": [], "unpriced": []}
for name, doc in [("usage_day.json", day), ("usage_hour.json", hour), ("usage_empty.json", empty),
                  ("prices.json", {"pricing_version": "anthropic-2026-11-03+overrides-3", "models": PRICES, "mappings": MAPPINGS})]:
    (out / name).write_text(json.dumps(doc, indent=1) + "\n")
print("cost day", day["totals"]["cost_usd"], "hour", hour["totals"]["cost_usd"], "tokens day", day["totals"]["total_tokens"])
