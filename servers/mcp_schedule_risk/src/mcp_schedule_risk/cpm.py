"""CPM on a schedule snapshot using networkx (graph, topological order, cycle detection, longest critical chain).

Same conventions as ``mcp_schedule.cpm`` (which seeds the stored floats; a test proves both give identical numbers):
calendar days, ``EF = ES + duration``, FS/SS/FF/SF with lag, START_ON_OR_AFTER raises ES, FINISH_ON_OR_BEFORE /
MANDATORY_FINISH cap the LATE finish, project finish = max EF, ``total_float = LF - EF``, critical when float <= 0.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import networkx as nx

D = dt.date.fromisoformat
FINISH_CAPS = ("FINISH_ON_OR_BEFORE", "MANDATORY_FINISH")


class ScheduleError(ValueError):
    """Malformed snapshot or a dependency cycle (surfaced as INVALID_INPUT)."""


@dataclass
class Cpm:
    es: dict[str, dt.date]
    ef: dict[str, dt.date]
    ls: dict[str, dt.date]
    lf: dict[str, dt.date]
    float_days: dict[str, int]
    order: list[str]
    project_finish: dt.date
    graph: nx.DiGraph

    def critical(self) -> list[str]:
        return [c for c in self.order if self.float_days[c] <= 0]


def build_graph(snapshot: dict[str, Any]) -> nx.DiGraph:
    g = nx.DiGraph()
    try:
        for t in snapshot["tasks"]:
            g.add_node(t["task_code"], **t)
        for r in snapshot["relationships"]:
            if r["pred"] not in g or r["succ"] not in g:
                raise ScheduleError(f"relationship {r['pred']}->{r['succ']} names an unknown task")
            g.add_edge(r["pred"], r["succ"], rel_type=r.get("rel_type", "FS"), lag=int(r.get("lag_days", 0)))
    except (KeyError, TypeError) as e:
        raise ScheduleError(f"malformed schedule snapshot: {e!r}") from e
    if not nx.is_directed_acyclic_graph(g):
        raise ScheduleError("the schedule has a dependency cycle")
    return g


def compute(g: nx.DiGraph, data_date: dt.date, duration_override: dict[str, int] | None = None) -> Cpm:
    order = list(nx.lexicographical_topological_sort(g))
    dur = {c: int((duration_override or {}).get(c, g.nodes[c]["duration_days"])) for c in order}
    es: dict[str, dt.date] = {}
    ef: dict[str, dt.date] = {}
    for c in order:
        n = g.nodes[c]
        start = data_date
        if n.get("constraint_type") == "START_ON_OR_AFTER" and n.get("constraint_date"):
            start = max(start, D(n["constraint_date"]))
        for p in g.predecessors(c):
            e = g.edges[p, c]
            lag = dt.timedelta(days=e["lag"])
            kind = e["rel_type"]
            if kind == "FS":
                start = max(start, ef[p] + lag)
            elif kind == "SS":
                start = max(start, es[p] + lag)
            elif kind == "FF":
                start = max(start, ef[p] + lag - dt.timedelta(days=dur[c]))
            elif kind == "SF":
                start = max(start, es[p] + lag - dt.timedelta(days=dur[c]))
        es[c], ef[c] = start, start + dt.timedelta(days=dur[c])
    pf = max(ef.values())
    lf: dict[str, dt.date] = {}
    ls: dict[str, dt.date] = {}
    for c in reversed(order):
        cap = pf
        n = g.nodes[c]
        if n.get("constraint_type") in FINISH_CAPS and n.get("constraint_date"):
            cap = min(cap, D(n["constraint_date"]))
        for s in g.successors(c):
            e = g.edges[c, s]
            lag = dt.timedelta(days=e["lag"])
            kind = e["rel_type"]
            if kind == "FS":
                cap = min(cap, ls[s] - lag)
            elif kind == "SS":
                cap = min(cap, ls[s] - lag + dt.timedelta(days=dur[c]))
            elif kind == "FF":
                cap = min(cap, lf[s] - lag)
            elif kind == "SF":
                cap = min(cap, lf[s] - lag + dt.timedelta(days=dur[c]))
        lf[c], ls[c] = cap, cap - dt.timedelta(days=dur[c])
    return Cpm(es, ef, ls, lf, {c: (lf[c] - ef[c]).days for c in order}, order, pf, g)


def critical_chain(r: Cpm) -> list[str]:
    """Longest chain of critical tasks joined by DRIVING relationships (the date logic is tight, not merely satisfied)."""
    crit = set(r.critical())
    dur = {c: (r.ef[c] - r.es[c]).days for c in r.order}
    h = nx.DiGraph()
    h.add_nodes_from(sorted(crit))
    for p, s, e in r.graph.edges(data=True):
        if p not in crit or s not in crit:
            continue
        lag = dt.timedelta(days=e["lag"])
        kind = e["rel_type"]
        tight = {"FS": r.es[s] == r.ef[p] + lag, "SS": r.es[s] == r.es[p] + lag,
                 "FF": r.ef[s] == r.ef[p] + lag, "SF": r.ef[s] == r.es[p] + lag}[kind]
        if tight:
            h.add_edge(p, s, w=1 + dur[s])
    if h.number_of_nodes() == 0:
        return []
    return list(nx.dag_longest_path(h, weight="w", default_weight=1))
