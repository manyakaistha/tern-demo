"""Node handlers for job type #2 (``chase_late_submittals``).

Dates and groupings are computed here in Python from an explicit, caller-supplied as-of date; the wall clock is
never read. Every recipient is resolved from ERP records, and every send is a ledgered ``mcp-email`` effect.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from amber_harness.context import NodeContext, NodeRejected
from amber_harness.core import EngineError
from amber_harness.events import canonical, sha256_hex
from amber_harness.nodes import email_effect
from amber_harness.outbound import McpEndpoint, McpErpConnector, _call, _ok, _park_on_outage
from amber_harness.receipts import effect_record
from amber_harness.submittal_replies import correlate, extract_reply, outcome, plan_change
from amber_harness.submittals import CLOSED, draft_followups, group_overdue, overdue_cutoff, party_kind


def _digest(messages: list[dict[str, Any]]) -> str:
    return sha256_hex(canonical(messages))


class ReadSubmittalContext:
    """The caller states the as-of date and the overdue threshold as an uploaded artifact (never the wall clock)."""

    node_type = "submittals.context"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        artifact = await ctx.read_artifact(params["logical_name"])
        try:
            raw = json.loads(artifact.data)
            as_of, days = raw["as_of_date"], raw["overdue_days"]
            if not isinstance(as_of, str) or date.fromisoformat(as_of).isoformat() != as_of:
                raise ValueError("as_of_date must be an ISO date")
            cutoff = overdue_cutoff(as_of, days)
            await_replies, quorum = raw.get("await_replies", False), raw.get("reply_quorum", 1)
            if not isinstance(await_replies, bool) or isinstance(quorum, bool) or not isinstance(quorum, int) or quorum < 1:
                raise ValueError("await_replies must be a boolean and reply_quorum a positive integer")
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise EngineError("INVALID_INPUT", f"submittal context needs as_of_date (ISO) and overdue_days: {exc}") from exc
        # ``await_replies`` opts a run into the reply loop (R-17); without it the reply nodes are no-ops and the job ends
        # after the chase exactly as before.
        return {"as_of_date": as_of, "overdue_days": days, "cutoff": cutoff, "await_replies": await_replies,
                "reply_quorum": quorum}


class SelectLateSubmittals:
    node_type = "submittals.select"
    version = "0.1.0"
    side_effecting = False

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        window = await ctx.upstream(params["context"])
        directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
        env = await _call(ctx, self.endpoints, "mcp-erp", "list_submittals",
                          {"status_not_in": sorted(CLOSED), "due_before": window["cutoff"]})
        rows = env["result"]["submittals"]
        groups = group_overdue(rows, as_of=window["as_of_date"], threshold_days=window["overdue_days"])
        if sum(map(len, groups.values())) != len(rows):  # the ERP filter and the deterministic rule must agree
            raise EngineError("INTERNAL", "ERP list_submittals disagrees with the deterministic overdue rule")
        # R-19: an item whose reply already produced an approved, committed log update is never chased again
        closed = await ctx.engine.store.read(lambda c: {r[0] for r in c.execute(
            "SELECT external_ref FROM idempotency_ledger WHERE connector='erp' AND action='update_submittal'"
            " AND mode='COMMIT' AND status='COMMITTED'")})
        suppressed = sorted(r["submittal_id"] for r in rows if r["submittal_id"] in closed)
        if suppressed:
            rows = [r for r in rows if r["submittal_id"] not in closed]
            groups = group_overdue(rows, as_of=window["as_of_date"], threshold_days=window["overdue_days"])
        vendors = {v["vendor_id"]: v for v in directory}
        unknown = [p for p in groups if p.startswith("V-") and p not in vendors]
        if unknown:
            raise EngineError("INVALID_INPUT", f"submittal parties {unknown} are not ERP vendors; refusing to invent them")
        return {**window, "late_count": len(rows), "suppressed_closed": suppressed,
                "groups": [{"party": p, "party_kind": party_kind(p, vendors), "count": len(g),
                            "submittal_ids": [r["submittal_id"] for r in g], "rows": g} for p, g in groups.items()]}


async def _messages(ctx: NodeContext, params: dict[str, Any]) -> list[dict[str, Any]]:
    selected = await ctx.upstream(params["selected"])
    directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
    parties = (await ctx.upstream(params["parties"]))["result"]["parties"]
    schedule = None  # project-wide chase (R-03): with no package there is no schedule task to gate, so no gating note
    if params.get("package_id"):
        need = (await ctx.upstream(params["need_date"]))["result"]
        schedule = {"package_id": need["package_id"], "task_code": need["task_code"], "need_date": need["need_date"],
                    "spec_section": params.get("spec_section")}
    try:
        return draft_followups({g["party"]: g["rows"] for g in selected["groups"]}, as_of=selected["as_of_date"],
                               threshold_days=selected["overdue_days"], vendors={v["vendor_id"]: v for v in directory},
                               parties={r["role"]: r for r in parties}, schedule=schedule)
    except ValueError as exc:
        raise EngineError("INVALID_INPUT", str(exc)) from exc


class ApproveFollowups:
    """Plan and communication-envelope approval: the human sees the exact messages that will be sent."""

    node_type = "submittals.approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        messages = await _messages(ctx, params)
        sendable = [m for m in messages if m["to_addrs"]]
        if not sendable:  # nothing irreversible to approve
            return {"hitl_id": None, "messages_digest": _digest(messages), "message_count": len(messages)}
        manual = [m["party"] for m in messages if not m["to_addrs"]]
        effects = await ctx.gated_effects()  # the exact sends the chase node will dispatch: recipients, subject, body
        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
            title=f"Approve {len(sendable)} submittal follow-up email(s)",
            question=(f"Send {len(sendable)} follow-up email(s) to {[m['party'] for m in sendable]}? "
                      + (f"No ERP contact exists for {manual}; those follow-ups are drafted for manual routing."
                         if manual else "")),
            options=[{"option_id": "approve", "label": "Approve", "effect": "Send the follow-ups"},
                     {"option_id": "reject", "label": "Reject", "effect": "Send nothing"}],
            proposed_diff={"messages": messages, "effects": effects})
        if res["status"] == "REJECTED":
            raise NodeRejected(f"submittal follow-ups rejected by {res.get('resolved_by')}")
        return {"hitl_id": res["hitl_id"], "messages_digest": _digest(messages), "message_count": len(messages)}


class SendFollowups:
    node_type = "submittals.chase"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [email_effect(m["to_addrs"], m["subject"], m["body_text"], mode=params.get("mode", "COMMIT"))
                for m in await _messages(ctx, params) if m["to_addrs"]]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        approval = await ctx.upstream(params["approval"])
        messages = await _messages(ctx, params)
        if _digest(messages) != approval["messages_digest"]:
            raise EngineError("CONFLICT", "follow-ups differ from the approved messages; refusing to send")
        sent, manual = [], []
        for m in messages:
            if not m["to_addrs"]:
                manual.append({k: m[k] for k in ("party", "subject", "body_text", "submittal_ids")}
                              | {"reason": "NO_ERP_CONTACT"})
                continue
            e = email_effect(m["to_addrs"], m["subject"], m["body_text"], mode=params.get("mode", "COMMIT"))
            async with _park_on_outage(ctx, self.endpoints["mcp-email"]):
                r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
            sent.append({"party": m["party"], "message_id": r["external_ref"], "status": r.get("status"),
                         "to_addrs": m["to_addrs"], "submittal_ids": m["submittal_ids"], "citations": m["citations"]})
        return {"approval_hitl_id": approval["hitl_id"], "sent": sent, "manual_routing": manual}


class StatusReport:
    node_type = "submittals.report"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        selected = await ctx.upstream(params["selected"])
        chase = await ctx.upstream(params["chase"])
        return {"as_of_date": selected["as_of_date"], "overdue_days": selected["overdue_days"],
                "cutoff": selected["cutoff"], "late_count": selected["late_count"],
                "parties": [g["party"] for g in selected["groups"]],
                "emails": len(chase["sent"]), "needs_manual_routing": [m["party"] for m in chase["manual_routing"]],
                "submittal_ids": sorted(i for g in selected["groups"] for i in g["submittal_ids"])}


E6_LIFECYCLE = {"issue_po": "po_number", "amend_po": "po_number", "record_supplier_ack": "ack_id",
                "record_delivery": "delivery_id", "resolve_po_exception": "exception_id"}


class McpErpSubmittalConnector(McpErpConnector):
    """``McpErpConnector`` plus the one ERP effect the reply loop needs: ``update_submittal`` (DRAFT or COMMIT).

    The gate is unchanged: a first dispatch still claims a receipt minted from an APPROVED ticket in ``ledger``. This
    only teaches the connector to carry the already-authorized call to ``mcp-erp``; it used to refuse every ERP action
    except a PO DRAFT/void, so an approved log update could never be sent."""

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if action in E6_LIFECYCLE:  # E6: PO lifecycle over MCP (needs the lifecycle tools in the tool contract)
            if mode != "COMMIT":
                raise EngineError("INVALID_INPUT", f"{action} has no DRAFT form; it must be dispatched as COMMIT")
            env = await self.endpoint.call(action, {**args, "idempotency_key": idempotency_key})
            result = _ok(self.endpoint.server, action, env)
            return {**result, "external_ref": str(result[E6_LIFECYCLE[action]])}
        if action != "update_submittal":
            return await super().act(action, args, idempotency_key=idempotency_key, mode=mode)
        if mode not in ("DRAFT", "COMMIT"):
            raise EngineError("INVALID_INPUT", f"unsupported ERP operation {action}/{mode}")
        env = await self.endpoint.call(action, {**args, "idempotency_key": idempotency_key, "mode": mode})
        result = _ok(self.endpoint.server, action, env)
        return {**result, "external_ref": result["submittal_id"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        if action in E6_LIFECYCLE:
            env = await self.endpoint.call("lookup_effect", {"action": action, "idempotency_key": idempotency_key})
            result = _ok(self.endpoint.server, "lookup_effect", env)
            return {"external_ref": result["external_ref"]} if result["found"] else None
        if action != "update_submittal":
            return await super().lookup(action, idempotency_key=idempotency_key)
        env = await self.endpoint.call("lookup_effect", {"action": action, "idempotency_key": idempotency_key})
        result = _ok(self.endpoint.server, "lookup_effect", env)
        if not result["found"]:
            return None
        return {"external_ref": result["external_ref"], "submittal_id": result["external_ref"]}


class AwaitSubmittalReplies:
    """Wait for vendor replies, tie each to the chaser it answers, and read the committed date or status from it.

    A reply event is ``event_kind=vendor_email`` with ``kind=submittal_reply`` with ``in_reply_to`` (or ``thread_id``), ``from_addr``, ``message_id``,
    ``received_at`` and ``body_text``. Sent with no ``job_id`` it is routed to this job by the chaser's Message-ID."""

    node_type = "submittals.replies"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        window = await ctx.upstream(params["window"])
        if not window.get("await_replies"):
            return {"status": "NOT_REQUESTED", "as_of_date": window["as_of_date"], "findings": [], "rejected": [], "chased": []}
        chase = await ctx.upstream(params["chase"])
        selected = await ctx.upstream(params["selected"])
        rows = {r["submittal_id"]: r for g in selected["groups"] for r in g["rows"]}
        chasers = {s["message_id"]: s for s in chase["sent"]}
        n = window["reply_quorum"]
        # E2 (#36) ingested replies carry no ``kind`` (that is a Round 1 test-event field), so the wait matches every
        # ``vendor_email`` routed to this job; a reply that names another ``kind`` is rejected below, and anything that is
        # not from a chaser recipient / in a chaser's thread is rejected by ``correlate`` (never applied).
        got = await ctx.wait_for(where={"event_kind": "vendor_email"}, kind="QUORUM" if n > 1 else "EVENT",
                                 quorum=n if n > 1 else None, distinct="message_id" if n > 1 else None)
        latest: dict[str, dict[str, Any]] = {}
        rejected: list[dict[str, Any]] = []
        for ev in got["events"]:
            if ev.get("kind") not in (None, "submittal_reply"):
                rejected.append({"message_id": ev.get("message_id"), "reason": "NOT_A_SUBMITTAL_REPLY"})
                continue
            chaser, why = correlate(ev, chasers)
            if chaser is None:
                rejected.append({"message_id": ev.get("message_id"), "reason": why})
                continue
            body = str(ev.get("body_text", ""))
            for f in extract_reply(body, submittal_ids=chaser["submittal_ids"], reply_message_id=ev["message_id"]):
                row = rows.get(f["submittal_id"], {})
                latest[f["submittal_id"]] = {  # a later reply about the same item supersedes an earlier one
                    **f, "party": chaser["party"], "chaser_message_id": chaser["message_id"],
                    "reply_message_id": ev["message_id"], "received_at": ev.get("received_at"),
                    "due_date": row.get("due_date"), "spec_section": row.get("spec_section"),
                    "db_ref": row.get("db_ref")}
        return {"status": "RECEIVED", "as_of_date": window["as_of_date"],
                "findings": [latest[i] for i in sorted(latest)], "rejected": rejected,
                "chased": [{"submittal_id": r["submittal_id"], "party": g["party"], "due_date": r["due_date"],
                            "status": r["status"], "spec_section": r["spec_section"]}
                           for g in selected["groups"] for r in g["rows"]]}


