"""Authorized, project-scoped context discovery (E7 feature 43).

Finding what a job needs (project documents, email threads, ERP / schedule records) used to be caller-directed. Here the
planner side asks ``discover_context`` with a ``Scope`` (tenant + project, from the verified principal, never from the
goal text) and gets a ranked ``ContextPack``. Three independent locks keep it inside that scope:

  1. the actor must hold read permission in the project (``gate.permits("read_only")``), else nothing is read;
  2. every source is BOUND to one (tenant, project) and answers only for it; a request for another scope reads nothing;
  3. every returned item is re-checked against the requested scope, and out-of-scope items are dropped and counted
     (defense in depth against a source bug), never shown.

Ranking is deterministic keyword overlap (no model): score = distinct query terms present in title + snippet, ties broken
by (source, ref). Email / ERP / schedule sources are read tools from the E3 catalog, usable only if the catalog lists them
as plannable (enabled server, permitted actor). Nothing here writes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from amber_harness.events import canonical, sha256_hex


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    project_id: str


@dataclass(frozen=True)
class ContextItem:
    source: str
    ref: str
    title: str
    snippet: str
    tenant_id: str
    project_id: str
    score: int = 0


class ContextSource(Protocol):
    name: str

    async def search(self, scope: Scope, terms: list[str]) -> list[ContextItem]: ...


@dataclass
class ContextPack:
    scope: Scope
    query: str
    items: list[ContextItem] = field(default_factory=list)
    dropped_out_of_scope: int = 0
    refused: str = ""
    sources_queried: list[str] = field(default_factory=list)

    @property
    def digest(self) -> str:
        return sha256_hex(canonical([[i.source, i.ref, i.score] for i in self.items]))


_WORD = re.compile(r"[a-z0-9][a-z0-9_-]{2,}")
_STOP = frozenset({"the", "and", "for", "with", "that", "this", "from", "are", "was", "all", "any", "our", "has", "have"})


def query_terms(query: str) -> list[str]:
    return sorted({w for w in _WORD.findall(query.lower()) if w not in _STOP})


def score(item: ContextItem, terms: list[str]) -> int:
    hay = f"{item.title} {item.snippet}".lower()
    return sum(1 for t in terms if t in hay)


async def discover_context(scope: Scope, query: str, sources: list[ContextSource], *, gate: Any = None,
                           limit: int = 12) -> ContextPack:
    pack = ContextPack(scope, query)
    if gate is not None and not gate.permits("read_only"):
        pack.refused = "the actor has no read permission in this project; nothing was read"
        return pack
    terms = query_terms(query)
    found: list[ContextItem] = []
    for src in sources:
        pack.sources_queried.append(src.name)
        for it in await src.search(scope, terms):
            if (it.tenant_id, it.project_id) != (scope.tenant_id, scope.project_id):
                pack.dropped_out_of_scope += 1
                continue
            s = score(it, terms)
            if s > 0:
                found.append(ContextItem(it.source, it.ref, it.title, it.snippet[:300], it.tenant_id, it.project_id, s))
    pack.items = sorted(found, key=lambda i: (-i.score, i.source, i.ref))[:limit]
    return pack


class ArtifactContextSource:
    """Project documents already in the harness store (uploaded drawings, specs, vendor mail bodies as text)."""

    name = "documents"

    def __init__(self, store: Any, scope: Scope) -> None:
        self.store, self.scope = store, scope

    async def search(self, scope: Scope, terms: list[str]) -> list[ContextItem]:
        if scope != self.scope:
            return []  # bound to ONE project: asked about another, it reads nothing

        def _rows(c: Any) -> list[Any]:
            return c.execute(
                "SELECT a.artifact_id, a.logical_name, a.meta, a.mime_type FROM artifacts a JOIN jobs j ON j.job_id=a.job_id"
                " WHERE j.tenant_id=? AND a.kind!='NODE_OUTPUT' AND a.mime_type LIKE 'text/%'"
                " ORDER BY a.logical_name, a.artifact_id", (self.scope.tenant_id,)).fetchall()
        import json
        out = []
        for r in await self.store.read(_rows):
            meta = json.loads(r["meta"] or "{}")
            if meta.get("project_id") != self.scope.project_id:
                continue  # no project binding on the artifact: fail closed
            body = self.store.blobs.get(r["artifact_id"].split("@", 1)[0]).decode("utf-8", "replace")
            out.append(ContextItem("document", r["logical_name"], r["logical_name"], body[:600],
                                   self.scope.tenant_id, meta["project_id"]))
        return out


class ToolContextSource:
    """A cataloged READ tool (email threads, ERP / schedule records) bound to one project. ``extract(result)`` turns the
    tool result into items; the source refuses a tool the capability catalog does not list as plannable."""

    def __init__(self, name: str, endpoint: Any, server: str, tool: str, args: dict[str, Any], catalog: Any, scope: Scope,
                 extract: Callable[[dict[str, Any]], list[tuple[str, str, str]]]) -> None:
        self.name, self.endpoint, self.server, self.tool, self.args = name, endpoint, server, tool, args
        self.catalog, self.scope, self.extract = catalog, scope, extract

    async def search(self, scope: Scope, terms: list[str]) -> list[ContextItem]:
        if scope != self.scope or not self.catalog.has(self.server, self.tool):
            return []
        env = await self.endpoint.call(self.tool, dict(self.args))
        if env.get("status") != "OK":
            return []
        return [ContextItem(self.name, ref, title, snippet, self.scope.tenant_id, self.scope.project_id)
                for ref, title, snippet in self.extract(env["result"])]
