"""Seeded Monte Carlo delivery forecast (E-25 / E-31). Deterministic Python for every number and date.

Model (all durations in weeks, ``scenario_alpha.json -> schedule_model``):

    approval = vendor_submittal_prep ~ Tri + ae_review_weeks + Bernoulli(resubmittal_probability) * Tri(resubmittal_cycle)
    transit  ~ Tri(transit)
    ARO_AFTER_APPROVED_SUBMITTALS : arrive = approval + mfg + transit,  mfg ~ Tri(lo, (lo+hi)/2, hi + 2*mean_slip_weeks)
    FIXED_SHIP_DATE_CONDITIONAL   : arrive = ship_w + max(0, approval - deadline_w) + slip + transit,  slip ~ Tri(fixed_ship_slip)

One RNG stream per vendor, ``default_rng([seed, vendor_index])`` with ``vendor_index`` = rank of the vendor id among the
model's vendors (sorted), so a vendor's numbers never depend on which other vendors were forecast first.
The draw ORDER below is part of the model: changing it changes every percentile.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import numpy as np

ARO = "ARO_AFTER_APPROVED_SUBMITTALS"
FIXED_SHIP = "FIXED_SHIP_DATE_CONDITIONAL"
BASES = (ARO, FIXED_SHIP)


@dataclass(frozen=True)
class ScheduleModel:
    seed: int
    n_samples: int
    vendor_submittal_prep: tuple[float, float, float]
    ae_review_weeks: float
    resubmittal_probability: float
    resubmittal_cycle: tuple[float, float, float]
    transit: tuple[float, float, float]
    fixed_ship_slip: tuple[float, float, float]
    vendor_ids: tuple[str, ...]                      # sorted: index = RNG stream
    mean_slip_weeks: dict[str, float] = field(default_factory=dict)
    model_id: str = "scenario_alpha"

    def stream_index(self, vendor_id: str) -> int:
        return self.vendor_ids.index(vendor_id)

    @classmethod
    def from_scenario(cls, scenario: dict[str, Any]) -> ScheduleModel:
        m = scenario["schedule_model"]
        vendors = scenario["vendors"]
        return cls(
            seed=int(m["seed"]), n_samples=int(m["n_samples"]),
            vendor_submittal_prep=tuple(m["vendor_submittal_prep"]), ae_review_weeks=float(m["ae_review_weeks"]),
            resubmittal_probability=float(m["resubmittal_probability"]), resubmittal_cycle=tuple(m["resubmittal_cycle"]),
            transit=tuple(m["transit"]), fixed_ship_slip=tuple(m["fixed_ship_slip"]),
            vendor_ids=tuple(sorted(v["vendor_id"] for v in vendors)),
            mean_slip_weeks={v["vendor_id"]: float(v["history"]["mean_slip_weeks"]) for v in vendors if "history" in v})


def _tri(rng: np.random.Generator, lmh: tuple[float, float, float], n: int) -> np.ndarray:
    lo, mode, hi = lmh
    if hi <= lo:        # a point estimate ("40 weeks", no slip tail): numpy rejects left == right; keep the stream position
        rng.random(n)
        return np.full(n, float(lo))
    return rng.triangular(lo, mode, hi, n)


def _ranks(x: np.ndarray) -> np.ndarray:
    """Average ranks (ties share the mean rank), the Spearman convention."""
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x), dtype=float)
    sx = x[order]
    i = 0
    while i < len(x):
        j = i
        while j + 1 < len(x) and sx[j + 1] == sx[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return ranks


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra, rb = _ranks(a), _ranks(b)
    if ra.std() == 0 or rb.std() == 0:
        return 0.0
    return float(np.corrcoef(ra, rb)[0, 1])


def weeks_to_date(start: dt.date, weeks: float) -> dt.date:
    return start + dt.timedelta(days=round(weeks * 7))


def simulate(model: ScheduleModel, vendor_id: str, lead: dict[str, Any], *, award: dt.date, need: dt.date,
             seed: int | None = None, n: int | None = None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the model. ``overrides`` swaps model parameters for counterfactual (mitigation) runs; the SAME seed and
    stream are reused so a mitigation's saved days are a paired comparison, not noise."""
    ov = overrides or {}
    n = int(n or model.n_samples)
    rng = np.random.default_rng([model.seed if seed is None else seed, model.stream_index(vendor_id)])
    need_w = (need - award).days / 7.0

    prep = _tri(rng, ov.get("vendor_submittal_prep", model.vendor_submittal_prep), n)
    resub_hit = rng.random(n) < model.resubmittal_probability
    resub = resub_hit * _tri(rng, model.resubmittal_cycle, n)
    ae_review = float(ov.get("ae_review_weeks", model.ae_review_weeks))
    approval_w = prep + ae_review + resub
    transit = _tri(rng, ov.get("transit", model.transit), n)
    factors: dict[str, np.ndarray] = {"vendor_submittal_prep": prep, "resubmittal_cycle": resub, "transit": transit}

    basis = lead["basis"]
    if basis == ARO:
        lo, hi = float(lead["lo_weeks"]), float(lead["hi_weeks"])
        tail = 0.0 if ov.get("no_slip_tail") else 2 * model.mean_slip_weeks[vendor_id]
        mfg = _tri(rng, (lo, (lo + hi) / 2, hi + tail), n)
        arrive_w = approval_w + mfg + transit
        factors["manufacturing"] = mfg
    elif basis == FIXED_SHIP:
        ship_w = (dt.date.fromisoformat(lead["ship_date"]) - award).days / 7.0
        deadline_w = (dt.date.fromisoformat(lead["approval_deadline"]) - award).days / 7.0
        day_for_day = np.maximum(0.0, approval_w - deadline_w)
        slip = _tri(rng, model.fixed_ship_slip, n)
        arrive_w = ship_w + day_for_day + slip + transit
        factors["approval_after_deadline"] = day_for_day
        factors["fixed_ship_slip"] = slip
    else:
        raise ValueError(f"unsupported lead_time.basis {basis!r}; expected one of {BASES}")

    pct = {k: float(np.percentile(arrive_w, q)) for k, q in (("P50", 50), ("P80", 80), ("P95", 95))}
    return {
        "pct_weeks": pct,
        "p_on_time": round(float(np.mean(arrive_w <= need_w)), 4),
        "float_at_p80_days": round((need_w - pct["P80"]) * 7),
        "arrive_w": arrive_w,
        "factors": factors,
        "award": award,
    }