class ReplyExposure:
    """Per-item schedule exposure of a committed date (R-18), from ``critical_path`` and ``impact_on_successors``.

    Only items of the gating spec section map to the package's schedule task (``need_date``); a slip of N days against the
    item's due date is read as the gated task finishing N days after its early finish. Everything else is reported
    ``UNMAPPED`` rather than guessed."""

    node_type = "submittals.exposure"
    version = "0.1.0"
    side_effecting = False

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        rep = await ctx.upstream(params["replies"])
        link = None
        if params.get("package_id") and params.get("spec_section") and params.get("need_date"):
            need = (await ctx.upstream(params["need_date"]))["result"]
            link = {"task_code": need["task_code"], "need_date": need["need_date"], "spec_section": params["spec_section"]}
        ref: str | None = None
        cpm: dict[str, Any] = {}
        findings = []
        for f in rep["findings"]:
            ex: dict[str, Any]
            if f["kind"] != "COMMITTED_DATE":
                ex = {"status": "NONE", "reason": "no committed date to project"}
            elif f["committed_date"] < rep["as_of_date"]:
                ex = {"status": "NONE", "reason": "committed date is already past"}
            elif link is None or f["spec_section"] != link["spec_section"]:
                ex = {"status": "UNMAPPED", "reason": "no schedule task is linked to this submittal"}
            elif (slip := (date.fromisoformat(f["committed_date"]) - date.fromisoformat(f["due_date"])).days) <= 0:
                ex = {"status": "ON_TIME", "slip_days": 0, "task_code": link["task_code"]}
            elif "mcp-schedule-risk" not in self.endpoints or "mcp-schedule" not in self.endpoints:
                ex = {"status": "UNAVAILABLE", "reason": "schedule servers are not configured", "slip_days": slip}
            else:
                if ref is None:
                    ref = (await _call(ctx, self.endpoints, "mcp-schedule", "get_schedule", {}))["result"]["schedule_ref"]
                    cpm = (await _call(ctx, self.endpoints, "mcp-schedule-risk", "critical_path",
                                       {"schedule_ref": ref}))["result"]
                task = next(t for t in cpm["tasks"] if t["task_code"] == link["task_code"])
                new_finish = (date.fromisoformat(task["early_finish"]) + timedelta(days=slip)).isoformat()
                imp = (await _call(ctx, self.endpoints, "mcp-schedule-risk", "impact_on_successors",
                                   {"schedule_ref": ref, "task_code": link["task_code"], "new_finish_date": new_finish}))["result"]
                delta = imp["project_finish_delta_days"]
                ex = {"status": "EXPOSED" if delta > 0 else "ABSORBED", "slip_days": slip, "task_code": link["task_code"],
                      "critical": task["critical"], "total_float_days": task["total_float_days"],
                      "new_task_finish": new_finish, "need_date": link["need_date"], "project_finish_delta_days": delta,
                      "impacted": imp["impacted"], "critical_path": cpm["critical_path"]}
            findings.append({**f, "exposure": ex})
        return {**rep, "findings": findings}


