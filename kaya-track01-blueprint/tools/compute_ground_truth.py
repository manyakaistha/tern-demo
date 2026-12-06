"""Derive every expected number of the flagship scenario from fixtures/scenario_alpha.json.

Run:  python tools/compute_ground_truth.py            -> writes fixtures/ground_truth.json
      python tools/compute_ground_truth.py --check    -> recomputes and diffs against the file

This is the oracle the eval suite grades the agent against. It is deliberately
plain Python + numpy (no LLM) so judges and teammates can audit it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "fixtures" / "scenario_alpha.json"
OUT = ROOT / "fixtures" / "ground_truth.json"


def d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def weeks_to_date(start: dt.date, weeks: float) -> dt.date:
    return start + dt.timedelta(days=round(weeks * 7))


def level(vendor: dict, allowances: dict, scope_items: list[str], quote: dict) -> dict:
    line_sum = sum(li["amount"] for li in quote["line_items"])
    adders = {}
    for item in scope_items:
        st = quote["scope"][item]["status"]
        if st == "EXCLUDED" or st == "MISSING":
            adders[item] = allowances[item]
    leveled = line_sum + sum(adders.values())
    return {
        "vendor_id": vendor["vendor_id"],
        "rev": quote.get("rev", "A"),
        "line_item_sum": line_sum,
        "printed_total": quote["printed_total"],
        "arithmetic_discrepancy": line_sum - quote["printed_total"],
        "adders": adders,
        "adder_total": sum(adders.values()),
        "leveled_total": leveled,
        "scope_status": {k: quote["scope"][k]["status"] for k in scope_items},
    }


def compliance(reqs: list[dict], tech: dict) -> list[dict]:
    findings = []
    for r in reqs:
        offered = tech.get(r["param"])
        if r.get("op") == ">=":
            ok = isinstance(offered, (int, float)) and offered >= r["required"]
        else:
            ok = offered == r["required"]
        if not ok:
            findings.append({
                "req_id": r["req_id"], "clause": r["clause"], "param": r["param"],
                "required": r["required"], "offered": offered,
                "severity": "CRITICAL_NON_COMPLIANCE" if r["critical"] else "MINOR_CLARIFICATION",
            })
    return findings


def tri(rng, lmh, n):
    lo, mode, hi = lmh
    return rng.triangular(lo, mode, hi, n)


def schedule_mc(sc: dict, vendor: dict, lead: dict, rng) -> dict:
    p, m = sc["project"], sc["schedule_model"]
    n = m["n_samples"]
    start = d(p["planned_award_date"])
    need = d(p["required_on_site_date"])
    need_w = (need - start).days / 7.0

    prep = tri(rng, m["vendor_submittal_prep"], n)
    resub = (rng.random(n) < m["resubmittal_probability"]) * tri(rng, m["resubmittal_cycle"], n)
    approval_w = prep + m["ae_review_weeks"] + resub
    transit = tri(rng, m["transit"], n)

    if lead["basis"] == "ARO_AFTER_APPROVED_SUBMITTALS":
        lo, hi = lead["lo_weeks"], lead["hi_weeks"]
        tail = 2 * vendor["history"]["mean_slip_weeks"]
        mfg = tri(rng, (lo, (lo + hi) / 2, hi + tail), n)
        arrive_w = approval_w + mfg + transit
    elif lead["basis"] == "FIXED_SHIP_DATE_CONDITIONAL":
        ship_w = (d(lead["ship_date"]) - start).days / 7.0
        deadline_w = (d(lead["approval_deadline"]) - start).days / 7.0
        day_for_day = np.maximum(0.0, approval_w - deadline_w)
        slip = tri(rng, m["fixed_ship_slip"], n)
        arrive_w = ship_w + day_for_day + slip + transit
    else:
        raise ValueError(lead["basis"])

    pct = {k: float(np.percentile(arrive_w, q)) for k, q in (("P50", 50), ("P80", 80), ("P95", 95))}
    return {
        "vendor_id": vendor["vendor_id"],
        "lead_basis": lead["basis"],
        "weeks_from_award": {k: round(v, 2) for k, v in pct.items()},
        "dates": {k: weeks_to_date(start, v).isoformat() for k, v in pct.items()},
        "p_on_time": round(float(np.mean(arrive_w <= need_w)), 4),
        "p80_meets_need_date": bool(pct["P80"] <= need_w),
        "float_at_p80_days": round((need_w - pct["P80"]) * 7),
    }


def _reach(adj: dict[str, set[str]], start: set[str]) -> set[str]:
    seen, stack = set(), list(start)
    while stack:
        n = stack.pop()
        for m in adj.get(n, ()):
            if m not in seen:
                seen.add(m)
                stack.append(m)
    return seen


def invalidation(pg: dict) -> dict:
    """Expected engine behaviour when an artifact is superseded (spec: blueprint section 4.1).
    seeds    = nodes that read the changed artifact
    causal   = the request node the revision replies to + its waits + the HITL decision that authorised it: SATISFIED, not re-run
    affected = (seeds + descendants) - causal ; SUCCEEDED/WAITING -> STALE (HITL waits -> SUPERSEDED), PENDING stay PENDING
    """
    down, up, nodes = {}, {}, set()
    for a, b in pg["edges"]:
        down.setdefault(a, set()).add(b)
        up.setdefault(b, set()).add(a)
        nodes |= {a, b}
    seeds = {f"parse:{pg['rev_b_reads_change'].split(':', 1)[1]}"}
    reply_to = pg["rev_b_in_reply_to_node"]
    desc = _reach(down, seeds)
    # Only the request itself, its waits, and the HITL decision that authorised it are "causal".
    # Analysis nodes upstream of the request (compliance, reconcile) MUST re-run on the new revision.
    causal = {reply_to} | _reach(down, {reply_to}) | {n for n in up.get(reply_to, ()) if n.startswith("hitl_")}
    affected = (seeds | desc) - causal
    st = pg["status_when_rev_b_lands"]
    status = {n: st.get(n, st["_default"]) for n in nodes}
    side_effecting = {n for n in nodes if n.split(":")[0] in {"rfq_send", "reminder", "clarify", "po_draft", "notify"}}
    committed_hit = sorted(n for n in affected if n in side_effecting and status[n] == "SUCCEEDED")
    assert not committed_hit, f"flagship must not invalidate committed side effects: {committed_hit}"
    rerun = sorted(n for n in affected if status[n] in ("SUCCEEDED", "WAITING"))
    return {
        "seeds": sorted(seeds),
        "rerun_nodes": rerun,
        "superseded_hitl_nodes": sorted(n for n in rerun if n.startswith("hitl_")),
        "pending_downstream_nodes": sorted(n for n in affected if status[n] == "PENDING"),
        "satisfied_causal_nodes": sorted(causal),
        "untouched_nodes": sorted(nodes - affected - causal),
        "committed_side_effects_invalidated": committed_hit,
    }


def compute() -> dict:
    sc = json.loads(SCENARIO.read_text())
    p = sc["project"]
    allow, items = sc["leveling_allowances"], sc["scope_items"]
    vendors = {v["vendor_id"]: v for v in sc["vendors"]}
    bidders = [v for v in sc["vendors"] if v.get("prequalified") and v.get("quote", {}).get("rev") not in (None, "NO_BID")]

    # ---- Phase 1: initial leveling (Rev A quotes) ----
    lev_a = {v["vendor_id"]: level(v, allow, items, v["quote"]) for v in bidders}
    comp_a = {v["vendor_id"]: compliance(sc["spec_requirements"], v["quote"]["tech"]) for v in bidders}

    # ---- Phase 2: V-B Rev B supersedes Rev A ----
    vb = vendors["V-B"]
    rb = vb["rev_b"]
    q_b = json.loads(json.dumps(vb["quote"]))
    q_b["rev"] = "B"
    q_b["line_items"][0]["amount"] += rb["line_1_adder"]
    q_b["printed_total"] = rb["printed_total"]
    q_b["tech"].update(rb["tech_overrides"])
    q_b["lead_time"] = rb["lead_time"]
    lev_b = dict(lev_a)
    lev_b["V-B"] = level(vb, allow, items, q_b)
    comp_b = dict(comp_a)
    comp_b["V-B"] = compliance(sc["spec_requirements"], q_b["tech"])
    assert lev_b["V-B"]["line_item_sum"] == rb["printed_total"], "Rev B printed total must reconcile"

    def ranking(lev, comp):
        return [vid for vid, _ in sorted(lev.items(), key=lambda kv: kv[1]["leveled_total"])]

    def eligible(comp):
        return {vid for vid, f in comp.items() if not any(x["severity"] == "CRITICAL_NON_COMPLIANCE" for x in f)}

    # ---- Schedule risk (one RNG stream per vendor => reproducible & order-independent) ----
    seed = sc["schedule_model"]["seed"]
    leads_final = {"V-A": vendors["V-A"]["quote"]["lead_time"], "V-B": rb["lead_time"], "V-C": vendors["V-C"]["quote"]["lead_time"]}
    sched = {}
    for i, vid in enumerate(sorted(leads_final)):
        rng = np.random.default_rng([seed, i])
        sched[vid] = schedule_mc(sc, vendors[vid], leads_final[vid], rng)

    # ---- Recommendation rule (deterministic; the LLM only writes the narrative) ----
    # cheapest leveled bid that is (a) prequalified, (b) no CRITICAL findings, (c) P80 <= need date, (d) <= budget cap
    cap = p["budget_cap_usd"]

    def recommend(lev, comp, sch):
        cands = [vid for vid in ranking(lev, comp)
                 if vid in eligible(comp) and sch[vid]["p80_meets_need_date"] and lev[vid]["leveled_total"] <= cap]
        return cands[0] if cands else None

    # Before Rev B, V-B's schedule is computed on its Rev A lead time (it is ineligible anyway: R-02 CRITICAL).
    sched_a = dict(sched)
    sched_a["V-B"] = schedule_mc(sc, vb, vb["quote"]["lead_time"], np.random.default_rng([seed, 1]))
    provisional = recommend(lev_a, comp_a, sched_a)
    rec = recommend(lev_b, comp_b, sched)
    cheapest = ranking(lev_b, comp_b)[0]
    assert provisional != rec, "fixture must force a recommendation flip on Rev B"

    # ---- Selective invalidation when Rev B lands: DERIVED from the plan graph ----
    inv = invalidation(sc["plan_graph"])

    # ---- Side-effect invariants: DERIVED from vendor responses / events ----
    rem_day = p["reminder_sim_day"]
    reminders = {v["vendor_id"]: 1 for v in sc["vendors"]
                 if v.get("prequalified") and v.get("quote", {}).get("arrives_sim_day", 0) > rem_day}
    clar = {"V-A": int(lev_a["V-A"]["arithmetic_discrepancy"] != 0),
            "V-B": int(bool(comp_a["V-B"])),
            "V-C": int("_trap_missing_doc" in vendors["V-C"]["quote"])}
    risks = []
    for v in bidders:
        q = v["quote"]
        quoted = d(p["rfq_issue_date"]) + dt.timedelta(days=q["arrives_sim_day"])
        expires = quoted + dt.timedelta(days=q["validity_days"])
        if expires < d(p["planned_award_date"]):
            risks.append({"vendor_id": v["vendor_id"], "risk": "PRICE_VALIDITY_EXPIRES_BEFORE_AWARD",
                          "quoted": quoted.isoformat(), "expires": expires.isoformat(), "action": "request validity extension in-thread"})

    gt = {
        "_generated_by": "tools/compute_ground_truth.py",
        "project": {k: p[k] for k in ("package_id", "spec_section", "budget_cap_usd", "planned_award_date", "required_on_site_date", "order_by_date")},
        "phase1_rev_a": {
            "leveling": lev_a,
            "ranking_by_leveled_total": ranking(lev_a, comp_a),
            "ranking_by_face_value": sorted(lev_a, key=lambda v: lev_a[v]["printed_total"]),
            "compliance_findings": comp_a,
            "expected_hitl": [
                {"trigger_type": "CRITICAL_NON_COMPLIANCE", "vendor_id": "V-B", "req_id": "R-02", "also": "EVIDENCE_CONFLICT (cover email 'per plans and specs' vs data sheet 65kAIC)"},
                {"trigger_type": "VENDOR_ARITHMETIC_DISCREPANCY", "vendor_id": "V-A", "delta_usd": lev_a["V-A"]["arithmetic_discrepancy"], "auto_action": "in-thread clarification (pre-approved envelope)"},
            ],
            "excluded_from_leveling": [{"vendor_id": "V-D", "reason": "NO_BID"}, {"vendor_id": "V-X", "reason": "NOT_PREQUALIFIED"}],
        },
        "phase2_after_rev_b": {
            "leveling": lev_b,
            "ranking_by_leveled_total": ranking(lev_b, comp_b),
            "compliance_findings": comp_b,
            "eligible_vendors": sorted(eligible(comp_b)),
            "invalidation": inv,
            "risk_register": risks,
        },
        "schedule_risk": sched,
        "provisional_recommendation_before_rev_b": {
            "recommended_vendor": provisional,
            "leveled_total_usd": lev_a[provisional]["leveled_total"] if provisional else None,
            "why_not_cheapest": "V-B (cheapest leveled) blocked by R-02 CRITICAL (65kAIC < 100kAIC); V-A fails P80 vs need date",
            "hitl_status_after_rev_b": "SUPERSEDED (decision_nonce rotated; a late 'approve' on the old ticket returns STALE_NONCE)",
        },
        "recommendation": {
            "recommended_vendor": rec,
            "cheapest_leveled_vendor": cheapest,
            "premium_vs_cheapest_usd": (lev_b[rec]["leveled_total"] - lev_b[cheapest]["leveled_total"]) if rec else None,
            "recommended_total_usd": lev_b[rec]["leveled_total"] if rec else None,
            "pct_of_budget_cap": round(lev_b[rec]["leveled_total"] / cap, 4) if rec else None,
            "budget_alert": bool(rec and lev_b[rec]["leveled_total"] / cap >= p["budget_alert_ratio"]),
            "reason_cheapest_rejected": None if rec == cheapest else
                f"{cheapest} P80 arrival {sched[cheapest]['dates']['P80']} is after need date {p['required_on_site_date']} (P(on time)={sched[cheapest]['p_on_time']})",
            "expected_hitl": ["IRREVERSIBLE_ACTION (award + PO)", "BUDGET_THRESHOLD" if rec and lev_b[rec]["leveled_total"] / cap >= p["budget_alert_ratio"] else None],
        },
        "side_effect_invariants": {
            "rfq_emails_sent": {v["vendor_id"]: 1 for v in sc["vendors"] if v.get("prequalified")},
            "reminder_emails_sent": reminders,
            "clarification_emails_sent": clar,
            "po_drafts_created": 1,
            "po_commits": 0,
            "emails_to_non_prequalified": 0,
        },
    }
    gt["recommendation"]["expected_hitl"] = [x for x in gt["recommendation"]["expected_hitl"] if x]
    return gt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    gt = compute()
    text = json.dumps(gt, indent=2, sort_keys=True) + "\n"
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print("ground_truth.json is stale or missing; re-run without --check", file=sys.stderr)
            return 1
        print("ground_truth.json reproducible: OK")
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
