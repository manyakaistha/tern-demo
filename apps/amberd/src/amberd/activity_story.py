"""The plain-English story of a job, for the Activity page: where it is, what is done, and whether it needs a person.

``activity.py`` serves the exhaustive step tree (every node, tool call, millisecond). This module folds that same tree into
what a non-technical manager reads: a short list of **phases** (the job's journey), the **outcomes** inside each phase
("Sent quote requests to 4 vendors"), and one **headline** sentence ("Waiting on you: approve the award to Cobalt").

Nothing here is invented. Phase status comes from node status, outcome counts from the nodes that ran, and the few named
facts (vendor names, the need date, the recommended vendor) from the node outputs the engine persisted
(:func:`read_facts`). A fact that is missing simply drops its detail from the sentence.

THE PHASE MAPPING lives in :data:`PHASE_PLANS` (one row per job template under ``config/templates``): node-id key ->
phase. A job type with no row, or a node the row does not name, falls back to :func:`_generic_plan` /
"same phase as the step before it", so a new template still gets a sensible stepper without touching this file.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, NamedTuple


class Phase(NamedTuple):
    id: str
    label: str
    keys: tuple[str, ...]  # node-id keys (the text before the first ":") that belong to this phase


# --- the mapping: job template -> ordered phases -> node keys (see config/templates/<job_type>.yaml) ----------------------
PHASE_PLANS: dict[str, tuple[Phase, ...]] = {
    "procure_package": (
        Phase("gather", "Gather project info", ("await_context", "project_context", "need_date", "allowances", "spec")),
        Phase("vendors", "Find vendors & send RFQs", ("directory", "hitl_plan", "rfq_send")),
        Phase("quotes", "Collect quotes", ("await_quote", "remind_gate", "remind", "await_quote_2", "await_quote_final")),
        Phase("compare", "Compare & check specs", ("quote", "schedule_risk", "level_bids", "recommend")),
        Phase("approval", "Your approval", ("hitl_award",)),
        Phase("po", "Draft the PO", ("po_draft",)),
    ),
    "rfq_round": (
        Phase("approve", "Approve the request", ("hitl_plan",)),
        Phase("send", "Send quote requests", ("rfq_send",)),
        Phase("wait", "Wait for quotes", ("await_quotes",)),
        Phase("collect", "Collect the quotes", ("collate_quotes",)),
    ),
    "amend_po": (
        Phase("evidence", "Gather the evidence", ("await_evidence",)),
        Phase("approval", "Your approval", ("amend_approval",)),
        Phase("amend", "Amend the PO", ("amend",)),
    ),
    "chase_late_submittals": (
        Phase("gather", "Gather project info", ("await_context", "directory", "parties", "need_date", "window")),
        Phase("find", "Find late submittals", ("late",)),
        Phase("approve_followups", "Approve follow-ups", ("hitl_followups",)),
        Phase("chase", "Chase the contacts", ("chase", "report")),
        Phase("replies", "Read replies & check schedule", ("replies", "exposure")),
        Phase("approve_log", "Approve log update", ("hitl_log",)),
        Phase("log", "Update the log", ("log_update", "reply_report")),
    ),
}

DONE_SUMMARY = {  # (headline sentence, short form for the history line)
    "procure_package": ("purchase order drafted", "PO drafted"),
    "rfq_round": ("quotes collected", "quotes collected"),
    "amend_po": ("purchase order amended", "PO amended"),
    "chase_late_submittals": ("follow-ups sent and the log updated", "follow-ups sent"),
}

# What Tern is doing while a step runs: "Tern is <phrase>."
DOING = {
    "await_context": "waiting for the project documents", "directory": "looking up qualified vendors",
    "need_date": "checking the required delivery date", "allowances": "reading the pricing allowances",
    "spec": "reading the specification", "project_context": "checking the project requirements",
    "rfq_send": "sending quote requests to vendors", "remind_gate": "deciding whether vendors need a reminder",
    "remind": "sending reminders to vendors", "quote": "reading the vendor quotes and checking them against the specification",
    "schedule_risk": "checking delivery dates against the deadline", "level_bids": "comparing the bids side by side",
    "recommend": "working out which vendor to recommend", "po_draft": "drafting the purchase order",
    "parties": "finding the responsible contacts", "window": "checking the follow-up window", "late": "finding the late submittals",
    "chase": "sending follow-ups", "report": "summarizing the follow-ups", "replies": "reading the replies",
    "exposure": "assessing the schedule impact", "log_update": "updating the submittal log", "reply_report": "summarizing the replies",
    "collate_quotes": "collecting the quotes", "amend": "amending the purchase order",
}
WAITING_FOR = {  # a node that waits on the outside world (not a decision)
    "await_context": "the project documents", "await_quotes": "vendors to send their quotes", "await_evidence": "supporting evidence",
}
NEEDS_YOU = {  # a decision that is waiting: "Waiting on you: <phrase>."
    "hitl_plan": "approve sending the quote requests", "hitl_followups": "approve the follow-up messages",
    "hitl_log": "approve the submittal log update", "amend_approval": "approve the purchase order change",
}
QUOTE_WAITS = ("await_quote", "await_quote_2", "await_quote_final")
DECISION_PREFIX = "Your decision: "


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _nice_date(iso: str | None) -> str | None:
    try:
        d = datetime.strptime(str(iso)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return f"{d:%b} {d.day}, {d.year}"


def _money(value: Any) -> str | None:
    return f"${value:,.0f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _node_key(step: dict[str, Any]) -> str:
    return str(step["meta"].get("node_id") or step["id"].removeprefix("node:")).split(":")[0]


def _clean(label: str) -> str:
    return label.split(" · ")[0]


def _bare(name: str) -> str:
    """A vendor name without the sample-data marker (the page shows that marker once, not four times in a list)."""
    return re.sub(r"\s*\(SYNTHETIC\)", "", name)


def _sentence(text: str) -> str:
    return text if text.endswith((".", "!", "?")) else text + "."


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _is_approval(node: dict[str, Any]) -> bool:
    kind = str(node["meta"].get("node_type") or "")
    return "approval" in kind or kind.startswith("hitl") or _node_key(node).startswith("hitl")


# --- facts: the few names and numbers that live in node outputs ----------------------------------------------------------
FACT_NODES = ("directory", "need_date", "project_context", "recommend", "quote")


def fact_refs(node_rows: dict[str, Any]) -> dict[str, str]:
    """node id -> output blob ref, for the succeeded nodes whose output carries a fact the story quotes."""
    return {nid: row["output_ref"] for nid, row in node_rows.items()
            if nid.split(":")[0] in FACT_NODES and row["status"] == "SUCCEEDED" and row["output_ref"]}


async def read_facts(refs: dict[str, str], blob_json: Callable[[str | None], Awaitable[Any]]) -> dict[str, Any]:
    """Read those blobs defensively: a missing or reshaped output just means that fact is absent."""
    facts: dict[str, Any] = {"vendors": {}, "need_date": None, "scope_items": None, "recommended": None, "verdicts": {}}
    for nid, ref in refs.items():
        body = await blob_json(ref)
        if not isinstance(body, dict):
            continue
        key = nid.split(":")[0]
        if key == "directory":
            for v in (body.get("result") or {}).get("vendors") or []:
                if isinstance(v, dict) and isinstance(v.get("vendor_id"), str) and isinstance(v.get("legal_name"), str):
                    facts["vendors"][v["vendor_id"]] = v["legal_name"]
        elif key == "need_date":
            facts["need_date"] = _nice_date((body.get("result") or {}).get("need_date"))
        elif key == "project_context" and isinstance(body.get("scope_items"), list):
            facts["scope_items"] = len(body["scope_items"])
        elif key == "recommend" and isinstance(body.get("recommended_vendor"), str):
            facts["recommended"] = {"vendor_id": body["recommended_vendor"], "total_usd": body.get("recommended_total_usd")}
        elif key == "quote":
            verdict = (body.get("compliance") or {}).get("verdict")
            if isinstance(verdict, str):
                facts["verdicts"][nid] = verdict
    return facts


# --- phases ------------------------------------------------------------------------------------------------------------
def _generic_plan(nodes: list[dict[str, Any]]) -> tuple[tuple[Phase, ...], dict[str, str]]:
    """Unknown job type: split the nodes (in the order they run) at every approval. Runs of work between approvals become
    "Get started / Do the work / Wrap up"; each approval is its own "Your approval" phase."""
    runs: list[tuple[str, list[str]]] = []  # (kind, node ids)
    for n in nodes:
        kind = "approval" if _is_approval(n) else "work"
        nid = str(n["meta"].get("node_id") or n["id"])
        if runs and runs[-1][0] == kind == "work":
            runs[-1][1].append(nid)
        else:
            runs.append((kind, [nid]))
    work = [i for i, r in enumerate(runs) if r[0] == "work"]
    phases, by_node = [], {}
    for i, (kind, ids) in enumerate(runs):
        if kind == "approval":
            label = "Your approval"
        elif len(work) == 1:
            label = "Do the work"
        else:
            label = "Get started" if i == work[0] else "Wrap up" if i == work[-1] else "Do the work"
        phases.append(Phase(f"p{i}", label, ()))
        by_node.update({nid: f"p{i}" for nid in ids})
    return tuple(phases), by_node


def _assign(job_type: str | None, nodes: list[dict[str, Any]]) -> tuple[tuple[Phase, ...], dict[str, str]]:
    """The phase list for this job, and node id -> phase id for every node."""
    plan = PHASE_PLANS.get(job_type or "")
    if plan is None:
        return _generic_plan(nodes)
    by_key = {k: p.id for p in plan for k in p.keys}
    by_node: dict[str, str] = {}
    last = plan[0].id
    for n in nodes:  # a node the plan does not name joins the phase of the step before it
        nid = str(n["meta"].get("node_id") or n["id"])
        last = by_node[nid] = by_key.get(_node_key(n), last)
    return plan, by_node


def _phase_status(nodes: list[dict[str, Any]], job_status: str) -> str:
    states = [n["status"] for n in nodes]
    if any(s == "failed" for s in states):
        return "failed"
    if all(s == "done" for s in states):
        return "done"
    if any(s == "cancelled" and n["started_at"] for s, n in zip(states, nodes)):
        return "stopped"
    if job_status == "CANCELLED":
        return "upcoming" if not any(s == "done" for s in states) else "stopped"
    if any(s in ("running", "waiting") for s in states) or any(s == "done" for s in states):
        return "current"
    return "upcoming"


# --- outcomes ----------------------------------------------------------------------------------------------------------
class Group(NamedTuple):
    key: str
    nodes: list[dict[str, Any]]  # every node of this key (a for_each step has one per vendor)

    @property
    def done(self) -> list[dict[str, Any]]:
        return [n for n in self.nodes if n["status"] == "done"]

    @property
    def total(self) -> int:
        return len(self.nodes)

    def decision(self) -> str:
        """What a person decided on this step: approved, declined or edited (the ticket child's recorded outcome)."""
        text = " ".join(str(c.get("detail") or "") for n in self.nodes for c in n["children"] if c["kind"] == "approval")
        return "declined" if "Declined" in text else "edited" if "with changes" in text else "approved"


Outcome = tuple[str, str | None]  # (sentence, optional second line)


def _rule(g: Group, f: dict[str, Any], docs: int) -> Outcome | None:
    k, n, total = g.key, len(g.done), g.total
    vendors: dict[str, str] = f["vendors"]
    if k == "await_context":
        return (f"Received {_plural(docs, 'project document')}" if docs else "Received the project documents", None)
    if k == "directory":
        names = ", ".join(_bare(_clean(x)) for x in vendors.values())
        return (f"Found {_plural(len(vendors), 'qualified vendor')}" if vendors else "Found the qualified vendors", names or None)
    if k == "need_date":
        return (f"Confirmed the delivery deadline: {f['need_date']}" if f["need_date"] else "Confirmed the required delivery date", None)
    if k == "allowances":
        return ("Read the pricing allowances", None)
    if k == "spec":
        return ("Read the specification", None)
    if k == "project_context":
        scope = f["scope_items"]
        return ("Checked the project requirements", f"{_plural(scope, 'scope item')} to compare across quotes" if scope else None)
    if k in ("hitl_plan", "amend_approval", "hitl_followups", "hitl_log", "hitl_award"):
        what = {"hitl_plan": "Quote requests", "amend_approval": "Change", "hitl_followups": "Follow-ups",
                "hitl_log": "Log update", "hitl_award": "Award"}[k]
        return (f"{what} {g.decision()}", None)
    if k == "rfq_send":
        return (f"Sent quote requests to {'all ' if n == total and total > 1 else ''}{_plural(n, 'vendor')}"
                if n == total else f"Sent quote requests to {n} of {_plural(total, 'vendor')}", None)
    if k == "remind":
        return (f"Sent a reminder to {_plural(n, 'vendor')} that had not replied", None)
    if k == "await_quote_final":
        return (f"Received quotes from {'all ' if n == total and total > 1 else ''}{_plural(n, 'vendor')}"
                if n == total else f"Received quotes from {n} of {_plural(total, 'vendor')}", None)
    if k == "quote":
        verdicts = [v for nid, v in f["verdicts"].items() if nid in {x["meta"].get("node_id") for x in g.done}]
        ok = sum(1 for v in verdicts if v.startswith("COMPLIANT"))
        bad = sum(1 for v in verdicts if v.startswith("NON_"))
        other = len(verdicts) - ok - bad  # e.g. PARTIAL: neither a pass nor a fail, so say so rather than drop it
        parts = [f"{ok} {'meets' if ok == 1 else 'meet'} the specification"] if ok else []
        parts += [f"{bad} {'does' if bad == 1 else 'do'} not"] if bad else []
        parts += [f"{other} partly {'meets' if other == 1 else 'meet'} it"] if other else []
        unchecked = n - len(verdicts)  # a quote whose saved output carries no verdict: say so, so the counts add up
        parts += [f"{unchecked} {'has' if unchecked == 1 else 'have'} no verdict recorded"] if verdicts and unchecked > 0 else []
        line = ", ".join(parts) if verdicts else None
        return (f"Read {_plural(n, 'quote')} and checked {'it' if n == 1 else 'them'} against the specification", line)
    if k == "schedule_risk":
        return (f"Checked delivery dates for {_plural(n, 'vendor')}", f"Against the {f['need_date']} deadline" if f["need_date"] else None)
    if k == "level_bids":
        return ("Compared the bids side by side", None)
    if k == "recommend":
        rec = f["recommended"]
        if rec:
            name = _clean(vendors.get(rec["vendor_id"], "")) or None
            price = _money(rec.get("total_usd"))
            if name:
                return (f"Recommended {name}" + (f" at {price}" if price else ""), None)
        return ("Worked out a recommended vendor", None)
    if k == "po_draft":
        return ("Drafted the purchase order", "Nothing has been sent to the vendor yet")
    if k == "chase":
        mails = sum(1 for x in g.done for c in x["children"] if c["kind"] == "effect")
        return (f"Sent {_plural(mails, 'follow-up')}" if mails else "Sent the follow-ups", None)
    fixed = {"parties": "Found the responsible contacts", "window": "Checked the follow-up window", "late": "Found the late submittals",
             "report": "Summarized the follow-ups", "replies": "Read the replies", "exposure": "Assessed the schedule impact",
             "log_update": "Updated the submittal log", "reply_report": "Summarized the replies",
             "await_quotes": "Vendors sent their quotes", "collate_quotes": "Collected the quotes",
             "await_evidence": "Received the supporting evidence", "amend": "Amended the purchase order"}
    if k in fixed:
        return (fixed[k], None)
    if k in ("await_quote", "await_quote_2", "remind_gate"):
        return None  # covered by "Received quotes" / "Sent a reminder"
    return (f"Completed: {_clean(g.nodes[0]['label'])}", None)  # an unknown step still shows, in its own plain-language label


def _outcomes(nodes: list[dict[str, Any]], facts: dict[str, Any], docs: int, interrupted: set[str], order: tuple[str, ...]) -> list[dict[str, Any]]:
    groups: dict[str, Group] = {}
    for n in nodes:
        k = _node_key(n)
        groups.setdefault(k, Group(k, [])).nodes.append(n)
    out = []
    for g in groups.values():
        if g.done:
            said = _rule(g, facts, docs)
            if said:
                at = max((x["ended_at"] or x["started_at"] or "" for x in g.done), default="") or None
                start = min((x["started_at"] for x in g.done if x["started_at"]), default=None)
                took = _ms_between(start, at)
                out.append({"key": g.key, "text": said[0], "detail": said[1], "at": at, "status": "done", "took_ms": took})
        for n in g.nodes:
            if n["status"] == "failed":
                out.append({"key": g.key, "text": f"Could not finish: {_clean(n['label'])}", "detail": n["detail"], "at": n["ended_at"] or n["started_at"],
                            "status": "failed", "took_ms": None})
            elif n["status"] == "cancelled" and (n["meta"].get("node_id") in interrupted):
                out.append({"key": g.key, "text": f"Stopped part-way: {_clean(n['label'])}", "detail": None, "at": n["ended_at"] or n["started_at"],
                            "status": "stopped", "took_ms": None})
    # The order the template runs the steps in reads like a story; steps the plan does not name follow, by time.
    out.sort(key=lambda o: (order.index(o["key"]) if o["key"] in order else len(order), o["at"] or "9"))
    for o in out:
        del o["key"]
    return out


def _ms_between(a: str | None, b: str | None) -> int | None:
    try:
        x, y = datetime.fromisoformat(str(a).replace("Z", "+00:00")), datetime.fromisoformat(str(b).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(int((y - x).total_seconds() * 1000), 0)


# --- the headline ------------------------------------------------------------------------------------------------------
def _open_decision(nodes: list[dict[str, Any]], facts: dict[str, Any]) -> dict[str, Any] | None:
    """The first decision that is waiting on a person: its node key, ticket id, and a phrase for 'Waiting on you: …'."""
    for n in nodes:
        for c in n["children"]:
            if c["kind"] == "approval" and c["status"] == "waiting":
                key = _node_key(n)
                title = str(c["label"]).removeprefix(DECISION_PREFIX)
                phrase = NEEDS_YOU.get(key)
                if key == "hitl_award":
                    rec = facts["recommended"]
                    name = _clean(facts["vendors"].get(rec["vendor_id"], "")) if rec else ""
                    phrase = f"approve the award to {name}" if name else _lower_first(title)
                return {"text": phrase or _lower_first(title), "hitl_id": c["meta"].get("hitl_id"), "node": key}
    return None


def _quotes_in(nodes: list[dict[str, Any]]) -> tuple[int, int]:
    final = [n for n in nodes if _node_key(n) == "await_quote_final"]
    return sum(1 for n in final if n["status"] == "done"), len(final)


def _headline(job: dict[str, Any], nodes: list[dict[str, Any]], facts: dict[str, Any], needs_you: dict[str, Any] | None,
              short: tuple[str, str] | None) -> dict[str, Any]:
    status = job["status"]
    cancel = job.get("cancellation")
    if status == "CANCELLED":
        by_user = bool(cancel and cancel.get("killed_by") == "user")
        return {"kind": "stopped", "text": "Stopped by you" if by_user else "This job was cancelled", "at": cancel and cancel.get("at"),
                "reason": cancel and cancel.get("reason")}
    if status == "SUCCEEDED":
        return {"kind": "done", "text": f"Done: {short[0] if short else 'all steps finished'}.", "at": job.get("ended_at")}
    if status == "FAILED":
        bad = next((n for n in nodes if n["status"] == "failed"), None)
        return {"kind": "failed", "text": f"Something went wrong{': ' + _lower_first(_clean(bad['label'])) if bad else ''}. Tern stopped here.",
                "at": job.get("ended_at")}
    if status == "BUDGET_EXCEEDED":
        return {"kind": "paused", "text": "Paused: this job reached its spending limit.", "at": job.get("ended_at")}
    running = [n for n in nodes if n["status"] == "running"]
    if running:
        cur = job.get("current") or {}
        pick = next((n for n in running if cur.get("step_id") == n["id"] or any(c["id"] == cur.get("step_id") for c in n["children"])),
                    max(running, key=lambda n: n["started_at"] or ""))
        phrase = DOING.get(_node_key(pick))
        if _node_key(pick) in QUOTE_WAITS:
            phrase = "waiting for vendor quotes"
        return {"kind": "running", "text": f"Tern is {phrase or 'working on the next step'}.", "at": None}
    if needs_you:
        return {"kind": "needs_you", "text": _sentence(f"Waiting on you: {needs_you['text']}"), "at": None}
    waiting = [n for n in nodes if n["status"] == "waiting"]
    if waiting:
        key = _node_key(waiting[0])
        if key in QUOTE_WAITS or key == "await_quote_final":
            got, total = _quotes_in(nodes)
            return {"kind": "waiting", "text": f"Waiting on vendors: {got} of {total} quotes received." if total else "Waiting on vendors to reply.", "at": None}
        what = WAITING_FOR.get(key)
        return {"kind": "waiting", "text": f"Waiting for {what}." if what else "Waiting for a reply.", "at": None}
    return {"kind": "running", "text": "Tern is getting the next step ready.", "at": None}


# --- the story ---------------------------------------------------------------------------------------------------------
def build_story(job: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """``job`` is one entry of the activity payload (steps already carry vendor names); returns ``{headline, needs_you, phases, summary}``."""
    steps = job["steps"]
    nodes = [s for s in steps if s["kind"] == "node"]
    docs = sum(1 for s in steps if s["kind"] == "system" and s["meta"].get("event_type") == "ARTIFACT_INGESTED"
               and not str(s["detail"] or "").startswith("quote:"))
    plan, by_node = _assign(job.get("job_type"), nodes)
    interrupted = {i["node_id"] for i in (job.get("cancellation") or {}).get("interrupted", [])}
    needs_you = _open_decision(nodes, facts) if job["status"] not in ("CANCELLED", "SUCCEEDED", "FAILED") else None
    short = DONE_SUMMARY.get(job.get("job_type") or "")
    phases = []
    for p in plan:
        members = [n for n in nodes if by_node.get(str(n["meta"].get("node_id") or n["id"])) == p.id]
        if not members:
            continue  # a phase none of this job's nodes belong to is not part of its journey
        status = _phase_status(members, job["status"])
        waiting_on_you = bool(needs_you) and any(_node_key(n) == needs_you["node"] for n in members)
        phases.append({"id": p.id, "label": p.label, "status": status, "needs_you": waiting_on_you,
                       "done": sum(1 for n in members if n["status"] == "done"), "total": len(members),
                       "outcomes": _outcomes(members, facts, docs, interrupted, p.keys)})
    focus = next((p for p in phases if p["status"] in ("current", "failed", "stopped")), None) or \
        next((p for p in phases if p["status"] == "upcoming"), None)
    if needs_you:
        focus = next((p for p in phases if p["needs_you"]), focus)
    for p in phases:
        p["focus"] = p is focus
    return {"headline": _headline(job, nodes, facts, needs_you, short), "needs_you": needs_you, "phases": phases,
            "summary": short[1] if short else "finished"}
