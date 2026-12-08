"""Node types that only a catalog-planned (composed) DAG uses (issue #27 part B).

``effect.email``  a ledgered email whose recipients are RESOLVED from an upstream ERP directory read at run time
                  (``list_vendors`` -> ``vendor_ids``; ``list_project_parties`` -> ``party_roles``). It has no
                  ``to_addrs`` parameter, so a plan cannot carry a literal recipient. It renders a ``preview`` so the
                  ``hitl.approval`` node in front of it binds its exact packet (receipt mint), and ``ctx.side_effect``
                  still needs that receipt (the R-28 dispatch gate): the validator is a second lock, not the only one.
``complete.check`` the required sink. It succeeds only when every ancestor node really finished: reads returned OK,
                  approvals decided, effects COMMITTED in the ledger. Its output is a deterministic digest of those
                  records (counts and result refs), so success means the records match, not merely that nodes ran.

Registered in ``nodes.BUILTIN_HANDLERS``. This module must not import ``nodes`` at import time (``nodes`` imports it).
"""
from __future__ import annotations

import json
from typing import Any

from amber_harness import core
from amber_harness.context import NodeContext
from amber_harness.core import EngineError


def _unique(seq: list[str]) -> list[str]:
    return list(dict.fromkeys(seq))


class ComposedEmail:
    node_type = "effect.email"
    version = "0.1.0"
    side_effecting = True

    @staticmethod
    async def _resolve(ctx: NodeContext, params: dict[str, Any]) -> list[str] | None:
        from amber_harness.outbound import bind  # local: outbound imports nodes

        directory = (await ctx.upstream(params["directory"])).get("result") or {}
        if "vendor_ids" in params:
            ids = await bind(ctx, params["vendor_ids"])
            ids = [ids] if isinstance(ids, str) else ids
            by_id = {v["vendor_id"]: v for v in directory.get("vendors", [])}
            if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                return None
            rows = [by_id.get(i) for i in ids]
            if any(r is None or not r.get("prequalified") or r.get("status") != "ACTIVE" for r in rows):
                return None
            return _unique([r["rfq_email"] for r in rows if r])
        roles = params.get("party_roles") or []
        parties = directory.get("parties", [])
        found = [next((p["email"] for p in parties if p["role"].casefold() == role.casefold() and p.get("email")), None)
                 for role in roles]
        return None if not roles or any(a is None for a in found) else _unique([a for a in found if a])

    @classmethod
    async def _effect(cls, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any] | None:
        from amber_harness.nodes import email_effect

        to = await cls._resolve(ctx, params)
        if to is None:
            return None
        return email_effect(to, params["subject"], params.get("body_text", ""), mode=params.get("mode", "COMMIT"))

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        e = await self._effect(ctx, params)
        return [] if e is None else [e]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        e = await self._effect(ctx, params)
        if e is None:
            raise EngineError("INVALID_INPUT", f"{ctx.node_id}: recipients are not all ACTIVE prequalified vendors / "
                                               "project parties in the directory read; nothing is sent")
        r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
        return {"message_id": r["external_ref"], "to_addrs": e["to_addrs"]}


class CompleteCheck:
    node_type = "complete.check"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        edges, nodes, committed, skipped = await ctx.engine.store.read(lambda c: (
            [(r[0], r[1]) for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (ctx.job_id,))],
            {r[0]: r[1] for r in c.execute("SELECT node_id, node_type FROM dag_nodes WHERE job_id=?", (ctx.job_id,))},
            {r[0]: r[1] for r in c.execute(
                "SELECT node_id, COUNT(*) FROM idempotency_ledger WHERE job_id=? AND status='COMMITTED' GROUP BY node_id",
                (ctx.job_id,))},
            {r["node_id"] for r in c.execute("SELECT * FROM dag_nodes WHERE job_id=? AND status='SKIPPED'", (ctx.job_id,))
             if core.loop_confirmation(c, ctx.job_id, json.loads(r["params"])) is not None}))
        parents: dict[str, set[str]] = {}
        for a, b in edges:
            parents.setdefault(b, set()).add(a)
        seen: set[str] = set()
        stack = [ctx.node_id]
        while stack:
            for p in parents.get(stack.pop(), ()):
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        summary: list[dict[str, Any]] = []
        problems: list[str] = []
        for nid in sorted(seen):
            if nid in skipped:
                summary.append({"node": nid, "type": nodes[nid], "skipped": "loop_event_received"})
                continue
            out = await ctx.upstream(nid)
            row: dict[str, Any] = {"node": nid, "type": nodes[nid]}
            if nodes[nid] == "mcp.call":
                result = out.get("result") or {}
                row.update(tool=f"{out.get('server')}.{out.get('tool')}", status=out.get("status"),
                           result_ref=out.get("result_ref"),
                           counts={k: len(v) for k, v in sorted(result.items()) if isinstance(v, list)})
                if out.get("status") != "OK":
                    problems.append(f"{nid}: read returned {out.get('status')}")
            elif nodes[nid] == "hitl.approval":
                row["decision"] = out.get("decision")
            elif nodes[nid] == "effect.email":
                row.update(message_id=out.get("message_id"), to_addrs=out.get("to_addrs"))
                if not out.get("message_id") or committed.get(nid, 0) < 1:
                    problems.append(f"{nid}: no COMMITTED ledger row")
            summary.append(row)
        if problems:
            raise EngineError("INVALID_INPUT", "complete.check failed: " + "; ".join(problems))
        return {"verified": True, "checked": sorted(seen), "summary": summary,
                "effects_committed": sum(1 for r in summary if r["type"] == "effect.email" and not r.get("skipped"))}
