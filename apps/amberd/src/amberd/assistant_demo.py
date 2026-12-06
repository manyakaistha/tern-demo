"""Scripted, deterministic chat provider for hosted demos (``AMBER_ASSISTANT_PROVIDER=demo``).

No model, no network, no key. Each reply is composed from the same scoped snapshot an LLM would receive, so every
fact it states comes from the live SQLite state (jobs, open requests, ledger rows). It answers a fixed set of
predecided prompts (see ``DEMO_PROMPTS``) and falls back to a short brief for anything else. Its output passes the
same schema validation, action allow-list and claim guard as a model reply (``assistant_api.turn``).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from amberd.assistant_actions import APPROVE

MODEL = "scripted-demo"

# Predecided prompts a visitor can tap. Labels are short; prompts are what the chat sends.
DEMO_PROMPTS: dict[str, dict[str, str]] = {
    "brief": {"label": "Brief me", "prompt": "Brief me on what needs attention"},
    "decisions": {"label": "Decisions waiting", "prompt": "What decisions are waiting for review?"},
    "why": {"label": "Why this supplier?", "prompt": "Why is this supplier recommended?"},
    "risks": {"label": "Flags and risks", "prompt": "What risks or flags did the specialists raise?"},
    "done": {"label": "What has Tern done?", "prompt": "What has Tern done?"},
    "changed": {"label": "What changed?", "prompt": "What has changed on this job?"},
    "approve": {"label": "Stage the award", "prompt": "Stage the award approval"},
}


def _money(value: Any) -> str:
    return f"${value:,.0f}" if isinstance(value, (int, float)) else "unknown"


def _date(value: Any) -> str:
    from datetime import date

    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError:
        return str(value)
    return f"{d:%b} {d.day}, {d.year}"


def _name(code: Any, names: dict[str, str]) -> str:
    return names.get(code, str(code)) if code else "unknown supplier"


def _award_requests(context: dict) -> list[dict]:
    return [r for r in context.get("requests", []) if r.get("trigger_type") == "IRREVERSIBLE_ACTION"]


def _has_award(context: dict) -> bool:
    return any((r.get("proposed_diff") or {}).get("recommended_vendor") for r in context.get("requests", []))


def _focus(context: dict) -> dict | None:
    """The request the page is about, else the open supplier award, else any approval, else the first request."""
    requests = context.get("requests", [])
    focus = (context.get("page_context") or {}).get("request_id")
    for r in requests:
        if focus and r.get("hitl_id") == focus:
            return r
    awards = [r for r in _award_requests(context) if ((r.get("proposed_diff") or {}).get("recommended_vendor"))]
    awards = awards or _award_requests(context)
    return awards[0] if awards else (requests[0] if requests else None)


def _suggest(*keys: str) -> list[dict[str, str]]:
    return [dict(DEMO_PROMPTS[k]) for k in keys][:4]


def _reply(text: str, sections=(), action_ids=(), suggestions=(), spoken: str | None = None) -> dict:
    return {
        "text": text,
        "sections": [{"heading": h, "body": b, "bullets": list(bl)} for h, b, bl in sections],
        "action_ids": list(action_ids),
        "suggestions": list(suggestions) or _suggest("brief", "decisions"),
        "spoken_summary": (spoken or text)[:300],
        "intents": [],
    }


def _intent(message: str) -> str:
    m = message.casefold()
    if APPROVE.match(message.strip()):
        return "approve"
    if "changed" in m or "revision" in m:
        return "changed"
    if re.search(r"\b(risks?|flags?|issues?|concerns?|problems?|blockers?|information)\b", m):
        return "risks"
    if re.search(r"\b(why|recommend\w*|compare|explain|evidence|supports?)\b", m):
        return "why"
    if re.search(r"\b(done|did|history|so far)\b", m):
        return "done"
    if re.search(r"\b(decision|waiting|review|pending|approval)\b", m):
        return "decisions"
    return "brief"


def _brief(context: dict, names: dict[str, str]) -> dict:
    jobs = context.get("jobs", [])
    if not jobs:
        return _reply(
            "There are no jobs yet. Open Demo mode and send Amber's first request to start one.",
            suggestions=_suggest("brief", "done"),
        )
    waiting = [j for j in jobs if j.get("open_requests")]
    bullets = [
        f"{j['goal_text']}: {j['status'].replace('_', ' ').lower()}"
        + (f", {j['open_requests']} open request(s)" if j.get("open_requests") else "")
        for j in jobs[:6]
    ]
    jobs_word = "job" if len(jobs) == 1 else "jobs"
    head = (
        f"{len(waiting)} of your {len(jobs)} {jobs_word} {'needs' if len(waiting) == 1 else 'need'} a decision from you."
        if waiting else f"None of your {len(jobs)} {jobs_word} need a decision right now."
    )
    sections = [("Jobs", "", bullets)]
    requests = context.get("requests", [])
    if requests:
        sections.append(("Needs review", "", [r.get("display_title") or r.get("title", "") for r in requests[:4]]))
    return _reply(
        head, sections,
        action_ids=[f"review:{r['hitl_id']}" for r in requests[:2]],
        suggestions=(_suggest("decisions", "why", "risks") if _has_award(context)
                     else _suggest("decisions", "done") if requests else _suggest("done", "changed")),
    )


def _decisions(context: dict, names: dict[str, str]) -> dict:
    requests = context.get("requests", [])
    if not requests:
        return _reply("Nothing is waiting for your review right now.", suggestions=_suggest("done", "changed"))
    bullets = [
        f"{r.get('display_title') or r.get('title')} ({str(r.get('severity', '')).lower()} priority)"
        for r in requests[:6]
    ]
    return _reply(
        f"{len(requests)} request(s) are waiting for your review.",
        [("Needs review", "Nothing moves until a person decides.", bullets)],
        action_ids=[f"review:{r['hitl_id']}" for r in requests[:3]],
        suggestions=_suggest("why", "risks", "approve"),
    )


def _why(context: dict, names: dict[str, str]) -> dict:
    ticket = _focus(context)
    diff = (ticket or {}).get("proposed_diff") or {}
    if not ticket or not diff.get("recommended_vendor"):
        return _brief(context, names)
    vendor = _name(diff["recommended_vendor"], names)
    rev = diff.get("recommended_rev")
    dates = diff.get("dates") or {}
    pct = diff.get("pct_of_budget_cap")
    head = (
        f"{vendor} is recommended at {_money(diff.get('recommended_price_usd'))}"
        + (f" (Revision {rev})" if rev else "")
        + (f", {pct:.0%} of the budget cap" if isinstance(pct, (int, float)) else "")
        + "."
    )
    compare = []
    for v in diff.get("verdicts", []):
        reasons = ", ".join(v.get("reasons") or []) or "meets every requirement"
        total = _money(v.get("leveled_total")) if v.get("leveled_total") is not None else "no price"
        status = "eligible" if v.get("eligible") else "not eligible"
        compare.append(f"{_name(v.get('vendor_id'), names)}: {total}, {status} ({reasons})")
    cheapest = diff.get("cheapest_leveled_vendor")
    body = ""
    if cheapest and cheapest != diff["recommended_vendor"]:
        body = (f"{_name(cheapest, names)} has the lowest comparison price but is not eligible; the recommendation "
                f"costs {_money(diff.get('premium_vs_cheapest_usd'))} more.")
    key_dates = []
    if dates.get("need_date"):
        key_dates.append(f"Equipment needed by {_date(dates['need_date'])}")
    if dates.get("planned_award_date"):
        key_dates.append(f"Planned award date {_date(dates['planned_award_date'])}")
    sections = [("How the suppliers compare", body, compare)]
    if key_dates:
        sections.append(("Dates", "", key_dates))
    return _reply(
        head, sections,
        action_ids=[f"review:{ticket['hitl_id']}"],
        suggestions=_suggest("risks", "approve", "changed"),
        spoken=head,
    )


def _risks(context: dict, names: dict[str, str]) -> dict:
    ticket = _focus(context)
    diff = (ticket or {}).get("proposed_diff") or {}
    bullets = [e["message"] for e in diff.get("escalations", []) if isinstance(e, dict) and e.get("message")]
    bullets += [f"Flag: {f}" for f in diff.get("flags", []) if isinstance(f, str)]
    if not bullets:
        return _reply("The specialists raised no open flags on the current requests.",
                      suggestions=_suggest("brief", "done"))
    return _reply(
        f"The specialists raised {len(bullets)} item(s) a person should see before the award.",
        [("Raised by the specialist checks", "Dollar and date checks run in plain code, not in the model.",
          bullets[:8])],
        action_ids=[f"review:{ticket['hitl_id']}"] if ticket else [],
        suggestions=_suggest("why", "approve", "changed"),
    )


def _done(context: dict, names: dict[str, str]) -> dict:
    details = context.get("details", {})
    bullets = []
    for detail in details.values():
        job = detail.get("job", {})
        nodes = Counter(n.get("status") for n in detail.get("nodes", []))
        ledger = Counter(f"{r.get('action')} ({str(r.get('status', '')).lower()})"
                         for r in detail.get("recent_actions", []))
        line = f"{job.get('goal_text', job.get('job_id'))}: {nodes.get('SUCCEEDED', 0)} of {sum(nodes.values())} steps finished"
        if ledger:
            line += "; ledger entries: " + ", ".join(f"{n} x {k}" for k, n in ledger.most_common(4))
        bullets.append(line)
    if not bullets:
        return _brief(context, names)
    return _reply(
        "Here is the recorded work, read from the job ledger.",
        [("Recorded work", "Each outside action has one ledger entry, so it can happen only once.", bullets)],
        suggestions=_suggest("decisions", "changed", "risks"),
    )


def _changed(context: dict, names: dict[str, str]) -> dict:
    bullets = []
    for detail in context.get("details", {}).values():
        stale = [n["node_id"] for n in detail.get("nodes", []) if n.get("status") in ("STALE", "PENDING")]
        superseded = [r.get("title") for r in detail.get("recent_reviews", []) if r.get("status") == "SUPERSEDED"]
        if superseded:
            bullets.append("Replaced by a newer review: " + "; ".join(t for t in superseded if t))
        if stale:
            bullets.append(f"{len(stale)} step(s) are re-running or waiting: " + ", ".join(stale[:6]))
    if not bullets:
        return _reply(
            "Nothing has been invalidated yet. When a supplier sends a revised quote, only the steps that read it "
            "re-run, and older approvals are retired.",
            suggestions=_suggest("why", "done"),
        )
    return _reply(
        "A revised quote changed the inputs, so only the affected steps were redone.",
        [("What changed", "", bullets[:8])],
        suggestions=_suggest("why", "decisions", "approve"),
    )


def _approve(context: dict, names: dict[str, str], message: str = "") -> dict:
    awards = _award_requests(context)
    focus = _focus(context)
    if "award" not in message.casefold() and len(awards) > 1 and not (context.get("page_context") or {}).get(
            "request_id"):
        focus = None  # several approvals are open and the message does not say which one
    target = focus if focus in awards else (awards[0] if len(awards) == 1 else None)
    allowed = {a.get("id") for a in context.get("actions", [])}
    if target is None or f"approve:{target['hitl_id']}" not in allowed:
        return _reply(
            "There is no single award request ready to stage. Ask which decisions are waiting first.",
            suggestions=_suggest("decisions", "brief"),
        )
    title = target.get("display_title") or target.get("title")
    return _reply(
        f"Here is the review for {title}. Nothing is approved until you type confirm or tap Confirm.",
        action_ids=[f"approve:{target['hitl_id']}"],
        suggestions=_suggest("why", "risks"),
        spoken="Here is the review. A spoken confirm never approves spending; type or tap Confirm.",
    )


_HANDLERS = {"brief": _brief, "decisions": _decisions, "why": _why, "risks": _risks, "done": _done,
             "changed": _changed, "approve": _approve}


def demo_reply(message: str, context: dict) -> dict:
    names = context.get("supplier_names") or {}
    intent = _intent(message)
    if intent == "approve":
        return _approve(context, names, message)
    return _HANDLERS[intent](context, names)
