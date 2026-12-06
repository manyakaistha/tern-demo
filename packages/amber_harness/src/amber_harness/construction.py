"""E6 (#40): construction workflow stages built on the Round 1 / E5 pieces.

Pure rules first (RFQ packets, specialist disagreements, hard budget/date gates, the issue-order mandate check), then the
node handlers that compose them with the existing approval -> receipt -> ledger path. Nothing here sends anything by
itself: every external effect (RFQ email, PO issue, PO email, supplier-ack / delivery write-back) is rendered by a node's
``preview`` so the approval ticket shows the exact packet, and is dispatched by ``ctx.side_effect`` which needs the
single-use receipt that ticket minted. Money is integer dollars / ``Decimal``, dates are ISO strings compared as dates;
nothing reads the wall clock (the as-of date is always an explicit parameter).
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from amber_harness.context import NodeContext, NodeRejected
from amber_harness.core import EngineError
from amber_harness.events import canonical, sha256_hex
from amber_harness.nodes import email_effect
from amber_harness.outbound import IdentityMandateGate, MandateDenied, McpEndpoint, _park_on_outage, checked_email_quote
from amber_harness.receipts import effect_record
from amber_harness.submittal_replies import correlate


def _digest(obj: Any) -> str:
    return sha256_hex(canonical(obj))


def _iso(v: Any) -> date | None:
    try:
        return date.fromisoformat(v) if isinstance(v, str) and len(v) == 10 else None
    except ValueError:
        return None


# ===================================================================================================== RFQ packets
def rfq_packet(*, package: dict[str, Any], vendor: dict[str, Any]) -> dict[str, Any]:
    """The exact RFQ one vendor receives: scope, drawing / spec references, due date and return instructions.

    Deterministic text (same inputs, same bytes); a package without scope, without any drawing/spec reference, with a
    non-ISO due date or without return instructions is refused rather than sent half-written."""
    for k in ("package_id", "description", "spec_section", "return_instructions"):
        if not str(package.get(k, "")).strip():
            raise EngineError("INVALID_INPUT", f"RFQ package needs {k}")
    scope = [str(x) for x in package.get("scope_items", []) if str(x).strip()]
    drawings = [str(x) for x in package.get("drawing_refs", [])]
    specs = [str(x) for x in package.get("spec_refs", [])]
    if not scope:
        raise EngineError("INVALID_INPUT", "RFQ package needs at least one scope item")
    if not drawings and not specs:
        raise EngineError("INVALID_INPUT", "RFQ package needs drawing and/or specification references")
    due = package.get("due_date")
    if _iso(due) is None:
        raise EngineError("INVALID_INPUT", f"RFQ due_date {due!r} is not an ISO date (YYYY-MM-DD)")
    pid = package["package_id"]
    lines = [f"Request for Quotation: {pid} - {package['description']}",
             f"Specification section: {package['spec_section']}", "", "Scope of supply:",
             *[f"  {i}. {item}" for i, item in enumerate(scope, 1)], "",
             "Drawing references: " + (", ".join(drawings) or "none"),
             "Specification references: " + (", ".join(specs) or "none"), "",
             f"Quote due: {due}", f"Return instructions: {package['return_instructions']}", "",
             "Please state in your reply: a firm total price in USD, how long the quote is valid, your lead time from order "
             "to delivery, and any exclusions (or state that there are none)."]
    body = "\n".join(lines)
    subject = f"RFQ {pid}: quote due {due}"
    out = {"package_id": pid, "vendor_id": vendor["vendor_id"], "to_addrs": [vendor["rfq_email"]], "subject": subject,
           "body_text": body, "due_date": due, "scope_items": scope, "drawing_refs": drawings, "spec_refs": specs}
    return {**out, "digest": _digest(out)}


# ===================================================================================== specialist disagreements
def find_disagreements(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group specialist claims by ``subject`` (e.g. a vendor). A subject whose claims take more than one ``stance`` is a
    disagreement: BOTH (all) claims are kept verbatim with their citations, the award is blocked, and what would decide
    it is requested. ``confidence`` is carried for display only and is never used to pick a side."""
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for c in claims:
        for k in ("subject", "specialist", "stance", "summary"):
            if not str(c.get(k, "")).strip():
                raise EngineError("INVALID_INPUT", f"specialist claim needs {k}: {c!r}")
        by_subject.setdefault(c["subject"], []).append(c)
    out = []
    for subject, group in sorted(by_subject.items()):
        stances = sorted({c["stance"] for c in group})
        if len(stances) < 2:
            continue
        out.append({"subject": subject, "stances": stances, "blocks_award": True,
                    "claims": [{"specialist": c["specialist"], "stance": c["stance"], "summary": c["summary"],
                                "citations": c.get("citations", []), "confidence": c.get("confidence")} for c in group],
                    "evidence_requests": [f"Evidence that discriminates between {' and '.join(stances)} for {subject}: "
                                          + "; ".join(f"{c['specialist']} says {c['stance']} ({c['summary']})" for c in group)]})
    return out


