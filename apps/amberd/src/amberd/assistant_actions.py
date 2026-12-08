"""Bind assistant decisions to the exact packet and recheck inside the HITL write."""

import asyncio
import json
import re
from contextvars import ContextVar
from datetime import date

from amber_harness import core, receipts
from amber_harness.clock import iso
from amber_harness.completion import completion
from amber_harness.engine import _deferred_plan
from amber_harness.events import canonical, sha256_hex
from amber_harness.planner.adaptive import deferred_intake_planner

from amberd import assistant_store as state
from amberd.assistant_outcomes import format_usd

CONFIRM = re.compile(r"(?:confirm|yes,? approve|approve it)[.!]?", re.IGNORECASE)
_DELEGATE = re.compile(
    r"(?:please\s+)?(?:(?:handle it|do it end to end)(?:\s*(?::|,)\s*|\s+and\s+)|go ahead(?:\s+and\s+|,\s*))(?P<instruction>.+)",
    re.IGNORECASE | re.DOTALL,
)
_NEGATION = re.compile(
    r"\?|\b(?:not|never|wait|hold|unless|no|without|stop|cancel)\b|\b\w+n['’]t\b",
    re.IGNORECASE,
)


def delegated_instruction(message):
    message = message.strip()
    match = _DELEGATE.fullmatch(message)
    return match["instruction"] if match and not _NEGATION.search(message) else ""


def delegates_start(instruction, binding):
    match = re.fullmatch(r"start(?: a job)?\s*:\s*(.+)", instruction, re.IGNORECASE | re.DOTALL)
    # A start-job card can carry planner overrides. Keep auto-start limited to
    # the literal goal so parsed or defaulted overrides require a deliberate tap.
    return bool(match and match[1].strip() == binding["goal"] and not binding["goal_overrides"])


def delegates_answer(instruction, patch):
    field, value = next(iter(patch.items()))
    match = re.fullmatch(
        rf"(?:(?:answer|submit)\s+)?{re.escape(field)}\s*:\s*(.+)",
        instruction, re.IGNORECASE | re.DOTALL,
    )
    if not match or answer_patch(instruction, field) != patch:
        return False
    values = value if isinstance(value, list) else [value]
    return all(str(item) in match[1] for item in values)


APPROVE = re.compile(r"(?:please\s+)?(?:(?:stage|prepare)\b.*\b(?:approv\w*|award)\b|approve\b)", re.IGNORECASE)
ACTION_BODY_LIMIT = 16_000
RESOLUTION_GUARD = ContextVar("assistant_resolution_guard", default=None)


def stale():
    return core.EngineError("STALE", "The review changed. Request a fresh review before confirming.")


def ticket_binding(c, ticket):
    node = c.execute(
        "SELECT status FROM dag_nodes WHERE job_id=? AND node_id=?", (ticket["job_id"], ticket["node_id"])
    ).fetchone()
    job = core.job_row(c, ticket["job_id"])
    if (ticket["status"] != "OPEN" or job["status"] == "CANCELLED"
            or (node and node["status"] in ("STALE", "CANCELLED"))
            or not core.reads_current(c, ticket["job_id"], ticket["node_id"])):
        return None
    evidence = [
        ticket[key] for key in ("title", "question", "options", "proposed_diff", "citation_ids", "context_ref")
    ]
    evidence.extend([
        job["plan_version"], job["goal_spec"],
        receipts.evidence_revision(c, ticket["job_id"], ticket["node_id"]),
    ])
    return {
        "request_id": ticket["hitl_id"], "job_id": ticket["job_id"],
        "nonce": ticket["decision_nonce"], "evidence_hash": sha256_hex(canonical(evidence)),
    }


def checked_ticket(c, binding):
    row = c.execute("SELECT * FROM hitl_requests WHERE hitl_id=?", (binding["request_id"],)).fetchone()
    if row is None or ticket_binding(c, row) != {key: binding[key] for key in (
        "request_id", "job_id", "nonce", "evidence_hash",
    )}:
        raise stale()
    return row


