"""Planner-owned node handlers (E7). Registered by ``Engine`` itself (caller-supplied handlers of the same type win).

``check.evidence`` the contradiction gate between reads and an approval. It examines upstream ``mcp.call`` envelopes: any read
                that is not OK or carries a blocking specialist reason, and any ``agree`` pair whose values differ, opens an
                EVIDENCE_CONFLICT ticket. A person approving acknowledges the conflict (recorded in the output); rejecting
                FAILS the node, so no downstream approval or effect runs. Without a conflict it passes silently.

``wait.timer``  a durable timer: ``until`` (ISO instant, or a date constraint binding resolved from the goal at run time so
                a steering change to the date invalidates and re-arms it) or ``after`` ({days,hours,minutes} from when the
                wait first opens). Uses the engine's TIMER wait (``waits`` row + ``wake_at``): it survives a restart, never
                polls, and fires on the injectable clock. Output ``status`` is always ELAPSED; ``purpose`` (deadline /
                reminder) is carried so a downstream reminder step is explicit in the plan, not inferred.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from amber_harness.clock import iso
from amber_harness.context import NodeContext
from amber_harness.context import NodeRejected
from amber_harness.core import EngineError
from amber_harness.events import canonical
from amber_harness.planner.plan_validator import parse_deadline


class WaitTimer:
    node_type = "wait.timer"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        until = params.get("until")
        if isinstance(until, dict) and "$constraint" in until:
            until = await ctx.constraint(until["$constraint"])
        if until is not None:
            when = parse_deadline(str(until))
            if when is None:
                raise EngineError("INVALID_INPUT", f"{ctx.node_id}: until {until!r} is not an ISO date or datetime")
            wake_at = iso(when)
        elif params.get("after"):
            wake_at = iso(ctx.engine.clock.now() + timedelta(**params["after"]))
        else:
            raise EngineError("INVALID_INPUT", f"{ctx.node_id}: a wait.timer needs until or after")
        await ctx.wait_for(where={"timer": ctx.node_id}, kind="TIMER", key=f"timer:{ctx.node_id}", timeout_at=wake_at)
        return {"status": "ELAPSED", "purpose": params.get("purpose", "deadline"), "wake_at": wake_at}


def _dig(obj: Any, path: str) -> Any:
    for part in path.split(".") if path else []:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


class CheckEvidence:
    node_type = "check.evidence"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        outs: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for nid in params["nodes"]:
            out = outs[nid] = await ctx.upstream(nid)
            if out.get("status") != "OK":
                problems.append(f"{nid} ({out.get('server')}.{out.get('tool')}) returned {out.get('status')}")
            problems += [f"{nid}: specialist flagged {r.get('trigger_type')} ({r.get('message', '')[:120]})"
                         for r in out.get("hitl") or [] if r.get("envelope_blocking") or r.get("severity") in ("HIGH", "CRITICAL")]
        for pair in params.get("agree", []):
            try:
                va = _dig(await ctx.upstream(pair["a"]["node"]), pair["a"].get("path", ""))
                vb = _dig(await ctx.upstream(pair["b"]["node"]), pair["b"].get("path", ""))
            except (KeyError, IndexError, ValueError, TypeError):
                problems.append(f"{pair.get('label', 'agreement')}: a compared value is missing")
                continue
            if canonical(va) != canonical(vb):
                problems.append(f"{pair.get('label', 'agreement')}: {pair['a']['node']}={canonical(va)[:80]} "
                                f"but {pair['b']['node']}={canonical(vb)[:80]}")
        if not problems:
            return {"status": "CONSISTENT", "checked": sorted(params["nodes"])}
        res = await ctx.ask_human(
            trigger_type="EVIDENCE_CONFLICT", severity="HIGH", title="The evidence behind this plan disagrees",
            question="; ".join(problems)[:1500] + ". Approve only if you accept proceeding on this evidence; rejecting stops "
                                                  "the job before any approval or send.",
            options=[{"option_id": "approve", "label": "Proceed anyway", "effect": "continue"},
                     {"option_id": "reject", "label": "Stop", "effect": "stop"}], key="evidence_conflict")
        if res["status"] == "REJECTED":
            raise NodeRejected(f"{ctx.node_id}: evidence conflict rejected by {res.get('resolved_by')}")
        return {"status": "CONFLICT_ACKNOWLEDGED", "problems": problems, "hitl_id": res["hitl_id"],
                "checked": sorted(params["nodes"])}


PLANNER_HANDLERS: dict[str, Any] = {h.node_type: h for h in (WaitTimer(), CheckEvidence())}