# Mitigation rules table (counterfactual overrides, paired with the base run). ``requires`` is shown to the PM.
MITIGATIONS: tuple[tuple[str, str, dict[str, Any], tuple[str, ...]], ...] = (
    ("Early submittal release: start vendor submittal prep at award", "PM approval to release submittals before PO execution",
     {"vendor_submittal_prep": "shift-1"}, (ARO, FIXED_SHIP)),
    ("Expedited A/E review (1 week)", "A/E agreement to a 1-week review turnaround", {"ae_review_weeks": 1.0}, (ARO, FIXED_SHIP)),
    ("Production-slot reservation (removes vendor slip tail)", "Vendor commitment of a factory slot at award",
     {"no_slip_tail": True}, (ARO,)),
    ("Split shipment / air-ride expedited transit", "Vendor and freight quote for expedited transit",
     {"transit": "half"}, (ARO, FIXED_SHIP)),
)


def _resolve(model: ScheduleModel, ov: dict[str, Any]) -> dict[str, Any]:
    out = dict(ov)
    if ov.get("vendor_submittal_prep") == "shift-1":
        lo, mode, hi = model.vendor_submittal_prep
        out["vendor_submittal_prep"] = (max(0.0, lo - 1), max(0.0, mode - 1), max(0.0, hi - 1))
    if ov.get("transit") == "half":
        out["transit"] = tuple(x / 2 for x in model.transit)
    return out


def forecast(model: ScheduleModel, vendor_id: str, lead: dict[str, Any], *, award: dt.date, need: dt.date,
             seed: int | None = None, n: int | None = None) -> dict[str, Any]:
    base = simulate(model, vendor_id, lead, award=award, need=need, seed=seed, n=n)
    pct = base["pct_weeks"]
    drivers = [{"factor": k, "spearman_rho": round(spearman(base["arrive_w"], v), 4)} for k, v in base["factors"].items()]
    drivers.sort(key=lambda d: (-abs(d["spearman_rho"]), d["factor"]))
    out: dict[str, Any] = {
        "vendor_id": vendor_id,
        "dates": {k: weeks_to_date(award, v).isoformat() for k, v in pct.items()},
        "weeks_from_award": {k: round(v, 2) for k, v in pct.items()},
        "p_on_time": base["p_on_time"],
        "float_at_p80_days": base["float_at_p80_days"],
        "drivers": drivers,
    }
    if base["float_at_p80_days"] < 0:
        mits = []
        for action, requires, ov, bases in MITIGATIONS:
            if lead["basis"] not in bases:
                continue
            cf = simulate(model, vendor_id, lead, award=award, need=need, seed=seed, n=n, overrides=_resolve(model, ov))
            saved = round((pct["P80"] - cf["pct_weeks"]["P80"]) * 7)
            if saved >= 1:
                mits.append({"action": action, "est_days_saved": int(saved), "requires": requires})
        mits.sort(key=lambda m: (-m["est_days_saved"], m["action"]))
        if mits:
            out["mitigations"] = mits
    return out