async def resolve_hitl(engine, **args):
    """Registered HITL tool implementation, including the optional assistant transaction guard."""
    guard = RESOLUTION_GUARD.get()
    if guard is None:
        return await engine.resolve_hitl(**args)

    owner, thread_id, action_id, binding, typed, *auto = guard
    deferred = await engine.store.read(lambda c: _deferred_plan(c, args["hitl_id"]))
    planner = engine.intake_planner
    if deferred is not None:
        planner = deferred_intake_planner(
            deferred, engine.authority_gate(job_id=binding["job_id"], actor=args["resolved_by"])
        )

    def resolve(c):
        row = state.action_row(c, owner, thread_id, action_id)
        action = json.loads(row["action"])
        expected = "confirming" if typed else "staged"
        if row["state"] == "done" or (action["money"] and row["state"] != expected):
            raise core.EngineError("STALE_NONCE", "Confirmation is no longer pending")
        if typed and state.pending_money(c, owner, thread_id):
            raise core.EngineError("STALE_NONCE", "There must be exactly one pending confirmation")
        try:
            ticket = checked_ticket(c, binding)
        except core.EngineError as exc:
            if exc.code != "STALE":
                raise
            raise core.EngineError("STALE_NONCE", str(exc)) from exc
        now = iso(engine.clock.now())
        result = core.resolve_hitl(
            c, **args, now=now, intake_planner=planner,
            known_types=set(engine.handlers), side_effecting_types=engine.side_effecting_types(),
        )
        dispatch = [dict(r) for r in c.execute(
            """SELECT receipt_id, effect_node_id, request_hash FROM dispatch_receipts
               WHERE hitl_id=? ORDER BY receipt_id""", (args["hitl_id"],)
        )]
        receipt = {
            **result, "receipt_id": action_id, "action_id": action_id,
            "kind": action["kind"], "dispatch_receipts": dispatch, "recorded_at": now,
        }
        if auto and auto[0]:  # Unrestricted mode executed this without a typed/tapped confirmation
            receipt.update(auto_approved=True, resolved_by=args["resolved_by"])
        c.execute("UPDATE assistant_actions SET state='done', receipt=? WHERE id=?",
                  (json.dumps(receipt), action_id))
        effects = _effects(_packet(ticket))
        draft = None
        if result["status"] == "APPROVED" and len(effects) == len(dispatch) == 1:
            effect = effects[0]
            if (effect["connector"], effect["action"], effect["mode"]) == ("erp", "create_po_draft", "DRAFT"):
                draft = effect["args"]
        return result, receipt, draft

    result, receipt, draft = await engine._tx(resolve)
    if draft is not None:
        await observe_draft(engine, receipt, draft)
    return result


async def observe_draft(engine, receipt, args):
    """Give the scheduler a short window to commit the exact draft this approval released."""
    job_id = receipt["job_id"]
    dispatch_id = receipt["dispatch_receipts"][0]["receipt_id"]

    def observe(c):
        row = c.execute(
            """SELECT l.external_ref, l.response_json, l.committed_at
               FROM dispatch_receipts d JOIN idempotency_ledger l ON l.idem_key=d.consumed_idem_key
               WHERE d.receipt_id=? AND l.job_id=d.job_id AND l.node_id=d.effect_node_id
                 AND l.request_hash=d.request_hash AND l.status='COMMITTED'
                 AND l.connector='erp' AND l.action='create_po_draft' AND l.mode='DRAFT'""",
            (dispatch_id,),
        ).fetchone()
        if row is None:
            return False
        response = json.loads(row["response_json"] or "{}")
        number = response.get("po_number") or row["external_ref"]
        orders = completion(c, job_id)["domain"]["purchase_orders"]
        if not number or not any(o["po_number"] == number and o["reached"] == "DRAFTED" for o in orders):
            return True
        directory = c.execute(
            "SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id='directory' AND status='SUCCEEDED'",
            (job_id,),
        ).fetchone()
        supplier = None
        if directory and directory["output_ref"]:
            try:
                data = json.loads(engine.store.blobs.get(directory["output_ref"]))
                supplier = next((v.get("legal_name") for v in data.get("result", {}).get("vendors", [])
                                 if v.get("vendor_id") == args.get("vendor_id")), None)
            except (OSError, ValueError, RuntimeError):
                # The committed draft still stands if the supplier directory can't be read.
                pass
        receipt["purchase_order_draft"] = {
            "po_number": number, "supplier": supplier, "amount_usd": args.get("amount_usd"),
            "recorded_at": row["committed_at"],
        }
        c.execute("UPDATE assistant_actions SET receipt=? WHERE id=?",
                  (json.dumps(receipt), receipt["action_id"]))
        return True

    deadline = asyncio.get_running_loop().time() + 2
    while not await engine.store.tx(observe):
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.1)


