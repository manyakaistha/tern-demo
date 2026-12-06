"""Render action results and check model prose against authorized records."""

import re
from collections import defaultdict

_ORDER = r"purchase[ -]orders?|p\.?o\.?s?|orders?"
_ID = r"(?:po|job|hitl|rfq)[-_][a-z0-9_-]+"
_OBJECT = (
    rf"(?P<object>(?:{_ORDER})(?:\s+drafts?)?|drafts?"
    r"|(?:award\s+)?approvals?|awards?|(?:approval\s+)?requests?|rfqs?"
    r"|e-?mails?|mail|(?:supplier\s+)?notifications?|deliver(?:y|ies)|jobs?|answers?)"
    rf"(?=\b|\s)(?:\s+(?P<ref>{_ID}|#\d+))?"
)
_VERB = (
    r"issued|placed|sent|approved|submitted|dispatched|delivered|started|recorded|created"
    r"|answered|drafted|ordered|shipped|notified|completed?|done"
)
_PREDICATE = rf"(?P<verb>{_VERB})\b"
_SUBJECT = r"\b(?:i|we|tern|amber)(?:['’](?:ve|s)|\s+(?:have|has))?\s+"
_MODIFIERS = r"(?:(?:just|already|now|successfully|officially|finally)\s+)*"
_BE = rf"(?:was|were|is|are|got|(?:has|have|had)\s+{_MODIFIERS}been)"
_BOUNDARY = r"(?:^|[;:]\s*|\b(?:and|that)\s+)"
_NUMBERS = dict(zip(("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), range(1, 11)))
_DETERMINER = rf"(?:(?:the|a|an|this|your|our|(?P<count>{'|'.join(_NUMBERS)}|[0-9]+))\s+)?"
_RESULT_END = r"(?=$|[,.!;:]|\s+(?:successfully|already|today|yesterday|and|to|for|on|at|by)\b)"
_PASSIVE = re.compile(
    rf"\b{_DETERMINER}{_OBJECT}\s+{_MODIFIERS}{_BE}\s+{_MODIFIERS}{_PREDICATE}",
    re.IGNORECASE,
)
_FRAGMENT = re.compile(
    rf"{_BOUNDARY}[>\s•-]*{_DETERMINER}{_OBJECT}\s+{_MODIFIERS}{_PREDICATE}{_RESULT_END}",
    re.IGNORECASE,
)
_ACTIVE = re.compile(
    rf"{_SUBJECT}{_MODIFIERS}{_PREDICATE}(?:\s+{_MODIFIERS}{_DETERMINER}{_OBJECT})?",
    re.IGNORECASE,
)
_RESULT = re.compile(
    rf"{_BOUNDARY}[>\s•-]*{_MODIFIERS}{_PREDICATE}\s+{_DETERMINER}{_OBJECT}{_RESULT_END}", re.I,
)
_ID_PASSIVE = re.compile(
    rf"\b(?P<ref>{_ID})\s+(?:{_BE}\s+)?{_MODIFIERS}{_PREDICATE}", re.I,
)
_COORDINATE = r"(?:,\s*(?:and\s+)?|\s+and\s+)"
_MORE_VERBS = re.compile(rf"{_COORDINATE}(?:{_BE}\s+)?{_MODIFIERS}{_PREDICATE}", re.I)
_MORE_ACTIVE = re.compile(
    rf"{_COORDINATE}{_MODIFIERS}{_PREDICATE}(?:\s+{_DETERMINER}{_OBJECT})?", re.I,
)
_CONDITIONAL = re.compile(r"\b(?:if|unless|once|when|until|before|after|whether)\b[^,;:]*$", re.I)
_BARE = re.compile(
    r"^\s*(?:[-•>]\s*)?(?:(?:done|all set)(?:[.!\s✅✔️]*)"
    r"|(?:sent|dispatched)\s+to\s+(?:the\s+)?supplier\b[^.!?]*)[.!]?\s*$",
    re.I,
)
_RECIPIENT = re.compile(r"^\s+to\s+(?:the\s+)?([^,;!?]+)", re.I)
_SENTENCES = re.compile(r"((?<!\bP\.O\.)(?<=[.!?])[ \t]+|\n+)", re.I)
_MAIL_ACTIONS = {"send_email", "send_rfq", "send_reminder", "send_clarification", "reminder", "clarify", "notify"}
_MAIL_CONNECTORS = {"email", "gmail", "outlook"}
_ISSUED = {"ISSUED", "ACCEPTED", "PARTIALLY_DELIVERED", "DELIVERED_WITH_EXCEPTIONS", "DELIVERED"}
_DRAFT_CORRECTION = "A purchase-order draft was created; it has not been issued."


def _claim_kind(obj, verb):
    if obj is None:
        return {"approved": "approval", "answered": "answer", "issued": "po_issued",
                "sent": "mail_sent", "dispatched": "mail_sent", "notified": "notification_sent",
                "done": "turn_done"}.get(verb)
    obj = obj.casefold()
    if re.fullmatch(rf"(?:{_ORDER})(?:\s+drafts?)?|drafts?", obj, re.I):
        draft = obj.endswith(("draft", "drafts"))
        if verb in {"created", "drafted", "recorded"}:
            return "po_draft" if draft or verb == "drafted" else "po_created"
        if verb in {"issued", "placed", "sent", "submitted", "dispatched", "ordered"}:
            if draft:
                return "draft_issued"
            return "po_sent" if verb in {"sent", "dispatched"} else "po_issued"
        if verb == "approved":
            return "award" if draft else "po_approval"
        if verb in {"delivered", "shipped", "complete", "completed", "done"}:
            return "delivery"
    if obj.startswith("award") or ("approval" in obj and not obj.endswith(("request", "requests"))):
        return "award" if obj.startswith("award") else "approval"
    if obj.startswith("job"):
        return {"created": "job_created", "started": "job_started", "answered": "answer",
                "complete": "job_complete", "completed": "job_complete", "done": "job_complete"}.get(verb)
    if "request" in obj or obj.startswith("answer"):
        if verb == "approved":
            return "approval"
        if verb == "created" and "request" in obj:
            return "request_created"
        if verb in {"submitted", "answered", "recorded", "complete", "completed", "done"}:
            return "answer"
    if obj.startswith("deliver") and verb in {"complete", "completed", "delivered", "done", "recorded"}:
        return "delivery"
    if verb in {"sent", "dispatched", "submitted", "issued", "notified"}:
        if obj.startswith("rfq"):
            return "rfq_sent"
        if "notification" in obj:
            return "notification_sent"
        if "mail" in obj:
            return "mail_sent"
    return "unsupported_action"


def _claims(text):
    if text.rstrip().endswith("?"):
        return
    for pattern in (_PASSIVE, _FRAGMENT, _ACTIVE, _RESULT, _ID_PASSIVE):
        for match in pattern.finditer(text):
            if _CONDITIONAL.search(text[:match.start()]):
                continue
            obj, ref, count = (match.groupdict().get(key) for key in ("object", "ref", "count"))
            if pattern == _ID_PASSIVE:
                obj = ref.casefold().replace("_", "-").partition("-")[0]
            active = pattern in (_ACTIVE, _RESULT)
            continuation = _MORE_ACTIVE if active else _MORE_VERBS
            predicate = match
            while predicate:
                verb = predicate["verb"].casefold()
                kind = _claim_kind(obj, verb)
                if kind:
                    recipient = _RECIPIENT.match(text[predicate.end():])
                    quantity = _NUMBERS.get(count.casefold(), count) if count else 1
                    yield kind, ref, recipient[1].strip().rstrip(".") if recipient else None, str(quantity)
                predicate = continuation.match(text, predicate.end())
                if predicate and active and predicate["object"]:
                    obj, ref, count = predicate["object"], predicate["ref"], predicate["count"]
    if _BARE.fullmatch(text):
        yield "turn_done" if re.search(r"\b(?:done|all set)\b", text, re.I) else "supplier_sent", None, None, "1"


def _evidence(snapshot, executed):
    """Only transaction state, HITL decisions, and committed effects can support claims."""
    records = defaultdict(dict)
    page = snapshot.get("page_context", {})
    focus = page.get("job_id")
    focused_request = page.get("request_id")
    names = snapshot.get("supplier_names", {})

    def add(kind, job_id, ref=None, vendor=None, *, recipients=(), this_turn=False):
        if this_turn or not focus or job_id == focus:
            aliases = records[kind].setdefault((job_id, ref), set())
            aliases.update(value.casefold().lstrip("#") for value in (ref, vendor, names.get(vendor), *recipients)
                           if isinstance(value, str) and value)

    def review(ticket):
        job_id, ref = ticket.get("job_id"), ticket.get("hitl_id")
        relevant = not focused_request or ref == focused_request
        if ref and relevant:
            add("request_created", job_id, ref)
        if ticket.get("status") == "APPROVED":
            if relevant:
                add("approval", job_id, ref)
            diff = ticket.get("proposed_diff")
            if not isinstance(diff, dict):
                return ()
            if relevant and diff.get("recommended_vendor"):
                add("award", job_id, ref, diff["recommended_vendor"])
            effects = diff.get("effects", [])
            for effect in effects:
                if effect.get("connector") == "erp" and effect.get("action") == "issue_po":
                    add("po_approval", job_id, effect.get("po_number"))
            return effects
        if relevant and ticket.get("status") == "EDITED":
            add("answer", job_id, ref)
        return ()

    for job in snapshot.get("jobs", []):
        job_id = job["job_id"]
        add("job_created", job_id, job_id)
        if job.get("status") in {"RUNNING", "WAITING_HUMAN", "WAITING_EXTERNAL", "SUCCEEDED", "FAILED"}:
            add("job_started", job_id, job_id)
        if job.get("status") == "SUCCEEDED":
            add("job_complete", job_id, job_id)

    for ticket in snapshot.get("requests", []):
        review(ticket)
    for job_id, detail in snapshot.get("details", {}).items():
        effects = {effect["request_hash"]: effect for ticket in detail.get("recent_reviews", [])
                   for effect in review(ticket) if effect.get("request_hash")}
        orders = detail.get("completion", {}).get("domain", {}).get("purchase_orders", [])
        issued_orders = {order["po_number"] for order in orders if order["reached"] in _ISSUED}
        for order in orders:
            state, ref = order["reached"], order["po_number"]
            if state in _ISSUED:
                add("po_issued", job_id, ref)
                add("po_created", job_id, ref)
            if state == "DELIVERED":
                add("delivery", job_id, ref)
        for row in detail.get("recent_actions", []):
            if row["status"] != "COMMITTED":
                continue
            action, mode, connector = row["action"], row["mode"], row["connector"]
            response = row.get("response") or {}
            ref = row.get("external_ref") or response.get("po_number") or row.get("receipt_id")
            effect = effects.get(row.get("request_hash"), {})
            vendor = effect.get("vendor_id") or response.get("vendor_id")
            if connector == "erp" and action == "create_po_draft" and mode == "DRAFT" and ref:
                add("po_draft", job_id, ref, vendor)
                if not orders or any(o["po_number"] == ref and o["reached"] == "DRAFTED" for o in orders):
                    add("unissued_draft", job_id, ref, vendor)
                if ref in issued_orders:
                    add("po_issued", job_id, ref, vendor)
            if connector in _MAIL_CONNECTORS and action in _MAIL_ACTIONS and mode == "COMMIT":
                if response.get("status") in {"DRAFTED", "DRAFT", "FAILED"}:
                    continue
                recipients = effect.get("to_addrs", [])
                node = row.get("node_id", "")
                if node.startswith("rfq_send:"):
                    vendor = node.partition(":")[2]
                add("mail_sent", job_id, ref, vendor, recipients=recipients)
                if vendor:
                    add("supplier_sent", job_id, ref, vendor)
                if action == "send_rfq" or node.startswith("rfq_send:"):
                    add("rfq_sent", job_id, ref, vendor, recipients=recipients)
                if action == "notify":
                    add("notification_sent", job_id, ref, vendor, recipients=recipients)
                order_ref = effect.get("po_number")
                if order_ref in issued_orders:
                    add("po_sent", job_id, order_ref, vendor, recipients=recipients)

    for receipt in executed:
        kind, job_id = receipt.get("kind"), receipt.get("job_id")
        if kind == "approve" and receipt.get("status") == "APPROVED":
            ref = receipt.get("hitl_id")
            add("approval", job_id, ref, this_turn=True)
            if any(row.get("effect_node_id") == "po_draft" for row in receipt.get("dispatch_receipts", [])):
                add("award", job_id, ref, this_turn=True)
        elif kind == "answer_request" and receipt.get("status") == "EDITED":
            add("answer", job_id, receipt.get("hitl_id"), this_turn=True)
        elif kind == "start_job" and receipt.get("created"):
            add("job_created", job_id, job_id, this_turn=True)
            add("job_started", job_id, job_id, this_turn=True)
        else:
            continue
        records["turn_done"][job_id] = set()
    return records


def _supported(records, kind, ref, recipient, quantity):
    available = 0
    for aliases in records.get(kind, {}).values():
        if ref and ref.casefold().lstrip("#") not in aliases:
            continue
        if recipient and recipient.casefold() not in {"supplier", "suppliers", "vendor", "vendors"}:
            if not any(re.match(re.escape(alias) + r"\b", recipient, re.I) for alias in aliases):
                continue
        available += 1
    # At most a few dozen relevant receipts are projected into a snapshot.
    return len(quantity) <= 3 and available >= max(1, int(quantity))


def guard_reply(reply, snapshot, executed=()):
    records = _evidence(snapshot, executed)
    removed = 0

    def clean(text):
        nonlocal removed
        kept = []
        separator = ""
        for part in _SENTENCES.split(text):
            if not part.strip():
                if kept and part:
                    separator = part
                continue
            sentence = re.sub(r"[*`~]|(?<!\w)_|_(?!\w)", "", part).strip()
            claims = set(_claims(sentence))
            unsupported = [claim for claim in claims if not _supported(records, *claim)]
            if unsupported:
                removed += 1
                if not all(kind in {"po_created", "po_issued", "po_sent", "draft_issued"}
                           and _supported(records, "unissued_draft", ref, None, "1")
                           for kind, ref, _, _ in unsupported):
                    continue
                part = _DRAFT_CORRECTION
            if kept:
                kept.append(separator)
            kept.append(part)
            separator = ""
        return "".join(kept).strip()

    reply["text"] = clean(reply.get("text", reply.get("summary", "")))
    reply["spoken_summary"] = clean(reply.get("spoken_summary", ""))
    sections = []
    for section in reply["sections"]:
        heading = clean(section.get("heading", section.get("title", "")))
        body = clean(section.get("body", ""))
        bullets = list(filter(None, (clean(bullet) for bullet in section.get("bullets", []))))
        if heading or body or bullets:
            sections.append({**section, "heading": heading, "title": heading, "body": body, "bullets": bullets})
    reply["sections"] = sections
    reply["guard"] = {"removed": removed}
    if not reply["text"]:
        reply["text"] = "Here is the current review." if (
            reply.get("actions") or reply.get("action_ids") or sections
        ) else (
            "I can help review the current work."
        )
    reply["summary"] = reply["text"]


def outcome(kind="none", text="", receipt_ids=()):
    return {"kind": kind, "text": text, "receipt_ids": list(receipt_ids)}


def format_usd(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return f"${value:,.2f}"
    return f"${int(value):,}"


def receipt_outcome(receipt):
    ids = [entry["receipt_id"] for entry in receipt.get("dispatch_receipts", [])] or [
        receipt.get("receipt_id", receipt["action_id"])
    ]
    if receipt["kind"] == "approve" and receipt.get("status") == "APPROVED":
        if draft := receipt.get("purchase_order_draft"):
            description = f"Purchase order draft {draft['po_number']}"
            if supplier := draft.get("supplier"):
                description += f" for {supplier}"
            if price := format_usd(draft.get("amount_usd")):
                description += f" at {price}"
            return outcome("approved", f"{description} — drafted, unissued, supplier not notified.", ids)
        return outcome("approved", "Approval recorded.", ids)
    if receipt["kind"] == "answer_request" and receipt.get("status") == "EDITED":
        return outcome("answer_submitted", "Information submitted.", ids)
    if receipt["kind"] == "start_job" and receipt.get("created"):
        return outcome("job_started", "Job started.", ids)
    return outcome()


def snapshot_outcome(snapshot, page):
    # Require an explicitly focused job with an unambiguous current PO and
    # a committed ledger row tied to the approval that released the effect.
    if not page["job_id"] or page["request_id"]:
        return outcome()
    detail = snapshot["details"].get(page["job_id"], {})
    orders = detail.get("completion", {}).get("domain", {}).get("purchase_orders", [])
    if len(orders) == 1 and orders[0]["reached"] == "DRAFTED":
        draft = next((row for row in detail["recent_actions"] if (
            row["status"] == "COMMITTED" and row["mode"] == "DRAFT" and row["connector"] == "erp"
            and row["action"] == "create_po_draft"
            and (row["external_ref"] or (row.get("response") or {}).get("po_number")) == orders[0]["po_number"]
            and row["receipt_id"]
        )), None)
        if draft:
            return outcome("draft_created", "Purchase order draft created.", [draft["receipt_id"]])
    return outcome()
