"""ESTIMATE (not measured) of $/run and latency for the flagship job.

Every number below is an ASSUMPTION about token counts and output speed. The product
replaces this with measured values from telemetry_spans (v_job_economics) after the
first real runs; the pitch deck must show the MEASURED table, with this estimate only
as the pre-build budget. Run: python tools/estimate_cost.py

Pricing: Anthropic first-party list prices as cached in the claude-api skill (2026-11-03):
  claude-opus-5-5   $4.00 in / $20.00 out / $0.20 cache read   per MTok
  claude-sonnet-5-5 $2.00 in / $10.00 out / $0.10 cache read
  claude-haiku-5-5  $0.10 in / $0.50 out (prompts <=100K tokens; $0.50/$2.50 above)
  cache write = 1.25x input (5-minute TTL). Haiku cache-read price ASSUMED 0.1x input.
Thinking tokens are billed as output and are folded into the out_tok assumptions.
"""
from __future__ import annotations

PRICE = {  # $/MTok: input, output, cache_read
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
TOK_PER_S = {"claude-opus-5-5": 55, "claude-sonnet-5-5": 75, "claude-haiku-5-5": 140}  # ASSUMED output speed
TTFT_S = {"claude-opus-5-5": 2.5, "claude-sonnet-5-5": 1.5, "claude-haiku-5-5": 0.6}    # ASSUMED

# (node, model, calls, uncached_in, cached_in, out_tok, on_critical_path)
NODES = [
    ("goal_parse -> GoalSpec",               "claude-sonnet-5-5", 1,  2500,     0,  800, True),
    ("plan_compile (template + catalog)",    "claude-opus-5-5",   1,  4000,  9000, 3500, True),
    ("replan after Rev B (diff only)",       "claude-opus-5-5",   1,  2500,  9000, 1200, True),
    ("inbound email triage/routing",         "claude-haiku-5-5", 12,  2200,     0,  250, False),
    ("spec requirement extraction",          "claude-sonnet-5-5", 1, 28000,     0, 4000, False),
    ("quote extraction (V-A,V-B,V-B RevB,V-C,V-X)", "claude-sonnet-5-5", 5, 22000, 3000, 3200, False),
    ("scope/exclusion ambiguity resolver",   "claude-sonnet-5-5", 3,  4000,  3000,  600, False),
    ("entity resolution leftovers",          "claude-haiku-5-5",  2,  3000,     0,  300, False),
    ("compliance judgement (free-text params)", "claude-sonnet-5-5", 4, 6000, 3000, 1000, False),
    ("clarification email drafts",           "claude-sonnet-5-5", 3,  2500,  3000,  500, False),
    ("HITL ticket text",                     "claude-haiku-5-5",  5,  3000,     0,  400, False),
    ("schedule mitigation narrative",        "claude-haiku-5-5",  1,  3000,     0,  500, False),
    ("recommendation memo + award packet",   "claude-opus-5-5",   2, 14000,  9000, 3500, True),
    ("PO draft field mapping",               "claude-haiku-5-5",  1,  3000,     0,  600, True),
]
CACHE_WRITES = {"claude-opus-5-5": 9000, "claude-sonnet-5-5": 3000}  # one write per model per run (system+tool catalog prefix)


def cost(model, calls, unc, cached, out):
    pi, po, pc = PRICE[model]
    return calls * (unc * pi + cached * pc + out * po) / 1e6


def main():
    rows, total, crit_s, serial_s = [], 0.0, 0.0, 0.0
    for name, model, calls, unc, cached, out, crit in NODES:
        c = cost(model, calls, unc, cached, out)
        lat = TTFT_S[model] + out / TOK_PER_S[model]
        total += c
        serial_s += calls * lat
        if crit:
            crit_s += lat * (calls if "award" in name else 1)
        rows.append((name, model.replace("claude-", ""), calls, c, lat))
    cw = sum(tok * PRICE[m][0] * 1.25 / 1e6 for m, tok in CACHE_WRITES.items())
    total += cw
    print(f"{'node':48} {'model':11} {'calls':>5} {'$':>8} {'s/call':>7}")
    for name, m, calls, c, lat in rows:
        print(f"{name:48} {m:11} {calls:5d} {c:8.4f} {lat:7.1f}")
    print(f"{'cache writes (1.25x, 5-min TTL)':48} {'':11} {'':5} {cw:8.4f}")
    print(f"ESTIMATED LLM cost per flagship run: ${total:.2f}")
    print(f"ESTIMATED active compute if fully serial: {serial_s/60:.1f} min; critical-path LLM time with fan-out: {crit_s/60:.1f} min")
    print("Wall-clock of the JOB is dominated by simulated vendor/human wait (days), not compute.")
    all_opus = sum(cost("claude-opus-5-5", calls, unc, cached, out) for _, _, calls, unc, cached, out, _ in NODES)
    print(f"Counterfactual: same tokens all on Opus 5.5: ${all_opus:.2f}  (routing saves {100*(1-total/all_opus):.0f}%)")


if __name__ == "__main__":
    main()