def _reply_changes(exposure: dict[str, Any]) -> list[dict[str, Any]]:
    as_of = exposure["as_of_date"]
    return [c for f in exposure["findings"] if (c := plan_change(f, as_of=as_of)) is not None]


def _update_effect(ch: dict[str, Any], mode: str) -> dict[str, Any]:
    return effect_record("erp", "update_submittal", {"submittal_id": ch["submittal_id"], "patch": ch["patch"]}, mode,
                         submittal_id=ch["submittal_id"], patch=ch["patch"], outcome=ch["outcome"],
                         committed_date=ch["committed_date"], citation=ch["citation"])


class ApproveLogUpdates:
    """Approval of the exact ``update_submittal`` effects a reply justifies, with the reply text it was read from."""

    node_type = "submittals.reply_approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        exposure = await ctx.upstream(params["exposure"])
        changes = _reply_changes(exposure)
        if not changes:  # nothing to write: no ticket (an unreadable or stale reply is escalated in the report)
            return {"hitl_id": None, "changes_digest": _digest(changes), "change_count": 0}
        effects = await ctx.gated_effects()
        findings = [{k: f[k] for k in ("submittal_id", "party", "kind", "committed_date", "citation", "exposure")}
                    | {"outcome": outcome(f, as_of=exposure["as_of_date"])} for f in exposure["findings"]]
        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
            title=f"Approve {len(changes)} submittal log update(s)",
            question=("Update the ERP submittal log from vendor replies? "
                      + "; ".join(f"{c['submittal_id']} -> {c['patch']} ({c['outcome']})" for c in changes)),
            options=[{"option_id": "approve", "label": "Approve", "effect": "Write the log updates"},
                     {"option_id": "reject", "label": "Reject", "effect": "Leave the log unchanged"}],
            proposed_diff={"findings": findings, "changes": changes, "effects": effects})
        if res["status"] == "REJECTED":
            raise NodeRejected(f"submittal log updates rejected by {res.get('resolved_by')}")
        return {"hitl_id": res["hitl_id"], "changes_digest": _digest(changes), "change_count": len(changes)}