# ===================================================================================== hard budget / date gates
def hard_gates(*, amount_usd: int | None, available_usd: int | None, as_of: str | None, order_by: str | None,
               required_on_site: str | None, lead_time_days: int | None) -> list[dict[str, Any]]:
    """Violations that block an award / issue. Empty = clear. Unusable inputs are violations too (fail closed)."""
    out: list[dict[str, Any]] = []
    if amount_usd is not None and available_usd is not None and Decimal(amount_usd) > Decimal(available_usd):
        out.append({"code": "BUDGET_CEILING", "amount_usd": amount_usd, "available_usd": available_usd,
                    "over_by_usd": amount_usd - available_usd})
    if order_by is not None or required_on_site is not None:
        today = _iso(as_of)
        if today is None:
            return [*out, {"code": "AS_OF_DATE_UNUSABLE", "as_of": as_of}]
        ob, need = _iso(order_by) if order_by is not None else None, _iso(required_on_site) if required_on_site is not None else None
        if order_by is not None and ob is None:
            out.append({"code": "ORDER_BY_UNPARSEABLE", "order_by_date": order_by})
        elif ob is not None and today > ob:
            out.append({"code": "ORDER_BY_EXPIRED", "as_of": as_of, "order_by_date": order_by, "days_late": (today - ob).days})
        if required_on_site is not None and need is None:
            out.append({"code": "REQUIRED_ON_SITE_UNPARSEABLE", "required_on_site": required_on_site})
        elif need is not None and lead_time_days is not None:
            arrival = today + timedelta(days=lead_time_days)
            if arrival > need:
                out.append({"code": "REQUIRED_ON_SITE_UNREACHABLE", "as_of": as_of, "lead_time_days": lead_time_days,
                            "earliest_arrival": arrival.isoformat(), "required_on_site": required_on_site,
                            "days_late": (arrival - need).days})
    return out


# ============================================================================================ mandate on issue
def check_issue_order(gate: IdentityMandateGate, *, job_id: str, approver: str, amount_usd: int, recipients: tuple[str, ...]) -> None:
    """E1 ``authorize_action(ISSUE_ORDER, amount)`` at dispatch, for the approver recorded on the receipt. Same principal
    rules and fail-closed behaviour as the send gate; the amount must fit an active mandate's ceiling."""
    from amberd.identity.models import ActionSpec, AuthorizationError, Permission, Principal

    who = approver.removeprefix("human:")
    scope = gate.store.resource_scope("job", job_id)
    if who == "legacy_static":
        principal = Principal(actor="legacy_static", tenant_id="legacy", user_id=None, auth_method="legacy_static", legacy=True)
        project = scope["project_id"] if scope else ""
    elif scope is None:
        raise MandateDenied("CROSS_TENANT_OR_UNKNOWN_PROJECT", f"job {job_id} has no tenant/project scope in the identity store")
    elif not who.startswith("user:"):
        raise MandateDenied("APPROVER_NOT_A_USER", f"approver {approver!r} is not a provisioned user; an order needs a mandate")
    else:
        principal = Principal(actor=who, tenant_id=scope["tenant_id"], user_id=who.removeprefix("user:"), auth_method="dispatch")
        project = scope["project_id"]
    try:
        gate.authorizer.authorize_action(principal, project, ActionSpec(Permission.ISSUE_ORDER, recipients=tuple(recipients),
                                                                       amount_usd=str(amount_usd)))
    except AuthorizationError as e:
        raise MandateDenied(e.code, e.message) from None


@asynccontextmanager
async def _outage(ctx: NodeContext, endpoints: dict[str, McpEndpoint], server: str):
    """Park the node on a connector outage when the ERP is reached over MCP; in-process connectors have no endpoint."""
    if server in endpoints:
        async with _park_on_outage(ctx, endpoints[server]):
            yield
    else:
        yield


ISSUE_ACTIONS = frozenset({"issue_po", "amend_po"})  # an amendment can raise the committed amount: same mandate ceiling