_ANSWER_FIELDS = frozenset({
    "package_id", "spec_section", "budget_cap_usd", "order_by_date",
    "required_on_site_date", "vendor_pool",
})


def answer_patch(message, field):
    if field not in _ANSWER_FIELDS:
        return None
    match = re.search(rf"\b{re.escape(field)}\s*:\s*([^\r\n;]+)", message, re.IGNORECASE)
    if not match:
        return None
    raw = match[1].strip()
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    if field == "budget_cap_usd":
        if type(value) is not int or value <= 0:
            return None
    elif field == "vendor_pool":
        if value == "PREQUALIFIED":
            return {field: value}
        if not isinstance(value, list) or not value or len(value) > 32:
            return None
        if any(not isinstance(item, str) or not 0 < len(item) <= 200 for item in value):
            return None
    elif not isinstance(value, str) or not 0 < len(value) <= 300:
        return None
    return {field: value}


def plain_summary(text):
    text = re.sub(r"[#*`_\[\]<>]", "", " ".join(text.split()))
    sentences = re.split(r"(?<=[.!?])\s+", text, maxsplit=2)
    return " ".join(state.short(sentence, 140) for sentence in sentences[:2]).strip()


_REV = re.compile(r"\b[Rr]ev\.?\s+([A-Z]|\d+)\b")


def format_date(value):
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = date.fromisoformat(raw[:10])
    except ValueError:
        return raw
    return f"{parsed:%b} {parsed.day}, {parsed:%Y}"