class UpdateSubmittalLog:
    node_type = "submittals.log_update"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [_update_effect(c, params.get("mode", "COMMIT")) for c in _reply_changes(await ctx.upstream(params["exposure"]))]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        approval = await ctx.upstream(params["approval"])
        changes = _reply_changes(await ctx.upstream(params["exposure"]))
        if _digest(changes) != approval["changes_digest"]:
            raise EngineError("CONFLICT", "log updates differ from the approved changes; refusing to write")
        updated = []
        for ch in changes:
            e = _update_effect(ch, params.get("mode", "COMMIT"))
            async with _park_on_outage(ctx, self.endpoints["mcp-erp"]):
                r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
            updated.append({"submittal_id": ch["submittal_id"], "patch": ch["patch"], "applied": r.get("applied"),
                            "external_ref": r["external_ref"], "outcome": ch["outcome"]})
        return {"approval_hitl_id": approval["hitl_id"], "updated": updated}


class ReplyReport:
    node_type = "submittals.reply_report"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        exposure = await ctx.upstream(params["exposure"])
        applied = {u["submittal_id"] for u in (await ctx.upstream(params["log_update"]))["updated"]}
        items = [{"submittal_id": f["submittal_id"], "party": f["party"], "outcome": outcome(f, as_of=exposure["as_of_date"]),
                  "kind": f["kind"], "committed_date": f["committed_date"], "citation": f["citation"],
                  "exposure": f["exposure"], "log_updated": f["submittal_id"] in applied} for f in exposure["findings"]]
        resolved = {i["submittal_id"] for i in items if i["kind"] == "SUBMITTED" and i["log_updated"]}
        by_id = {i["submittal_id"]: i for i in items}
        # E6/F26: everything the chase covered that this reply loop did NOT close, with why (never silently dropped)
        open_items = []
        for c in exposure.get("chased", []):
            if c["submittal_id"] in resolved:
                continue
            it = by_id.get(c["submittal_id"])
            why = ("NO_REPLY" if it is None else "SUBMITTED_NOT_LOGGED" if it["kind"] == "SUBMITTED" else
                   "COMMITTED_DATE" if it["kind"] == "COMMITTED_DATE" else "UNCLEAR_REPLY")
            open_items.append({**c, "reason": why, "committed_date": it and it["committed_date"],
                               "citation": it and it["citation"], "exposure": it and it["exposure"]})
        exposed = [i for i in items if (i["exposure"] or {}).get("status") == "EXPOSED"]
        delta = max([(i["exposure"] or {}).get("project_finish_delta_days", 0) for i in exposed], default=0)
        return {"status": exposure["status"], "items": items, "rejected_replies": exposure["rejected"],
                "needs_human": sorted(i["submittal_id"] for i in items if i["outcome"] in ("ESCALATED", "STALE")),
                "resolved": sorted(resolved), "open_items": open_items,
                "schedule_exposure": {"exposed_submittals": sorted(i["submittal_id"] for i in exposed),
                                      "max_project_finish_delta_days": delta}}


def submittal_handlers(endpoints: dict[str, McpEndpoint]) -> dict[str, Any]:
    from amber_harness.construction import construction_handlers  # local: that module imports outbound too

    return {**{h.node_type: h for h in (ReadSubmittalContext(), SelectLateSubmittals(endpoints), ApproveFollowups(),
                                        SendFollowups(endpoints), StatusReport(), AwaitSubmittalReplies(),
                                        ReplyExposure(endpoints), ApproveLogUpdates(), UpdateSubmittalLog(endpoints),
                                        ReplyReport())}, **construction_handlers(endpoints)}