class ApprovedErpConnector:
    """Wraps the ERP connector for the ledger: a PO ISSUE additionally passes the E1 mandate check (amount ceiling)
    against the approver recorded on the receipt it consumed. Every other ERP action is passed through unchanged (it is
    still gated by its own receipt in ``ledger.side_effect``). With no identity gate the Round 1 behaviour is unchanged."""

    def __init__(self, inner: Any, engine: Any, gate: IdentityMandateGate | None = None) -> None:
        self.inner, self.engine, self.gate = inner, engine, gate
        self.name = inner.name

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if self.gate is not None and action in ISSUE_ACTIONS and mode == "COMMIT":
            info = await self.engine.store.read(lambda c: c.execute(
                "SELECT l.job_id, r.approver FROM idempotency_ledger l LEFT JOIN dispatch_receipts r"
                " ON r.consumed_idem_key=l.idem_key WHERE l.idem_key=?", (idempotency_key,)).fetchone())
            if info is None or info["approver"] is None:
                raise EngineError("CONFLICT", "no ledger row / receipt backs this PO issue")
            po = await self.inner.store.get_po(args["po_number"])
            vendor = next(v for v in (await self.inner.store.list_vendors())["vendors"] if v["vendor_id"] == po["vendor_id"])
            try:
                amount = args["amount_usd"] if action == "amend_po" and args.get("amount_usd") is not None else po["amount_usd"]
                check_issue_order(self.gate, job_id=info["job_id"], approver=info["approver"], amount_usd=amount,
                                  recipients=(vendor["rfq_email"],))
            except MandateDenied as e:
                raise EngineError("CONFLICT", f"mandate refused the PO issue/amendment: {e}") from e
        return await self.inner.act(action, args, idempotency_key=idempotency_key, mode=mode)

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        return await self.inner.lookup(action, idempotency_key=idempotency_key)


# ===================================================================================================== node handlers
class RfqPacketNode:
    """Build one RFQ packet per requested vendor from the ERP directory (never a vendor the ERP does not list as ACTIVE and
    prequalified for the spec section). Output only; nothing is sent."""

    node_type = "rfq.packet"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
        by_id = {v["vendor_id"]: v for v in directory}
        package = params["package"]
        packets = []
        for vid in params["vendor_ids"]:
            v = by_id.get(vid)
            if v is None or not v.get("prequalified") or v.get("status") != "ACTIVE" \
                    or package["spec_section"] not in v.get("prequal_scope", [package["spec_section"]]):
                raise EngineError("INVALID_INPUT", f"vendor {vid!r} is not an ACTIVE ERP vendor prequalified for "
                                                   f"{package['spec_section']}; no RFQ is prepared for it")
            packets.append(rfq_packet(package=package, vendor=v))
        return {"package_id": package["package_id"], "erp_item_id": params["erp_item_id"], "due_date": package["due_date"],
                "packets": packets, "digest": _digest(packets)}