def humanize_text(text, names=None):
    if not isinstance(text, str) or not text:
        return text
    out = _REV.sub(r"Revision \1", text)
    for code, display in sorted((names or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        if code and display:
            out = re.sub(rf"(?<![A-Za-z0-9_-]){re.escape(code)}(?![A-Za-z0-9_-])", display, out)
    return out


def _packet(ticket):
    raw = ticket.get("proposed_diff") if hasattr(ticket, "get") else ticket["proposed_diff"]
    if isinstance(raw, dict):
        return raw
    return json.loads(raw or "null")


def _effects(packet):
    if not isinstance(packet, dict):
        return []
    return [effect for effect in (packet.get("effects") or []) if isinstance(effect, dict)]


def money_consequence(ticket):
    effects = _effects(_packet(ticket))
    if not effects:
        return "Approve this request and release the steps listed in the review."
    actions = {(e.get("connector"), e.get("action"), e.get("mode")) for e in effects}
    has_mail = any(e.get("connector") in ("email", "gmail", "outlook") for e in effects)
    if actions == {("erp", "create_po_draft", "DRAFT")}:
        return "Approval creates an unissued draft. No supplier notification."
    if any(e.get("connector") == "erp" and e.get("action") == "issue_po" for e in effects):
        return (
            "Approval issues the purchase order and notifies the supplier."
            if has_mail
            else "Approval issues the purchase order."
        )
    if any(e.get("connector") == "erp" and e.get("action") == "amend_po" for e in effects):
        return "Approval amends the purchase order. No supplier notification."
    if has_mail and all(e.get("connector") in ("email", "gmail", "outlook") for e in effects):
        return "Approval sends the supplier emails listed in the review."
    return "Approve this request and release the steps listed in the review."


def open_review_consequence(ticket, names=None):
    packet = _packet(ticket)
    if not isinstance(packet, dict):
        return ""
    vendor = packet.get("recommended_vendor")
    price_text = format_usd(packet.get("recommended_price_usd"))
    if vendor and names and vendor in names and price_text:
        return f"Decide whether to approve {names[vendor]}'s {price_text} quote."
    return ""


def _append_budget_and_need(facts, details, *, budget_cap_usd, need_date, total=None):
    if isinstance(budget_cap_usd, int) and not isinstance(budget_cap_usd, bool) and budget_cap_usd > 0:
        cap_text = format_usd(budget_cap_usd)
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            diff = budget_cap_usd - total
            if diff >= 0:
                facts.append(f"Budget cap: {cap_text} ({format_usd(diff)} under cap).")
            else:
                facts.append(f"Budget cap: {cap_text} ({format_usd(-diff)} over cap).")
        else:
            facts.append(f"Budget cap: {cap_text}.")
        details.append(f"Budget cap: USD {budget_cap_usd:,}")
    if need_text := format_date(need_date):
        facts.append(f"Need date: {need_text}.")
        details.append(f"Need date: {need_date}")


def review(ticket, action, *, context=None):
    ctx = context or {}
    names = ctx.get("names") or {}
    budget_cap_usd = ctx.get("budget_cap_usd")
    packet = _packet(ticket)
    effects = _effects(packet)
    dates = packet.get("dates") if isinstance(packet, dict) and isinstance(packet.get("dates"), dict) else {}
    need_date = ctx.get("need_date") or dates.get("need_date")
    facts, details = [], []

    if isinstance(packet, dict) and packet.get("recommended_vendor"):
        vendor_id = packet["recommended_vendor"]
        rev = packet.get("recommended_rev") or (packet.get("recommended_terms") or {}).get("quote_rev")
        price = packet.get("recommended_price_usd")
        adders = packet.get("owner_adders_usd")
        total = packet.get("recommended_total_usd")
        vendor_label = names.get(vendor_id)
        rev_text = f" (Revision {rev})" if rev else ""
        price_text = format_usd(price)
        total_text = format_usd(total)
        subject = f"Purchase order draft for {vendor_label}{rev_text}" if vendor_label else f"Purchase order draft{rev_text}"
        if price_text and adders and total_text and total != price:
            facts.append(f"{subject} at {price_text} ({total_text} comparison total with scope adjustments).")
        elif price_text:
            facts.append(f"{subject} at {price_text}.")
        else:
            facts.append(f"{subject}.")

        _append_budget_and_need(
            facts, details, budget_cap_usd=budget_cap_usd, need_date=need_date,
            total=total if isinstance(total, (int, float)) else price,
        )
        award_text = format_date(dates.get("planned_award_date"))
        order_by_text = format_date(dates.get("order_by_date"))
        if award_text and order_by_text:
            facts.append(f"Planned award date: {award_text}; order-by deadline: {order_by_text}.")
        elif award_text:
            facts.append(f"Planned award date: {award_text}.")
        elif order_by_text:
            facts.append(f"Order-by deadline: {order_by_text}.")

        details.insert(
            0,
            f"Vendor code: {vendor_id}"
            + (f" ({vendor_label})" if vendor_label else "")
            + (f", Revision {rev}" if rev else ""),
        )
        if price is not None:
            details.append(f"Vendor quote: USD {price:,}" if isinstance(price, (int, float)) else f"Vendor quote: {price}")
        if adders is not None:
            details.append(f"Owner adders: USD {adders:,}" if isinstance(adders, (int, float)) else f"Owner adders: {adders}")
        if total is not None:
            details.append(f"Leveled comparison total: USD {total:,}" if isinstance(total, (int, float)) else f"Leveled comparison total: {total}")
        if dates.get("planned_award_date"):
            details.append(f"Planned award date: {dates['planned_award_date']}")
        if "order_by_date" in dates:
            details.append(f"Order-by date: {dates['order_by_date'] or 'not set'}")
        if dates.get("as_of"):
            clock = dates.get("as_of_clock") or "engine clock"
            details.append(f"As of: {dates['as_of']} ({clock})")
        for flag in packet.get("flags") or []:
            details.append(f"Flag: {flag}")
    elif po_draft := next((e for e in effects if e.get("action") == "create_po_draft"), None):
        args = po_draft.get("args") if isinstance(po_draft.get("args"), dict) else {}
        vendor_id = po_draft.get("vendor_id") or args.get("vendor_id")
        amount = po_draft.get("amount_usd") if po_draft.get("amount_usd") is not None else args.get("amount_usd")
        vendor_label = names.get(vendor_id) if vendor_id else None
        amount_text = format_usd(amount)
        if vendor_label and amount_text:
            facts.append(f"Purchase order draft for {vendor_label} at {amount_text}.")
        elif amount_text:
            facts.append(f"Purchase order draft at {amount_text}.")
        elif vendor_label:
            facts.append(f"Purchase order draft for {vendor_label}.")
        else:
            facts.append("Create a purchase order draft.")
        _append_budget_and_need(facts, details, budget_cap_usd=budget_cap_usd, need_date=need_date, total=amount)
        if vendor_id:
            details.append(f"Vendor code: {vendor_id}" + (f" ({vendor_label})" if vendor_label else ""))
        if amount is not None:
            details.append(f"Amount: USD {amount:,}" if isinstance(amount, (int, float)) else f"Amount: {amount}")
        if ticket["question"]:
            details.append(ticket["question"])
    elif isinstance(packet, dict) and packet.get("po_number") and any(e.get("action") == "issue_po" for e in effects):
        po_number = packet["po_number"]
        amount = packet.get("amount_usd")
        vendor_id = packet.get("vendor_id")
        vendor_label = names.get(vendor_id) if vendor_id else None
        amt_text = format_usd(amount)
        facts.append(
            f"Issue purchase order {po_number}"
            + (f" for {vendor_label}" if vendor_label else "")
            + (f" at {amt_text}" if amt_text else "")
            + "."
        )
        _append_budget_and_need(facts, details, budget_cap_usd=budget_cap_usd, need_date=need_date, total=amount)
        for raw in (ticket["title"], ticket["question"]):
            if raw:
                details.append(raw)
    else:
        for raw in (ticket["title"], ticket["question"]):
            if raw:
                cleaned = humanize_text(raw, names)
                if not names:
                    cleaned = re.sub(r"\bV-[A-Z]\b", "the supplier", cleaned)
                facts.append(cleaned)
                details.append(raw)
        _append_budget_and_need(facts, details, budget_cap_usd=budget_cap_usd, need_date=need_date)

    for effect in effects:
        details.append(f"Effect: {effect.get('connector')}.{effect.get('action')} ({effect.get('mode')})")

    consequence = money_consequence(ticket) if action.get("kind") == "approve" else action["consequence"]
    citations = json.loads(ticket["citation_ids"] or "[]")
    return {"facts": facts, "details": details, "consequence": consequence, "citation_ids": citations}


def connector_label(call):
    return f"{call['tool'].replace('_', ' ').strip().capitalize()} in {call['label']}"  # post_message -> Post message in Slack


def connector_consequence(call):
    arguments = json.dumps(call["arguments"], sort_keys=True, ensure_ascii=False)
    return state.short(f"Calls {call['tool']} on {call['label']} with {arguments}. This runs once and is not undone.", 600)


def connector_review(action):
    """The exact call the confirmation releases: tool, connection and every argument."""
    facts = [f"{action['label']}.", action["consequence"]]
    details = [f"Connection: {action['connection_id']}", f"Tool: {action['tool']}"] + [
        f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in sorted(action["arguments"].items())
    ]
    return {"facts": facts, "details": details, "consequence": action["consequence"], "citation_ids": []}


def connector_receipt(action_id, call, result, *, auto):
    return {
        "receipt_id": action_id, "action_id": action_id, "kind": "connector_call",
        "connection_id": call["connection_id"], "connector": call["connector"], "tool": call["tool"],
        **{key: result.get(key) for key in ("ok", "is_error", "text", "outcome_unknown", "called_at")},
        "auto_approved": auto, **({"resolved_by": "script:unrestricted-mode"} if auto else {}),
    }
