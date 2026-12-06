"""Critical-path method over P6-shaped tasks (pure Python; used ONLY to fill ``total_float_days`` at seed time).

Conventions (shared with ``mcp-schedule-risk.critical_path``, which re-derives the same numbers with networkx and is
cross-checked against this by a test):

* calendar days; ``EF = ES + duration``; ``ES >= data_date``;
* FS: ``ES_s >= EF_p + lag``; SS: ``ES_s >= ES_p + lag``; FF: ``EF_s >= EF_p + lag``; SF: ``EF_s >= ES_p + lag``;
* ``START_ON_OR_AFTER`` raises ES; ``FINISH_ON_OR_BEFORE`` / ``MANDATORY_FINISH`` cap the LATE finish (they never move
  the early dates, so an over-constrained task shows NEGATIVE float rather than silently shifting);
* project finish = latest EF over all tasks; ``total_float = LF - EF``; critical when ``total_float <= 0``;
* a dependency cycle raises ``ValueError``.
"""
from __future__ import annotations

import datetime as dt
from collections import deque
from typing import Any

D = dt.date.fromisoformat


def topo_order(codes: list[str], rels: list[dict[str, Any]]) -> list[str]:
    indeg = {c: 0 for c in codes}
    succ: dict[str, list[str]] = {c: [] for c in codes}
    for r in rels:
        succ[r["pred"]].append(r["succ"])
        indeg[r["succ"]] += 1
    q = deque(sorted(c for c, d in indeg.items() if d == 0))
    out: list[str] = []
    while q:
        c = q.popleft()
        out.append(c)
        for s in sorted(succ[c]):
            indeg[s] -= 1
            if indeg[s] == 0:
                q.append(s)
    if len(out) != len(codes):
        raise ValueError("the schedule has a dependency cycle")
    return out


def compute(tasks: dict[str, dict[str, Any]], rels: list[dict[str, Any]], data_date: dt.date) -> dict[str, dict[str, Any]]:
    codes = list(tasks)
    order = topo_order(codes, rels)
    preds: dict[str, list[dict[str, Any]]] = {c: [] for c in codes}
    succs: dict[str, list[dict[str, Any]]] = {c: [] for c in codes}
    for r in rels:
        preds[r["succ"]].append(r)
        succs[r["pred"]].append(r)
    dur = {c: int(tasks[c]["duration_days"]) for c in codes}
    es: dict[str, dt.date] = {}
    ef: dict[str, dt.date] = {}
    for c in order:
        t = tasks[c]
        start = data_date
        if t.get("constraint_type") == "START_ON_OR_AFTER" and t.get("constraint_date"):
            start = max(start, D(t["constraint_date"]))
        for r in preds[c]:
            lag = dt.timedelta(days=int(r.get("lag_days", 0)))
            p, kind = r["pred"], r.get("rel_type", "FS")
            if kind == "FS":
                start = max(start, ef[p] + lag)
            elif kind == "SS":
                start = max(start, es[p] + lag)
            elif kind == "FF":
                start = max(start, ef[p] + lag - dt.timedelta(days=dur[c]))
            elif kind == "SF":
                start = max(start, es[p] + lag - dt.timedelta(days=dur[c]))
        es[c] = start
        ef[c] = start + dt.timedelta(days=dur[c])
    project_finish = max(ef.values())
    lf: dict[str, dt.date] = {}
    ls: dict[str, dt.date] = {}
    for c in reversed(order):
        cap = project_finish
        t = tasks[c]
        if t.get("constraint_type") in ("FINISH_ON_OR_BEFORE", "MANDATORY_FINISH") and t.get("constraint_date"):
            cap = min(cap, D(t["constraint_date"]))
        for r in succs[c]:
            lag = dt.timedelta(days=int(r.get("lag_days", 0)))
            s, kind = r["succ"], r.get("rel_type", "FS")
            if kind == "FS":
                cap = min(cap, ls[s] - lag)
            elif kind == "SS":
                cap = min(cap, ls[s] - lag + dt.timedelta(days=dur[c]))
            elif kind == "FF":
                cap = min(cap, lf[s] - lag)
            elif kind == "SF":
                cap = min(cap, lf[s] - lag + dt.timedelta(days=dur[c]))
        lf[c] = cap
        ls[c] = cap - dt.timedelta(days=dur[c])
    return {c: {"early_start": es[c].isoformat(), "early_finish": ef[c].isoformat(), "late_start": ls[c].isoformat(),
                "late_finish": lf[c].isoformat(), "total_float_days": (lf[c] - ef[c]).days} for c in codes}