class RfqSend:
    """The approved distribution of RFQ packets: one ``create_rfq`` ERP record and one email per vendor, all rendered in the
    approval ticket (``preview``) and dispatched only with the receipts that ticket minted."""

    node_type = "rfq.send"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint] | None = None) -> None:
        self.endpoints = endpoints or {}

    @staticmethod
    def _effects(rfq: dict[str, Any], mode: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        erp = effect_record("erp", "create_rfq", {"erp_item_id": rfq["erp_item_id"], "bid_due_at": f"{rfq['due_date']}T17:00:00Z",
                                                  "vendor_ids": [p["vendor_id"] for p in rfq["packets"]]}, mode,
                            package_id=rfq["package_id"])
        mails = [email_effect(p["to_addrs"], p["subject"], p["body_text"], mode=mode, vendor_id=p["vendor_id"],
                              packet_digest=p["digest"]) for p in rfq["packets"]]
        return erp, mails

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        erp, mails = self._effects(await ctx.upstream(params["packets"]), params.get("mode", "COMMIT"))
        return [erp, *mails]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        rfq = await ctx.upstream(params["packets"])
        erp, mails = self._effects(rfq, params.get("mode", "COMMIT"))
        made = await ctx.side_effect(erp["connector"], erp["action"], erp["args"], mode=erp["mode"])
        sent = []
        for e in mails:
            r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
            sent.append({"vendor_id": e["vendor_id"], "message_id": r["external_ref"], "to_addrs": e["to_addrs"],
                         "packet_digest": e["packet_digest"]})
        return {"rfq_id": made["external_ref"], "sent": sent, "package_id": rfq["package_id"]}


class EmailQuote:
    """Extract a plain-text email quote (no PDF/XLSX). EMAIL_SPAN citations are verified against the preserved raw message;
    a quote missing or contradicting price / validity / lead time / exclusions opens a clarification ticket and is held out
    of leveling: nothing is guessed. The extractor lives in ``mcp_doc_parser`` (deterministic, no LLM)."""

    node_type = "procurement.email_quote"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        art = await ctx.read_artifact(params["logical_name"])
        chk = await checked_email_quote(ctx, art, params["vendor_id"])
        if chk["excluded"]:
            return chk["output"]
        return {**chk["base"], "status": "EXTRACTED", "excluded_from_leveling": False,
                "price_cents": chk["extraction"]["fields"]["price"]["amount_cents"]}


class DisagreementResolution:
    """Open one ticket per specialist disagreement carrying every competing claim with its citations. Only a person's
    decision resolves it; ``request_evidence`` keeps the award blocked. Confidence scores never decide."""

    node_type = "procurement.disagreements"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        claims = params.get("claims")
        if claims is None:
            claims = (await ctx.upstream(params["claims_from"]))["claims"]
        found = find_disagreements(claims)
        decisions, blocked = [], []
        for d in found:
            options = [{"option_id": f"adopt:{s}", "label": f"Adopt: {s}", "effect": f"Treat {d['subject']} as {s}"} for s in d["stances"]]
            options.append({"option_id": "request_evidence", "label": "Request discriminating evidence",
                            "effect": "Keep the award blocked"})
            res = await ctx.ask_human(
                trigger_type="EVIDENCE_CONFLICT", severity="HIGH", title=f"Specialists disagree on {d['subject']}",
                question="; ".join(f"{c['specialist']}: {c['stance']} - {c['summary']}" for c in d["claims"])
                         + ". Decide, or request evidence. " + " ".join(d["evidence_requests"]),
                options=options, proposed_diff={"disagreement": d}, key=f"disagree:{d['subject']}")
            opt = res.get("option_id") or ""
            decisions.append({"subject": d["subject"], "option_id": opt, "resolved_by": res.get("resolved_by"),
                              "hitl_id": res["hitl_id"], "basis": "HUMAN_DECISION"})
            if not opt.startswith("adopt:"):
                blocked.append(d["subject"])
        return {"disagreements": found, "decisions": decisions, "blocked_subjects": blocked, "open": len(blocked)}


class AwardGuard:
    """Hard gate in front of an award: no unresolved specialist disagreement, budget ceiling, order-by and required-on-site
    dates. A violation FAILS the node (CONFLICT) so nothing downstream (approval, draft, issue) can run."""

    node_type = "procurement.award_guard"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        problems: list[dict[str, Any]] = []
        if params.get("disagreements"):
            dis = await ctx.upstream(params["disagreements"])
            problems += [{"code": "SPECIALIST_DISAGREEMENT_OPEN", "subject": s} for s in dis["blocked_subjects"]]
        available = params.get("available_usd")
        if params.get("budget"):
            available = (await ctx.upstream(params["budget"]))["result"]["available_usd"]
        problems += hard_gates(amount_usd=params.get("amount_usd"), available_usd=available, as_of=params.get("as_of_date"),
                               order_by=params.get("order_by_date"), required_on_site=params.get("required_on_site"),
                               lead_time_days=params.get("lead_time_days"))
        if problems:
            raise EngineError("INVALID_INPUT", "award blocked by hard gate(s): " + "; ".join(p["code"] for p in problems)
                              + " " + json.dumps(problems, sort_keys=True))
        return {"ok": True, "checked": ["disagreements", "budget", "dates"], "amount_usd": params.get("amount_usd")}


def _issue_facts(draft: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    return {"po_number": draft["po_number"],
            "version": int(params.get("version", draft.get("version", 1))), "amount_usd": params["amount_usd"],
            "ordered_qty": params["ordered_qty"], "as_of_date": params["as_of_date"],
            "order_by_date": params.get("order_by_date"), "required_on_site": params.get("required_on_site"),
            "lead_time_days": params.get("lead_time_days")}


def issue_effects(facts: dict[str, Any], hitl_id: str, vendor: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The two effects of issuing a PO: the ERP ``issue_po`` and (when a supplier address is known) the PO email."""
    args = {k: v for k, v in {"po_number": facts["po_number"], "version": facts["version"], "hitl_approval_id": hitl_id,
                              "ordered_qty": facts["ordered_qty"], "as_of_date": facts["as_of_date"],
                              "order_by_date": facts["order_by_date"], "required_on_site": facts["required_on_site"],
                              "lead_time_days": facts["lead_time_days"]}.items() if v is not None}
    out = [effect_record("erp", "issue_po", args, "COMMIT", po_number=facts["po_number"], version=facts["version"],
                         amount_usd=facts["amount_usd"], ordered_qty=facts["ordered_qty"])]
    if vendor is not None:
        out.append(email_effect([vendor["rfq_email"]], f"Purchase order {facts['po_number']} v{facts['version']}",
                                f"Purchase order {facts['po_number']} (version {facts['version']}), USD {facts['amount_usd']:,}, "
                                f"quantity {facts['ordered_qty']}. Please acknowledge with your price, quantity and "
                                "delivery date.", mode="COMMIT", vendor_id=vendor["vendor_id"], po_number=facts["po_number"]))
    return out


class PoIssueApproval:
    """The ISSUE approval: a ticket of its own, never the draft's award approval. Hard gates are re-checked first; if any
    fails the ticket carries no effects (acknowledging it mints no receipt) and ``po.issue`` skips."""

    node_type = "po.issue_approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        draft = await ctx.upstream(params["draft"])
        facts = _issue_facts(draft, params)
        available = (await ctx.upstream(params["budget"]))["result"]["available_usd"] if params.get("budget") else params.get("available_usd")
        bad = hard_gates(amount_usd=facts["amount_usd"], available_usd=available, as_of=facts["as_of_date"],
                         order_by=facts["order_by_date"], required_on_site=facts["required_on_site"],
                         lead_time_days=facts["lead_time_days"])
        if bad:
            res = await ctx.ask_human(
                trigger_type="SCHEDULE_RISK", severity="HIGH", title=f"PO {facts['po_number']} cannot be issued",
                question="Hard gate(s) failed: " + "; ".join(b["code"] for b in bad) + ". Acknowledge to close with no issue.",
                options=[{"option_id": "ack", "label": "Acknowledge: not issued", "effect": "No PO is issued"}],
                proposed_diff={"violations": bad, **facts}, key="issue-blocked")
            if res["status"] != "APPROVED":
                raise NodeRejected("blocked PO issue was not acknowledged")
            return {"hitl_id": res["hitl_id"], "blocked": True, "violations": bad, **facts}

        async def packet(hitl_id: str) -> dict[str, Any]:
            return {**facts, "effects": await ctx.gated_effects(pending={"hitl_id": hitl_id, "blocked": False, **facts})}

        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH", title=f"Approve ISSUE of {facts['po_number']} v{facts['version']}",
            question=(f"ISSUE purchase order {facts['po_number']} v{facts['version']} (USD {facts['amount_usd']:,}, qty "
                      f"{facts['ordered_qty']}) to the supplier. This is separate from the draft approval; the draft approval "
                      "does not authorise it."),
            options=[{"option_id": "approve", "label": "Approve issue", "effect": "Issue the PO and notify the supplier"},
                     {"option_id": "reject", "label": "Reject", "effect": "Leave the PO as a draft"}], proposed_diff=packet)
        if res["status"] != "APPROVED":
            raise NodeRejected("PO issue was not approved")
        return {"hitl_id": res["hitl_id"], "blocked": False, **facts}


class PoIssue:
    node_type = "po.issue"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint] | None = None) -> None:
        self.endpoints = endpoints or {}

    @staticmethod
    async def _vendor(ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any] | None:
        if not params.get("directory"):
            return None
        directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
        return next((v for v in directory if v["vendor_id"] == params["vendor_id"]), None)

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        if pending is None or ctx.node_id != params["approval"] or pending.get("blocked"):
            return []  # only the ISSUE approval can render these effects; the draft's award approval never does
        return issue_effects(pending, pending["hitl_id"], await self._vendor(ctx, params))

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        approval = await ctx.upstream(params["approval"])
        if approval.get("blocked"):
            return {"skipped": "GATE_BLOCKED", "violations": approval["violations"]}
        effects = issue_effects(approval, approval["hitl_id"], await self._vendor(ctx, params))
        erp = effects[0]
        async with _outage(ctx, self.endpoints, "mcp-erp"):
            issued = await ctx.side_effect(erp["connector"], erp["action"], erp["args"], mode=erp["mode"])
        out = {"po_number": issued["po_number"], "version": issued["version"], "status": issued["status"],
               "ordered_qty": issued["ordered_qty"], "approval_hitl_id": approval["hitl_id"], "message_id": None}
        if len(effects) > 1:
            m = effects[1]
            sent = await ctx.side_effect(m["connector"], m["action"], m["args"], mode=m["mode"])
            out.update({"message_id": sent["external_ref"], "to_addrs": m["to_addrs"]})
        return out


def _find_value(body: str, value: str) -> list[int] | None:
    """Exact span of ``value`` as a standalone token (``4`` is not found inside ``1,294``)."""
    m = re.search(rf"(?<!\w)(?<!\d[,.]){re.escape(value)}(?!\w|[,.]\d)", body)
    return None if m is None else [m.start(), m.end()]


_EVIDENCE_FIELDS = {"ack": ("acked_version", "acked_amount", "acked_qty", "acked_delivery_date"),
                    "delivery": ("received_qty", "damaged_qty", "received_on")}


class AwaitPoEvidence:
    """Wait for a supplier acknowledgment or delivery notice for the PO this job issued, tie it to the PO email by its
    Message-ID / thread (same correlation as the submittal loop), and cite every figure: a value that does not occur in the
    message text is NOT trusted (the evidence is rejected with ``UNCITED_VALUE``)."""

    node_type = "po.await_evidence"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        kind = params["evidence"]
        issue = await ctx.upstream(params["issue"])
        if issue.get("skipped") or not issue.get("message_id"):
            return {"status": "NOT_ISSUED", "kind": kind, "items": [], "rejected": []}
        seq = int(params.get("seq", 1))
        got = await ctx.wait_for(where={"event_kind": "vendor_email", "evidence_kind": f"po_{kind}", "evidence_seq": seq})
        chasers = {issue["message_id"]: {"to_addrs": issue["to_addrs"], "party": params.get("vendor_id", ""),
                                         "po_number": issue["po_number"]}}
        items, rejected = [], []
        for ev in got["events"]:
            chaser, why = correlate(ev, chasers)
            if chaser is None:
                rejected.append({"message_id": ev.get("message_id"), "reason": why})
                continue
            body, data = str(ev.get("body_text", "")), ev.get("evidence") or {}
            missing = [f for f in _EVIDENCE_FIELDS[kind] if f in data and _find_value(body, str(data[f])) is None]
            absent = [f for f in _EVIDENCE_FIELDS[kind] if f not in data and f != "damaged_qty"]
            if missing or absent:
                rejected.append({"message_id": ev.get("message_id"), "reason": "UNCITED_VALUE" if missing else "MISSING_FIELD",
                                 "fields": missing or absent})
                continue
            spans = {f: _find_value(body, str(data[f])) for f in _EVIDENCE_FIELDS[kind] if f in data}
            first = min(s[0] for s in spans.values())
            last = max(s[1] for s in spans.values())
            items.append({**{f: data[f] for f in _EVIDENCE_FIELDS[kind] if f in data}, "po_number": issue["po_number"],
                          "note": str(data.get("note", "")), "message_id": ev["message_id"],
                          "citation": {"anchor_type": "EMAIL_SPAN", "email_id": ev["message_id"], "char_start": first,
                                       "char_end": last, "quoted_text": body[first:last]}})
        return {"status": "RECEIVED", "kind": kind, "items": items, "rejected": rejected}


def _record_effects(evidence: dict[str, Any], mode: str) -> list[dict[str, Any]]:
    out = []
    for it in evidence["items"]:
        if evidence["kind"] == "ack":
            args = {"po_number": it["po_number"], "acked_version": int(it["acked_version"]),
                    "acked_amount": str(it["acked_amount"]), "acked_qty": int(it["acked_qty"]),
                    "acked_delivery_date": it["acked_delivery_date"], "citation": it["citation"]}
            out.append(effect_record("erp", "record_supplier_ack", args, mode, po_number=it["po_number"],
                                     citation=it["citation"]))
        else:
            args = {"po_number": it["po_number"], "received_qty": int(it["received_qty"]), "received_on": it["received_on"],
                    "damaged_qty": int(it.get("damaged_qty", 0)), "note": it["note"], "citation": it["citation"]}
            out.append(effect_record("erp", "record_delivery", args, mode, po_number=it["po_number"], citation=it["citation"]))
    return out


class ApproveRecord:
    """Approval of the exact ERP write-back (supplier ack / delivery) with the message text it was read from."""

    node_type = "po.record_approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        ev = await ctx.upstream(params["evidence"])
        effects_here = _record_effects(ev, params.get("mode", "COMMIT"))
        if not effects_here:
            return {"hitl_id": None, "digest": _digest(effects_here), "count": 0, "rejected": ev["rejected"]}
        effects = await ctx.gated_effects()
        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH", title=f"Approve ERP record of supplier {ev['kind']}",
            question="Record in the ERP: " + "; ".join(f"{e['action']} {e['args']['po_number']}" for e in effects_here),
            options=[{"option_id": "approve", "label": "Approve", "effect": "Write the ERP record"},
                     {"option_id": "reject", "label": "Reject", "effect": "Leave the ERP unchanged"}],
            proposed_diff={"evidence": ev["items"], "effects": effects})
        if res["status"] == "REJECTED":
            raise NodeRejected(f"ERP write-back rejected by {res.get('resolved_by')}")
        return {"hitl_id": res["hitl_id"], "digest": _digest(effects_here), "count": len(effects_here), "rejected": ev["rejected"]}


class RecordPoEvidence:
    node_type = "po.record"
    version = "0.1.0"
    side_effecting = True

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        if ctx.node_id != params["approval"]:
            return []  # only this write-back's own approval renders (and so authorises) it
        return _record_effects(await ctx.upstream(params["evidence"]), params.get("mode", "COMMIT"))

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        approval = await ctx.upstream(params["approval"])
        ev = await ctx.upstream(params["evidence"])
        effects = _record_effects(ev, params.get("mode", "COMMIT"))
        if _digest(effects) != approval["digest"]:
            raise EngineError("CONFLICT", "evidence differs from the approved write-back; refusing to record")
        recorded = []
        for e in effects:
            r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
            recorded.append({k: r.get(k) for k in ("po_number", "status", "state", "delivery_status", "discrepancies",
                                                  "shortage_qty", "received_qty", "ordered_qty", "damaged_qty",
                                                  "open_exceptions") if k in r})
        return {"kind": ev["kind"], "recorded": recorded, "approval_hitl_id": approval["hitl_id"]}


# ===================================================================================================== PO amendment (#54)
async def require_lifecycle(ctx: NodeContext, endpoints: dict[str, McpEndpoint], tool: str) -> None:
    """Fail closed with a clear capability error BEFORE a ticket is opened: amending a PO needs the mcp-erp lifecycle tools
    (``--enable-lifecycle``). The pool already refuses an unadvertised optional tool, but only at dispatch, i.e. after a
    person approved an effect that could never run."""
    endpoint = endpoints.get("mcp-erp")
    if endpoint is not None:
        async with _park_on_outage(ctx, endpoint):
            pinned = await endpoint.pin()
        if tool not in pinned:
            raise EngineError("INVALID_INPUT", f"CAPABILITY_UNAVAILABLE: mcp-erp does not advertise {tool}; start it with "
                                                "--enable-lifecycle. The PO amendment is refused (fail closed); nothing was proposed.")
    elif ctx.engine.connectors.get("erp") is None:
        raise EngineError("INVALID_INPUT", f"CAPABILITY_UNAVAILABLE: no erp connector is configured for {tool}; "
                                            "the PO amendment is refused (fail closed).")


def _positive_int(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise EngineError("INVALID_INPUT", f"{what} must be a positive integer, got {v!r}")
    return v


async def _amend_facts(ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
    """The versioned amendment packet. The evidence is a revisioned JSON artifact (``po_number``, ``po_version`` it amends,
    ``reason`` and the changed ``amount_usd`` and/or ``terms``); reading it records the read, so a NEW revision of it makes
    this node (and every receipt minted under its approval) stale. An upstream ``issue`` node, when given, supplies the PO
    number and the version that was issued, and the evidence must agree with it."""
    art = await ctx.read_artifact(params["evidence"])
    try:
        doc = json.loads(art.data)
    except (ValueError, UnicodeError) as e:
        raise EngineError("INVALID_INPUT", "amendment evidence must be a JSON document") from e
    if not isinstance(doc, dict):
        raise EngineError("INVALID_INPUT", "amendment evidence must be a JSON object")
    po, version = doc.get("po_number"), doc.get("po_version")
    if params.get("issue"):
        issue = await ctx.upstream(params["issue"])
        if issue.get("skipped") or "version" not in issue:
            raise EngineError("CONFLICT", "the PO was not issued by this job; there is no issued version to amend")
        if po is not None and po != issue["po_number"] or version is not None and version != issue["version"]:
            raise EngineError("CONFLICT", f"amendment evidence names {po} v{version} but this job issued "
                                          f"{issue['po_number']} v{issue['version']}")
        po, version = issue["po_number"], issue["version"]
    if not isinstance(po, str) or not po:
        raise EngineError("INVALID_INPUT", "amendment evidence must name the po_number")
    version = _positive_int(version, "po_version")
    reason = doc.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise EngineError("INVALID_INPUT", "amendment evidence must state a reason")
    facts: dict[str, Any] = {"po_number": po, "expected_version": version, "new_version": version + 1, "reason": reason.strip(),
                             "evidence": {"logical_name": params["evidence"], "artifact_id": art.artifact_id.split("@")[0],
                                          "revision": art.revision, "sha256": sha256_hex(art.data)}}
    if doc.get("amount_usd") is not None:
        facts["amount_usd"] = _positive_int(doc["amount_usd"], "amount_usd")
    if doc.get("terms") is not None:
        if not isinstance(doc["terms"], dict):
            raise EngineError("INVALID_INPUT", "terms must be a JSON object")
        facts["terms"] = doc["terms"]
    if "amount_usd" not in facts and "terms" not in facts:
        raise EngineError("INVALID_INPUT", "amendment evidence changes neither amount_usd nor terms")
    return facts


def amend_effects(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """The one ERP effect of an amendment. The evidence it rests on is bound INTO the hashed ``reason`` (the contract has no
    other free field), so the receipt authorises this exact change for exactly this revision of the evidence."""
    ev = facts["evidence"]
    args: dict[str, Any] = {"po_number": facts["po_number"], "expected_version": facts["expected_version"],
                            "reason": f"{facts['reason']} [evidence {ev['logical_name']} rev {ev['revision']} sha256:{ev['sha256'][:16]}]"}
    for k in ("amount_usd", "terms"):
        if k in facts:
            args[k] = facts[k]
    return [effect_record("erp", "amend_po", args, "COMMIT", po_number=facts["po_number"], new_version=facts["new_version"],
                          evidence=ev)]


class PoAmendApproval:
    """The AMEND approval: a ticket of its own, bound to the exact amend packet (PO version + evidence digest). The award
    and issue approvals never authorise it, and a changed evidence revision invalidates this ticket and its receipt."""

    node_type = "po.amend_approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    def __init__(self, endpoints: dict[str, McpEndpoint] | None = None) -> None:
        self.endpoints = endpoints or {}

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await require_lifecycle(ctx, self.endpoints, "amend_po")
        facts = await _amend_facts(ctx, params)

        async def packet(hitl_id: str) -> dict[str, Any]:
            return {**facts, "effects": await ctx.gated_effects(pending={"hitl_id": hitl_id, **facts})}

        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
            title=f"Approve AMENDMENT of {facts['po_number']} v{facts['expected_version']} to v{facts['new_version']}",
            question=(f"AMEND purchase order {facts['po_number']} (currently v{facts['expected_version']}): {facts['reason']}. "
                      + (f"New amount USD {facts['amount_usd']:,}. " if "amount_usd" in facts else "")
                      + f"Evidence: {facts['evidence']['logical_name']} rev {facts['evidence']['revision']}. This is separate "
                        "from the issue approval; it does not authorise this, and the amended version needs its own issue approval."),
            options=[{"option_id": "approve", "label": "Approve amendment", "effect": "Create the new PO version and invalidate the old approvals"},
                     {"option_id": "reject", "label": "Reject", "effect": "Leave the PO at its current version"}],
            proposed_diff=packet)
        if res["status"] != "APPROVED":
            raise NodeRejected("PO amendment was not approved")
        return {"hitl_id": res["hitl_id"], "digest": _digest(amend_effects(facts)), **facts}


class PoAmend:
    node_type = "po.amend"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint] | None = None) -> None:
        self.endpoints = endpoints or {}

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        if pending is None or ctx.node_id != params["approval"]:
            return []  # only the AMEND approval can render (and so authorise) this effect; the issue approval never does
        return amend_effects(pending)

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await require_lifecycle(ctx, self.endpoints, "amend_po")
        approval = await ctx.upstream(params["approval"])
        effects = amend_effects(approval)
        if _digest(effects) != approval["digest"]:
            raise EngineError("CONFLICT", "amendment differs from the approved packet; refusing to amend")
        e = effects[0]
        async with _outage(ctx, self.endpoints, "mcp-erp"):
            r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
        return {"po_number": r["po_number"], "version": r["version"], "superseded_version": r.get("superseded_version"),
                "status": r["status"], "amount_usd": r.get("amount_usd"), "approval_hitl_id": approval["hitl_id"],
                "evidence": approval["evidence"]}


def construction_handlers(endpoints: dict[str, McpEndpoint] | None = None) -> dict[str, Any]:
    return {h.node_type: h for h in (RfqPacketNode(), RfqSend(endpoints), EmailQuote(), DisagreementResolution(), AwardGuard(),
                                     PoIssueApproval(), PoIssue(endpoints), AwaitPoEvidence(), ApproveRecord(),
                                     RecordPoEvidence(), PoAmendApproval(endpoints), PoAmend(endpoints))}
