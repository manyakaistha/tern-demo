"""DAG helpers over dag_nodes/dag_edges (networkx for validation and topological order)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import networkx as nx


@dataclass
class Dag:
    nodes: dict[str, sqlite3.Row]
    parents: dict[str, set[str]]
    children: dict[str, set[str]]

    def descendants(self, seeds: set[str]) -> set[str]:
        out: set[str] = set()
        stack = list(seeds)
        while stack:
            n = stack.pop()
            for ch in self.children.get(n, ()):
                if ch not in out:
                    out.add(ch)
                    stack.append(ch)
        return out

    def topo(self, subset: set[str]) -> list[str]:
        g = nx.DiGraph()
        g.add_nodes_from(sorted(subset))
        for a in subset:
            for b in self.children.get(a, ()):
                if b in subset:
                    g.add_edge(a, b)
        return list(nx.lexicographical_topological_sort(g))


def load_dag(c: sqlite3.Connection, job_id: str) -> Dag:
    nodes = {r["node_id"]: r for r in c.execute("SELECT * FROM dag_nodes WHERE job_id=?", (job_id,))}
    parents: dict[str, set[str]] = {n: set() for n in nodes}
    children: dict[str, set[str]] = {n: set() for n in nodes}
    for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (job_id,)):
        children[r[0]].add(r[1])
        parents[r[1]].add(r[0])
    return Dag(nodes, parents, children)


def validate_plan(node_ids: list[str], edges: list[tuple[str, str]]) -> None:
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("duplicate node ids in plan")
    known = set(node_ids)
    g = nx.DiGraph()
    g.add_nodes_from(node_ids)
    for a, b in edges:
        if a not in known or b not in known:
            raise ValueError(f"edge references unknown node: {a} -> {b}")
        g.add_edge(a, b)
    if not nx.is_directed_acyclic_graph(g):
        raise ValueError(f"plan has a cycle: {nx.find_cycle(g)}")


def ancestors_of(parents: dict[str, set[str]], node: str) -> set[str]:
    """Every transitive parent of ``node`` in a parent map."""
    out: set[str] = set()
    stack = list(parents.get(node, ()))
    while stack:
        p = stack.pop()
        if p not in out:
            out.add(p)
            stack.extend(parents.get(p, ()))
    return out


def topo_order(node_ids: list[str], edges: list[tuple[str, str]]) -> list[str]:
    """Deterministic (lexicographic) topological order; raises ValueError on a cycle or unknown edge endpoint."""
    validate_plan(node_ids, edges)
    g = nx.DiGraph()
    g.add_nodes_from(sorted(node_ids))
    g.add_edges_from(edges)
    return list(nx.lexicographical_topological_sort(g))
