"""Pinned outbound Streamable HTTP MCP calls and the deterministic procurement handlers."""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
from contextlib import asynccontextmanager
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.remote_mcp import ElicitationDecision

from amber_harness import core, receipts
from amber_harness.context import ConnectorRateLimited, NodeContext, NodeRejected
from amber_harness.core import EngineError
from amber_harness.events import canonical, emit, sha256_hex
from amber_harness.mcp_pool import ContractMismatch, McpEndpoint
from amber_harness.ids import hitl_id_for, span_id
from amber_harness.nodes import email_effect
from amber_harness.receipts import effect_record


def _ok(server: str, tool: str, env: dict[str, Any]) -> dict[str, Any]:
    if env.get("status") == "ERROR":
        err = env.get("error") or {}
        if err.get("retryable"):
            msg = f"{server}.{tool}: {err.get('code')} {err.get('message')}"
            if "LLM_RATE_LIMITED" in str(err.get("message")):
                from amber_specialist_common.llm import parse_reset_at_from_message
                raise ConnectorRateLimited(msg, parse_reset_at_from_message(str(err.get("message"))))
            raise ConnectorUnavailable(msg)
        raise EngineError(err["code"], f"{server}.{tool}: {err['message']}")
    return env["result"]


_USAGE_FIELD = re.compile(r"(\w+)=(\[[^\]]*\]|[^,]+)")


def specialist_usage(env: dict[str, Any]) -> dict[str, Any]:
    """LLM usage a specialist reported in its envelope (``LLM_USAGE`` warning; the envelope ``telemetry`` field is frozen at zero)."""
    out: dict[str, Any] = {"llm_calls": 0}
    for w in env.get("warnings") or []:
        if w.get("code") != "LLM_USAGE":
            continue
        if w.get("message", "").startswith("{"):
            out.update(json.loads(w["message"]))
            continue
        for key, raw in _USAGE_FIELD.findall(w.get("message", "")):
            raw = raw.strip()
            if key == "models":
                out["models"] = re.findall(r"'([^']+)'", raw)
            elif key == "pricing_version":
                out[key] = raw
            elif key in {"cost_usd", "reported_cost_usd"} and raw != "None":
                out[key] = float(raw)
            elif key in {"basis", "cost_basis", "provider"}:
                out[key] = raw
            elif key in {"cost_unavailable", "replay"}:
                out[key] = raw == "True"
            elif key in {"llm_calls", "input_tokens", "output_tokens", "cache_read_tokens",
                         "cache_write_tokens", "cache_write_1h_tokens", "reasoning_tokens",
                         "recorded_input_tokens", "recorded_output_tokens", "recorded_cache_read_tokens",
                         "recorded_cache_write_tokens", "recorded_cache_write_1h_tokens", "recorded_reasoning_tokens"}:
                out[key] = int(raw)
    return out


class McpLedgeredConnector:
    """``LedgeredConnector`` over ``mcp-email``: the provider dedupes on ``idempotency_key``."""

    def __init__(self, endpoint: McpEndpoint, name: str = "email") -> None:
        self.endpoint, self.name = endpoint, name

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if action not in ("send_email", "send_rfq", "send_clarification", "send_reminder"):
            raise EngineError("INTERNAL", f"mcp-email cannot perform {action!r}")
        env = await self.endpoint.call("send_email", {**args, "idempotency_key": idempotency_key, "mode": mode})
        res = _ok(self.endpoint.server, "send_email", env)
        return {**res, "external_ref": res["message_id"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        env = await self.endpoint.call("lookup_send", {"idempotency_key": idempotency_key})
        res = _ok(self.endpoint.server, "lookup_send", env)
        if not res.get("found"):
            return None
        return {**res, "external_ref": res["message_id"]}


class McpErpConnector:
    """Reconcile ERP drafts against the ERP system of record."""

    name = "erp"

    def __init__(self, endpoint: McpEndpoint) -> None:
        self.endpoint = endpoint

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if mode != "DRAFT" or action not in {"create_po_draft", "void_po"}:
            raise EngineError("INVALID_INPUT", f"unsupported ERP operation {action}/{mode}")
        env = await self.endpoint.call(action, {**args, "idempotency_key": idempotency_key})
        result = _ok(self.endpoint.server, action, env)
        return {**result, "external_ref": result["po_number"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        env = await self.endpoint.call("lookup_effect", {"action": action, "idempotency_key": idempotency_key})
        result = _ok(self.endpoint.server, "lookup_effect", env)
        if not result["found"]:
            return None
        effect = {"external_ref": result["external_ref"], "po_number": result["external_ref"], "status": result["status"]}
        if action == "create_po_draft":
            effect["created"] = False
        return effect


class McpScheduleConnector:
    """Reconcile DRAFT schedule proposals against the schedule system of record."""

    name = "schedule"

    def __init__(self, endpoint: McpEndpoint) -> None:
        self.endpoint = endpoint

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if action not in {"apply_forecast", "propose_update"} or mode != "DRAFT":
            raise EngineError("INVALID_INPUT", f"unsupported schedule operation {action}/{mode}")
        env = await self.endpoint.call("propose_update", {**args, "idempotency_key": idempotency_key})
        result = _ok(self.endpoint.server, "propose_update", env)
        return {**result, "external_ref": result["proposal_id"]}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        if action not in {"apply_forecast", "propose_update"}:
            raise EngineError("INVALID_INPUT", f"unsupported schedule operation {action}")
        env = await self.endpoint.call("lookup_proposal", {"idempotency_key": idempotency_key})
        result = _ok(self.endpoint.server, "lookup_proposal", env)
        if not result["found"]:
            return None
        return {"external_ref": result["external_ref"], "proposal_id": result["external_ref"], "status": "DRAFT"}


@asynccontextmanager
async def _park_on_outage(ctx: NodeContext, endpoint: McpEndpoint):
    server = endpoint.server
    try:
        yield
    except (ContractMismatch, ConnectorUnavailable) as exc:
        # Leave brief transport failures to normal node retries; park if the
        # specialist cannot be pinned or the breaker has opened.
        if isinstance(exc, ConnectorRateLimited):
            raise  # the engine parks the node until reset_at; not an outage ticket
        if isinstance(exc, ConnectorUnavailable) and not endpoint.breaker_open:
            raise
        resolution = await ctx.ask_human(
            trigger_type="MISSING_DATA", severity="HIGH", title=f"Specialist unavailable: {server}",
            question="Restore the configured specialist and its pinned MCP contract, then approve a retry.",
            options=[{"option_id": "approve", "label": "Retry", "effect": "Retry the specialist"},
                     {"option_id": "reject", "label": "Stop", "effect": "Fail this step"}],
            key=f"contract:{server}")
        if resolution["status"] == "REJECTED":
            raise NodeRejected(f"Stopped after specialist outage for {server}") from exc
        raise


async def _call(ctx: NodeContext, endpoints: dict[str, McpEndpoint], server: str, tool: str,
                args: dict[str, Any]) -> dict[str, Any]:
    endpoint = endpoints.get(server)
    if endpoint is None:
        raise EngineError("INVALID_INPUT", f"no endpoint configured for {server}")
    async with _park_on_outage(ctx, endpoint):
        sid = span_id()
        # R-35: a durable record BEFORE dispatch. The span is written only when the call ends, so a kill mid-call would
        # otherwise leave nothing; on boot a start with no span becomes an INTERRUPTED span (telemetry.interrupt_orphan_calls).
        started = {"span_id": sid, "parent_span_id": ctx.span.span_id, "server": server, "tool": tool, "attempt": ctx.attempt}
        await ctx.engine.store.tx(lambda c: emit(c, ctx.job_id, "MCP_CALL_STARTED", node_id=ctx.node_id, payload=started,
                                                 dedupe_key=f"mcp_call_started:{sid}"))
        async with ctx.engine.spans.span(ctx.job_id, "MCP_CALL", f"{server}/{tool}", node_id=ctx.node_id,
                                         parent_span_id=ctx.span.span_id, span_id_=sid) as span:
            env = await endpoint.call(tool, args, parent_span_id=span.span_id)
            span.attrs["specialist_usage"] = specialist_usage(env)  # persisted for T-17 economics
            _ok(server, tool, env)
            return env


# Tickets a specialist reason can open (the harness.sql trigger_type CHECK); anything else is a low-confidence escalation.
_TRIGGERS = frozenset({"CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT", "LOW_CONFIDENCE", "BUDGET_THRESHOLD", "SCHEDULE_RISK",
                       "MISSING_DATA", "VENDOR_ARITHMETIC_DISCREPANCY"})
_TICKET_SEVERITIES = frozenset({"MEDIUM", "HIGH", "CRITICAL"})


def hitl_reasons(source: str, env: dict[str, Any]) -> list[dict[str, Any]]:
    """R-22: every ``hitl`` reason of a specialist envelope, whatever its status (OK or NEEDS_HUMAN), with the envelope's
    blocking flag and the reason's citations, so none is lost between the specialist and a person."""
    hitl = env.get("hitl") or {}
    if not hitl.get("required"):
        return []
    return [{"source": source, "envelope_status": env.get("status"), "envelope_blocking": bool(hitl.get("blocking")),
             "trigger_type": r.get("trigger_type"), "severity": r.get("severity"), "message": r.get("message", ""),
             "citation_ids": list(r.get("citation_ids") or [])} for r in hitl.get("reasons") or []]


def _put(ctx: NodeContext, obj: Any) -> str:
    data = canonical(obj).encode()
    ref = "sha256:" + sha256_hex(data)
    ctx.engine.store.blobs.put(ref, data)
    return ref


def _dig(obj: Any, path: str | None) -> Any:
    for part in (path or "").split(".") if path else []:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


async def bind(ctx: NodeContext, spec: Any) -> Any:
    """Resolve argument bindings. Every lookup goes through ``ctx`` so it is a recorded read.

    ``{"$artifact": name}`` -> artifact_id; ``{"$ref": node}`` -> that node's ``result_ref``;
    ``"$refs"`` gathers the direct parents' quote references;
    ``{"$out": node, "path": "a.b"}`` -> a value from an upstream output; ``{"$constraint": key}``.
    """
    if isinstance(spec, dict):
        if "$artifact" in spec:
            return (await ctx.read_artifact(spec["$artifact"])).artifact_id
        if "$ref" in spec:
            return (await ctx.upstream(spec["$ref"]))["result_ref"]
        if "$refs" in spec:
            return [o["result_ref"] for p, o in (await ctx.inputs()).items() if p.startswith(spec["$refs"])]
        if "$out" in spec:
            return _dig(await ctx.upstream(spec["$out"]), spec.get("path"))
        if "$constraint" in spec:
            return _dig(await ctx.constraint(spec["$constraint"]), spec.get("path"))
        return {k: await bind(ctx, v) for k, v in spec.items()}
    if isinstance(spec, list):
        return [await bind(ctx, v) for v in spec]
    return spec


READ_TOOLS: dict[str, frozenset[str]] = {
    "mcp-doc-parser": frozenset({"parse_document", "parse_email", "parse_xlsx", "get_block"}),
    "mcp-bid-leveler": frozenset({"level_bids", "extract_quote", "diff_revisions"}),
    "mcp-spec-compliance": frozenset({"check_compliance", "extract_requirements"}),
    "mcp-schedule-risk": frozenset({"forecast_delivery", "critical_path", "impact_on_successors"}),
    "mcp-erp": frozenset({"list_vendors", "get_budget", "list_submittals", "list_project_parties", "lookup_effect"}),
    "mcp-schedule": frozenset({"get_task", "need_date", "get_schedule", "lookup_proposal"}),
    "mcp-email": frozenset({"lookup_send", "list_inbound"}),
    "mcp-vault": frozenset({"vault_get", "vault_versions"}),  # vault_put/vault_supersede are writes: ledgered nodes only
    "mcp-vendor-intel": frozenset({"vendor_history", "registry_check", "financial_flags"}),
    "mcp-notify": frozenset({"lookup_effect"}),
}


class McpCall:
    node_type = "mcp.call"
    version = "0.1.0"
    side_effecting = False

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        server, tool = params["server"], params["tool"]
        if tool not in READ_TOOLS.get(server, frozenset()):  # R-30: an allowlist, so a new write tool is closed by default
            raise EngineError("INVALID_INPUT", f"{server}.{tool} is not an allowlisted read tool; effects need a ledgered node")
        env = await _call(ctx, self.endpoints, server, tool, await bind(ctx, params.get("args", {})))
        result = env["result"]
        out = {"server": server, "tool": tool, "status": env["status"], "result": result, "result_ref": _put(ctx, result),
               "citations": env["citations"]}
        if reasons := hitl_reasons(f"{server}/{tool}", env):
            out["hitl"] = reasons
        return out


class ReadProcurementContext:
    node_type = "procurement.context"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        artifact = await ctx.read_artifact(params["logical_name"])
        try:
            result = json.loads(artifact.data)
        except (ValueError, UnicodeError) as exc:
            raise EngineError("INVALID_INPUT", "procurement context must be JSON") from exc
        keys = ("erp_item_id", "budget_code")
        if not isinstance(result, dict) or not all(isinstance(result.get(k), str) and result[k] for k in keys):
            raise EngineError("INVALID_INPUT", "procurement context requires award_date, erp_item_id, and budget_code")
        items = result.get("scope_items")
        if not isinstance(items, list) or not items or not all(isinstance(item, str) and item for item in items):
            raise EngineError("INVALID_INPUT", "procurement context requires a nonempty list of scope_items")
        # R-11: the planned award date is stated, never assumed. The uploaded context or a ``planned_award_date``
        # constraint supplies it; otherwise a person is asked, and resolving with a constraint_patch re-runs this node.
        award = result.get("award_date") or await ctx.constraint("planned_award_date")
        if not award:
            res = await ctx.ask_human(
                trigger_type="MISSING_DATA", severity="HIGH", title="Planned award date is not stated",
                question="The procurement context has no planned award date, so no delivery forecast can be dated. "
                         "Resolve with edit and constraint_patch {\"planned_award_date\": \"YYYY-MM-DD\"}.",
                options=[{"option_id": "provide", "label": "Provide the date (edit with constraint_patch)",
                          "effect": "Re-runs the context and forecasts with this award date"},
                         {"option_id": "stop", "label": "Stop", "effect": "No award"}], key="planned_award_date")
            raise NodeRejected(f"Planned award date not provided ({res['status']})")
        if as_date(award) is None:
            raise EngineError("INVALID_INPUT", f"planned award date {award!r} is not an ISO date (YYYY-MM-DD)")
        return {"award_date": award, **{k: result[k] for k in keys}, "scope_items": items}


def as_date(v: Any) -> date | None:
    """Strict ISO calendar date (deterministic date compares never use free text)."""
    try:
        return date.fromisoformat(v) if isinstance(v, str) and len(v) == 10 else None
    except ValueError:
        return None


_CARRIES_PRIOR_TERMS = re.compile(
    r"\ball other terms of Rev(?:ision)?\.?\s*[A-Z]\s+(?:remain|are) unchanged\b", re.I)


# ============================================================================== plain-text email quotes (#54)
def _email_quote_libs() -> tuple[Any, Any, Any, Any]:
    try:
        from mcp_doc_parser.emailquote import build_clarification, extract_email_quote
        from mcp_gmail.mime_parser import email_span_citation, parse_rfc822
    except ImportError as e:  # pragma: no cover - the workspace installs both
        raise EngineError("UPSTREAM_ERROR", f"email quote extraction needs mcp-doc-parser and mcp-gmail: {e}") from e
    return extract_email_quote, build_clarification, email_span_citation, parse_rfc822


def _move_price_to_ambiguous(q: dict[str, Any], reason: str, build_clarification: Any) -> None:
    price = q["fields"].pop("price")
    q["ambiguous"].append({"field": "price", "reason": reason, "candidates": [
        {"amount": price["amount"], "kind": "TOTAL", "hedged": False, "citation": price["citation"]}]})
    q["clarification"] = build_clarification(q["email_id"], q["missing"], q["ambiguous"])
    q["status"] = "NEEDS_CLARIFICATION"


def _recheck_money(q: dict[str, Any], build_clarification: Any) -> None:
    """The shared signed ``parse_amount`` re-reads the cited price text: the extractor's integer cents must equal it and
    be positive, or the price is held out (a credit, a zero, or a figure the two readers disagree on is never a price)."""
    from amber_specialist_common.money import parse_amount

    price = q["fields"].get("price")
    if price is None:
        return
    amount = parse_amount(price["citation"]["quoted_text"])
    if amount is None or int(amount * 100) != int(price["amount_cents"]):
        _move_price_to_ambiguous(q, "AMOUNT_MISMATCH", build_clarification)
    elif amount <= 0:
        _move_price_to_ambiguous(q, "NON_POSITIVE_AMOUNT", build_clarification)


async def checked_email_quote(ctx: NodeContext, artifact: Any, vendor_id: str) -> dict[str, Any]:
    """Read a plain-text vendor quote from the PRESERVED raw message, with every EMAIL_SPAN re-verified against it. A quote
    that is missing or contradicts price / currency / lead time / validity / exclusions opens a clarification ticket and
    is excluded from leveling (``excluded_from_leveling``); nothing is guessed. Shared by ``procurement.email_quote`` and
    ``procurement.quote`` (the no-attachment branch)."""
    from mcp_gmail.mime_parser import verify_span

    extract, build_clarification, _, parse_rfc822 = _email_quote_libs()
    parsed = parse_rfc822(artifact.data)
    mid = parsed.message_id or artifact.artifact_id
    q = extract(parsed.body_text, email_id=mid)
    _recheck_money(q, build_clarification)
    cites = [f["citation"] for f in q["fields"].values()]
    cites += [x["citation"] for a in q["ambiguous"] for x in a["candidates"]]
    for c in cites:
        if not verify_span(artifact.data, c["char_start"], c["char_end"], c["quoted_text"]):
            raise EngineError("INTERNAL", f"EMAIL_SPAN {c['char_start']}-{c['char_end']} does not re-verify against the raw message")
    base = {"vendor_id": vendor_id, "message_id": mid, "source": "EMAIL_TEXT", "fields": q["fields"],
            "missing": q["missing"], "ambiguous": q["ambiguous"], "citations": cites}
    if q["status"] == "COMPLETE":
        return {"extraction": q, "parsed": parsed, "base": base, "excluded": False}
    cl = q["clarification"]
    res = await ctx.ask_human(
        trigger_type="MISSING_DATA", severity="MEDIUM",
        title=f"Clarify {vendor_id} email quote ({', '.join(cl['fields_needed'])})",
        question=("The email quote is incomplete or ambiguous and is NOT used: " + "; ".join(
            f"{f}: {cl['reasons'][f]}" for f in cl["fields_needed"]) + ". Questions for the vendor: " + " ".join(cl["questions"])),
        options=[{"option_id": "hold", "label": "Hold vendor", "effect": "Keep this quote out of leveling until clarified"},
                 {"option_id": "discard", "label": "Discard", "effect": "Drop this quote"}],
        proposed_diff={"clarification": cl, "extracted": q["fields"], "ambiguous": q["ambiguous"], "citations": cites})
    out = {**base, "status": "CLARIFICATION_OPEN" if res.get("option_id") != "discard" else "DISCARDED",
           "excluded_from_leveling": True, "clarification": cl, "hitl_id": res["hitl_id"]}
    return {"extraction": q, "parsed": parsed, "base": base, "excluded": True, "output": out}


def _whole_usd(cents: int) -> int:
    return (cents * 2 + 100) // 200  # half away from zero for the positive totals this is called with


class EvaluateQuote:
    """Read the submitted EML and its attachments, then call the specialists."""

    node_type = "procurement.quote"
    version = "0.1.0"
    side_effecting = False

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def _parse_email(self, ctx: NodeContext, artifact_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        args = {"artifact_id": artifact_id}
        mail = (await _call(ctx, self.endpoints, "mcp-doc-parser", "parse_email", args))["result"]
        docs = []
        for a in mail["attachments"]:
            name = a["filename"].lower()
            if name.endswith((".pdf", ".xlsx")):
                tool = "parse_xlsx" if name.endswith(".xlsx") else "parse_document"
                env = await _call(ctx, self.endpoints, "mcp-doc-parser", tool, {"artifact_id": a["artifact_id"]})
                docs.append(env["result"])
        return mail, docs

    @staticmethod
    def _excluded(ctx: NodeContext, vendor: str, mail: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
        """A held quote: the tagged ``INCOMPLETE`` record is what ``level_bids`` lists under ``excluded`` (and ``Recommend``
        shows as ``excluded:INCOMPLETE``); it is never leveled until a new ``quote:<vendor>`` revision re-runs this node."""
        ref = _put(ctx, {"vendor_id": vendor, "disposition": "INCOMPLETE"})
        return {"vendor_id": vendor, "result_ref": ref, "message_id": mail["message_id"], "disposition": "INCOMPLETE",
                "excluded_from_leveling": True, **detail}

    async def _attachment_conflict(self, ctx: NodeContext, artifact: Any, vendor: str, q: dict[str, Any]) -> dict[str, Any] | None:
        """A price or lead time the email TEXT states that differs from the attachment's extracted figure is an evidence
        conflict: a person decides (hold / use the attachment / discard); until then the vendor is not leveled."""
        from mcp_gmail.mime_parser import verify_span

        extract, _, _, parse_rfc822 = _email_quote_libs()
        parsed = parse_rfc822(artifact.data)
        mid = parsed.message_id or artifact.artifact_id
        fields = extract(parsed.body_text, email_id=mid)["fields"]
        result, diffs = q["result"], []
        total = result["printed_total"]
        if (p := fields.get("price")) and p["amount_cents"] > 0 and _whole_usd(p["amount_cents"]) != total["amount"]:
            diffs.append({"field": "price", "email_text": {"amount": p["amount"], "usd": _whole_usd(p["amount_cents"]),
                                                          "citation": p["citation"]},
                          "attachment": {"amount_usd": total["amount"], "citation_id": total["citation_id"]}})
        lead = result["lead_time"]
        if (t := fields.get("lead_time")) and lead.get("basis") != "UNSTATED" and lead.get("hi_weeks") is not None \
                and round(lead["hi_weeks"] * 7) != t["max_days"]:
            diffs.append({"field": "lead_time", "email_text": {"max_days": t["max_days"], "citation": t["citation"]},
                          "attachment": {"max_days": round(lead["hi_weeks"] * 7), "citation_id": lead["citation_id"]}})
        if not diffs:
            return None
        for d in diffs:
            c = d["email_text"]["citation"]
            if not verify_span(artifact.data, c["char_start"], c["char_end"], c["quoted_text"]):
                raise EngineError("INTERNAL", f"EMAIL_SPAN {c['char_start']}-{c['char_end']} does not re-verify against the raw message")
        names = ", ".join(d["field"] for d in diffs)
        res = await ctx.ask_human(
            trigger_type="EVIDENCE_CONFLICT", severity="HIGH", title=f"{vendor} email text and attachment disagree ({names})",
            question="; ".join(f"{d['field']}: email text {d['email_text'].get('amount') or d['email_text'].get('max_days')}"
                               f" vs attachment {d['attachment'].get('amount_usd') or d['attachment'].get('max_days')}" for d in diffs)
                     + ". Neither is used silently: the vendor stays out of leveling until you decide.",
            options=[{"option_id": "hold", "label": "Hold vendor", "effect": "Keep this vendor out of leveling until clarified"},
                     {"option_id": "use_attachment", "label": "Use the attachment", "effect": "Level on the attachment's figures"},
                     {"option_id": "discard", "label": "Discard", "effect": "Drop this quote"}],
            citation_ids=[d["attachment"]["citation_id"] for d in diffs],
            proposed_diff={"conflicts": diffs}, key="text-vs-attachment")
        decision = res.get("option_id")
        return {"conflicts": diffs, "decision": decision, "hitl_id": res["hitl_id"], "excluded": decision != "use_attachment"}

    async def _evaluate(self, ctx: NodeContext, params: dict[str, Any], vendor: str, q: dict[str, Any], ref: str,
                        result: dict[str, Any]) -> dict[str, Any]:
        """Compliance, validity, HITL reasons and the delivery forecast for one stored quote (attachment or email text)."""
        inputs = await bind(ctx, params["input"])
        compliance = await _call(ctx, self.endpoints, "mcp-spec-compliance", "check_compliance", {
            "spec_ref": inputs["spec_ref"], "quote_ref": ref,
        })
        result = {**result, "compliance": compliance["result"], "compliance_citations": compliance["citations"]}
        if validity := quote_validity(q):
            result["quote_validity"] = validity
        if reasons := [*hitl_reasons(f"mcp-bid-leveler/extract_quote:{vendor}", q),
                       *hitl_reasons(f"mcp-spec-compliance/check_compliance:{vendor}", compliance)]:
            result["hitl"] = reasons
        if "need_date" in inputs:
            # Existing persisted plans had the forecast in the quote node.
            date = await ctx.constraint("required_on_site_date") or inputs["need_date"]
            env = await _forecast(ctx, self.endpoints, q["result"], inputs["award_date"], date)
            result["schedule"] = env["result"]
            if reasons := hitl_reasons(f"mcp-schedule-risk/forecast_delivery:{vendor}", env):
                result["hitl"] = [*result.get("hitl", []), *reasons]
        return result

    async def _text_quote(self, ctx: NodeContext, params: dict[str, Any], artifact: Any, mail: dict[str, Any],
                          vendor: str) -> dict[str, Any]:
        """No PDF/XLSX: the vendor answered in plain text. The deterministic email-quote reading becomes the same stored
        quote an attachment would, cited to the exact message spans, unless a commercial field is unresolved."""
        from mcp_bid_leveler.email_quote import EmailQuoteError, email_quote_envelope

        _, build_clarification, email_span_citation, _ = _email_quote_libs()
        chk = await checked_email_quote(ctx, artifact, vendor)
        if chk["excluded"]:
            return self._excluded(ctx, vendor, mail, {k: v for k, v in chk["output"].items() if k not in ("vendor_id", "message_id")})
        parsed, q = chk["parsed"], chk["extraction"]
        inputs = await bind(ctx, params["input"])

        def cite(span: dict[str, Any]) -> dict[str, Any]:
            return email_span_citation(raw=artifact.data, message_id=chk["base"]["message_id"], start=span["char_start"],
                                       end=span["char_end"], logical_name=f"quote:{vendor} rev {artifact.revision}")

        sent = parsed.sent_at
        quote_date = sent.date() if hasattr(sent, "date") else as_date(str(sent)[:10]) if sent else None
        try:
            env, meta = email_quote_envelope(extraction=q, cite=cite, vendor_id=vendor, rev=artifact.revision,
                                             package_id=inputs["package_id"], scope_items=list(inputs["scope_items"]),
                                             quote_date=quote_date)
        except EmailQuoteError as e:  # a figure the reader and the shared parser disagree on: held, with a ticket
            q["ambiguous"].append({"field": e.field, "reason": e.reason, "candidates": []})
            q["fields"].pop(e.field, None)
            cl = build_clarification(q["email_id"], q["missing"], q["ambiguous"])
            res = await ctx.ask_human(
                trigger_type="MISSING_DATA", severity="MEDIUM", title=f"Clarify {vendor} email quote ({e.field})",
                question=f"The email quote cannot be leveled: {e}. It is NOT used.",
                options=[{"option_id": "hold", "label": "Hold vendor", "effect": "Keep this quote out of leveling until clarified"},
                         {"option_id": "discard", "label": "Discard", "effect": "Drop this quote"}],
                proposed_diff={"clarification": cl}, key="email-quote-unleveled")
            return self._excluded(ctx, vendor, mail, {"source": "EMAIL_TEXT", "status": "CLARIFICATION_OPEN", "clarification": cl,
                                                      "hitl_id": res["hitl_id"]})
        ref = _put(ctx, env)
        return await self._evaluate(ctx, params, vendor, env, ref, {
            "vendor_id": vendor, "result_ref": ref, "message_id": mail["message_id"], "parsed_doc_refs": [],
            "source": "EMAIL_TEXT", "price_cents": meta["price_cents"], "citation_ids": meta["citation_ids"],
            "excluded_from_leveling": False})

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        vendor = params["vendor_id"]
        artifact = await ctx.read_artifact(f"quote:{vendor}")
        mail, docs = await self._parse_email(ctx, artifact.artifact_id)
        if artifact.meta.get("disposition") == "NO_BID" and not mail["attachments"]:
            ref = _put(ctx, {"vendor_id": vendor, "disposition": "NO_BID"})
            return {"vendor_id": vendor, "result_ref": ref, "message_id": mail["message_id"]}
        if not docs:
            return await self._text_quote(ctx, params, artifact, mail, vendor)
        evidence = [*mail["body_blocks"], *(block for doc in docs for block in doc["blocks"])]
        if any(_CARRIES_PRIOR_TERMS.search(block["text"]) for block in evidence):
            if previous := await ctx.predecessor_id(artifact):
                _, older_docs = await self._parse_email(ctx, previous)
                docs.extend(older_docs)
        inputs = await bind(ctx, params["input"])
        parsed_refs = [_put(ctx, d) for d in (mail, *docs)]
        q = await _call(ctx, self.endpoints, "mcp-bid-leveler", "extract_quote", {
            "vendor_id": vendor, "rev": artifact.revision, "package_id": inputs["package_id"],
            "parsed_doc_refs": parsed_refs, "scope_items": inputs["scope_items"],
        })
        ref = _put(ctx, q)
        conflict = await self._attachment_conflict(ctx, artifact, vendor, q)
        if conflict is not None and conflict["excluded"]:
            return self._excluded(ctx, vendor, mail, {"source": "ATTACHMENT_TEXT_CONFLICT", "status": "CONFLICT_OPEN",
                                                      "conflicts": conflict["conflicts"], "hitl_id": conflict["hitl_id"],
                                                      "decision": conflict["decision"]})
        result = {"vendor_id": vendor, "result_ref": ref, "message_id": mail["message_id"], "parsed_doc_refs": parsed_refs}
        if conflict is not None:
            result["text_attachment_conflict"] = {"decision": conflict["decision"], "hitl_id": conflict["hitl_id"],
                                                  "conflicts": conflict["conflicts"]}
        return await self._evaluate(ctx, params, vendor, q, ref, result)


async def _forecast(ctx, endpoints, quote, award_date, need_date):
    env = await _call(ctx, endpoints, "mcp-schedule-risk", "forecast_delivery", {
        "vendor_id": quote["vendor_id"], "lead_time": quote["lead_time"],
        "award_date": award_date, "need_date": need_date,
    })
    return env


def quote_validity(env: dict[str, Any]) -> dict[str, Any] | None:
    """R-67: parse the ``QUOTE_VALIDITY`` warning of extract_quote (``key=value; ...``). The compare with the award date is
    deterministic Python in ``Recommend``."""
    for w in env.get("warnings") or []:
        if w.get("code") == "QUOTE_VALIDITY":
            kv = dict(re.findall(r"(\w+)=([^;]*)", w.get("message", "")))
            return {"valid_until": kv.get("valid_until", "unknown").strip(), "quote_date": kv.get("quote_date", "unknown").strip(),
                    "message": w.get("message", "")}
    return None


def forecast_flags(env: dict[str, Any]) -> list[dict[str, Any]]:
    """R-56: surface the specialist's own flags (PRIOR_BAND, LEAD_BASIS_ASSUMED) and its confidence band in our output."""
    band = (env.get("confidence") or {}).get("band")
    return [{"code": w["code"], "message": w.get("message", ""), "confidence_band": band}
            for w in env.get("warnings") or [] if w.get("code") in {"PRIOR_BAND", "LEAD_BASIS_ASSUMED"}]


class ForecastQuote:
    node_type = "procurement.forecast"
    version = "0.1.0"
    side_effecting = False

    def __init__(self, endpoints):
        self.endpoints = endpoints

    async def run(self, ctx, params):
        quote_output = await ctx.upstream(params["quote"])
        if "compliance" not in quote_output:  # NO_BID, or a held email quote (``INCOMPLETE``): nothing to forecast
            return {"vendor_id": quote_output["vendor_id"], "disposition": quote_output.get("disposition", "NO_BID")}
        quote = json.loads(ctx.engine.store.blobs.get(quote_output["result_ref"]))["result"]
        inputs = await bind(ctx, params["input"])
        need_date = await ctx.constraint("required_on_site_date") or inputs["need_date"]
        env = await _forecast(ctx, self.endpoints, quote, inputs["award_date"], need_date)
        out = {"vendor_id": quote["vendor_id"], "schedule": env["result"], "need_date": need_date,
               "award_date": inputs["award_date"]}
        if flags := forecast_flags(env):
            out["forecast_flags"] = flags
        if reasons := hitl_reasons(f"mcp-schedule-risk/forecast_delivery:{quote['vendor_id']}", env):
            out["hitl"] = reasons  # R-22/R-56: #23's escalation turns a MEDIUM+ reason into a ticket; nothing duplicated here
        # R-11: latest-date sensitivity. Same quote, award moved to order_by (only when a valid, unexpired order_by lies
        # inside the window the forecaster accepts: as_of <= order_by < need, and order_by != the planned award).
        order_by, as_of = as_date(await ctx.constraint("order_by_date")), ctx.engine.clock.now().date()
        award, need = as_date(inputs["award_date"]), as_date(need_date)
        if order_by and award and need and as_of <= order_by < need and order_by != award:
            sens = await _forecast(ctx, self.endpoints, quote, order_by.isoformat(), need_date)
            out["schedule_at_order_by"] = {"award_date": order_by.isoformat(), **sens["result"]}
        return out


class VendorRfqEmail:
    """Ledgered RFQ addressed from the ERP vendor directory only (never-invent-vendors, E-31)."""

    node_type = "email.rfq"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    @staticmethod
    async def _vendor(ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any] | None:
        directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
        row = next((v for v in directory if v["vendor_id"] == params["vendor_id"]), None)
        if row is None or not row.get("prequalified") or row.get("status") != "ACTIVE":
            return None
        return row

    @staticmethod
    def _effect(row: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        return email_effect([row["rfq_email"]], params["subject"], params.get("body_text", ""),
                            mode=params.get("mode", "COMMIT"), vendor_id=row["vendor_id"])

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        row = await self._vendor(ctx, params)
        return [] if row is None else [self._effect(row, params)]  # an invalid vendor is refused by run() itself

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        vid = params["vendor_id"]
        row = await self._vendor(ctx, params)
        if row is None:
            raise EngineError("INVALID_INPUT", f"vendor {vid!r} is not an ACTIVE prequalified ERP vendor; RFQ refused")
        e = self._effect(row, params)
        async with _park_on_outage(ctx, self.endpoints["mcp-email"]):
            r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
        return {"message_id": r["external_ref"], "to_addrs": e["to_addrs"], "vendor_id": vid, "erp_ref": row["db_ref"]}


def _award_facts(ctx: NodeContext, rows: list[dict[str, Any]], quotes: dict[str, Any], best: dict[str, Any]) -> dict[str, Any]:
    """Deterministic money for the award (R-10): the PO carries the vendor's QUOTED price; the owner's leveling adders
    and the leveled total are shown beside it, never substituted for it. Terms and citations come from the quote."""
    row = next(r for r in rows if r["vendor_id"] == best["vendor_id"])
    quote = json.loads(ctx.engine.store.blobs.get(quotes[best["vendor_id"]]["result_ref"]))["result"]
    price = sum(li["amount"] for li in quote["line_items"])
    adders = [{"scope_item": a["scope_item"], "amount": a["amount"], "reason": a["reason"]} for a in row["adders"]]
    adder_sum = sum(a["amount"] for a in adders)
    if price != row["line_item_sum"] or price + adder_sum != row["leveled_total"]:
        raise EngineError("INTERNAL", f"{best['vendor_id']}: quote price {price} + adders {adder_sum} != leveled {row['leveled_total']}")
    lt = quote["lead_time"]
    terms = {"quote_rev": quote["rev"], "price_basis": "vendor quoted price (line-item sum); owner leveling adders excluded",
             "printed_total_usd": quote["printed_total"]["amount"],
             "lead_time": {k: lt.get(k) for k in ("raw", "basis", "lo_weeks", "hi_weeks", "ship_date", "approval_deadline")},
             "scope_not_in_quote": sorted(a["scope_item"] for a in adders)}
    cids = {quote["printed_total"]["citation_id"], lt["citation_id"], *(li["citation_id"] for li in quote["line_items"]),
            *(c for a in row["adders"] for c in a["citation_ids"])}
    return {"recommended_price_usd": price, "owner_adders_usd": adder_sum, "owner_adders": adders,
            "recommended_terms": terms, "award_citation_ids": sorted(cids)}


class Recommend:
    """Deterministic award rule over specialist outputs; the LLM never ranks."""

    node_type = "decide.recommend"
    version = "0.1.0"
    side_effecting = False

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        level_out = await ctx.upstream(params["level"])
        level = level_out["result"]
        inputs = await ctx.inputs()
        quotes = {o["vendor_id"]: o for p, o in inputs.items() if p.startswith(params["quote_prefix"])}
        forecasts = {o["vendor_id"]: o["schedule"] for p, o in inputs.items()
                     if p.startswith("schedule_risk:") and "schedule" in o}
        fflags = {o["vendor_id"]: o["forecast_flags"] for p, o in inputs.items()
                  if p.startswith("schedule_risk:") and o.get("forecast_flags")}
        need = await ctx.constraint("required_on_site_date") or await bind(ctx, params["need_date"])
        cap = await ctx.constraint("budget_cap_usd")
        at_order_by = {o["vendor_id"]: o["schedule_at_order_by"] for p, o in inputs.items()
                       if p.startswith("schedule_risk:") and "schedule_at_order_by" in o}
        dates = await self._dates(ctx, params, need, forecasts, at_order_by)
        excluded = {e["vendor_id"]: e["reason"] for e in level["excluded"]}
        rows = sorted(level["bid_tab"], key=lambda r: (r["leveled_total"], r["vendor_id"]))
        verdicts = []
        for r in rows:
            v, why = r["vendor_id"], []
            if v in excluded:
                why.append(f"excluded:{excluded[v]}")
            evaluation = quotes.get(v, {})
            compliance = evaluation.get("compliance")
            if compliance is None:
                why.append("no_compliance_result")
            else:
                why.extend(f"{f['verdict'].lower()}:{f['req_id']}" for f in compliance["findings"]
                           if f["verdict"] in {"CRITICAL_NON_COMPLIANCE", "UNVERIFIABLE"})
            s = forecasts.get(v, evaluation.get("schedule"))
            if s is None:
                why.append("no_schedule_result")
            elif s["dates"]["P80"] > need:
                why.append(f"p80_late:{s['dates']['P80']}>{need}")
            if cap is not None and r["leveled_total"] > cap:
                why.append(f"over_cap:{r['leveled_total']}>{cap}")
            if dates["order_by_status"] in {"EXPIRED", "UNPARSEABLE"}:
                why.append(f"order_by_{dates['order_by_status'].lower()}:{dates['order_by_date']}")
            flags = [f"forecast_{f['code'].lower()}:{f['confidence_band']}" for f in fflags.get(v, evaluation.get("forecast_flags")) or []]
            validity = evaluation.get("quote_validity")
            if validity:  # R-67: a deterministic date compare, flagged (not auto-excluded; a person decides)
                until, award = as_date(validity["valid_until"]), as_date(dates["planned_award_date"])
                if until is None:
                    flags.append("quote_validity_unknown")
                elif award and until < award:
                    flags.append(f"quote_expires_before_award:{until.isoformat()}<{award.isoformat()}")
            verdicts.append({"vendor_id": v, "rev": r["rev"], "leveled_total": r["leveled_total"],
                             "eligible": not why, "reasons": why, "flags": flags})
        for v in sorted(set(excluded) - {r["vendor_id"] for r in rows}):  # R-22: an excluded vendor must not vanish
            verdicts.append({"vendor_id": v, "rev": None, "leveled_total": None, "eligible": False,
                             "reasons": [f"excluded:{excluded[v]}"], "flags": []})
        escalations = await self._escalate(ctx, [*(level_out.get("hitl") or []),
                                                 *(r for _, o in sorted(inputs.items()) for r in o.get("hitl") or [])])
        best = next((x for x in verdicts if x["eligible"]), None)
        cheapest = rows[0]["vendor_id"] if rows else None
        award = _award_facts(ctx, rows, quotes, best) if best else {}
        infeasible = None if best else self._infeasible(verdicts, dates, cap, rows)
        return {**award, "dates": dates, "infeasible": infeasible,
                "flags": sorted({f"{x['vendor_id']}:{f}" for x in verdicts for f in x["flags"]}),
                "recommended_vendor": best["vendor_id"] if best else None,
                "recommended_rev": best["rev"] if best else None,
                "recommended_total_usd": best["leveled_total"] if best else None,
                "cheapest_leveled_vendor": cheapest,
                "premium_vs_cheapest_usd": (best["leveled_total"] - rows[0]["leveled_total"]) if best else None,
                "pct_of_budget_cap": round(best["leveled_total"] / cap, 4) if best and cap else None,
                "verdicts": verdicts, "escalations": escalations}

    @staticmethod
    async def _dates(ctx: NodeContext, params: dict[str, Any], need: str, forecasts: dict[str, Any],
                     at_order_by: dict[str, Any]) -> dict[str, Any]:
        """R-11. The planned award is stated; order_by is checked against a NAMED as-of clock (the engine's injectable
        clock, UTC date) and is never substituted for the award date. The forecast stays at the planned award, and a
        latest-date sensitivity (award at order_by) is reported beside it."""
        as_of = ctx.engine.clock.now().date()
        award = (await bind(ctx, params["award_date"])) if "award_date" in params else await ctx.constraint("planned_award_date")
        raw = await ctx.constraint("order_by_date")
        order_by = as_date(raw)
        if raw in (None, ""):
            status = "NOT_SET"
        elif order_by is None:
            status = "UNPARSEABLE"
        elif order_by < as_of:
            status = "EXPIRED"
        elif as_date(award) and order_by < as_date(award):
            status = "BEFORE_PLANNED_AWARD"
        else:
            status = "OK"
        sens = {v: {"award_date": s["award_date"], "p80": s["dates"]["P80"], "late_vs_need": s["dates"]["P80"] > need,
                    "p80_at_planned_award": forecasts[v]["dates"]["P80"] if v in forecasts else None}
                for v, s in sorted(at_order_by.items())}
        return {"as_of": as_of.isoformat(), "as_of_clock": "engine clock (UTC date)", "planned_award_date": award,
                "order_by_date": raw, "order_by_status": status, "need_date": need, "forecast_basis": "planned_award_date",
                "order_by_sensitivity": sens}

    @staticmethod
    def _infeasible(verdicts: list[dict[str, Any]], dates: dict[str, Any], cap: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """R-11/R-06: no award can be recommended. Name why and what could change it (each mitigation is a constraint_patch)."""
        status = dates["order_by_status"]
        mitigations: list[dict[str, Any]] = []
        if status == "EXPIRED":
            kind, summary = "ORDER_BY_EXPIRED", (f"The order-by deadline {dates['order_by_date']} is before the as-of date "
                                                 f"{dates['as_of']} ({dates['as_of_clock']}); no award can meet it.")
            mitigations += [{"action": "Confirm a new order-by date", "constraint_patch": {"order_by_date": "<YYYY-MM-DD>"}},
                            {"action": "Drop the order-by constraint if it no longer applies", "constraint_patch": {"order_by_date": None}}]
        elif status == "UNPARSEABLE":
            kind, summary = "ORDER_BY_UNPARSEABLE", f"The order-by date {dates['order_by_date']!r} is not an ISO date (YYYY-MM-DD)."
            mitigations.append({"action": "Restate the order-by date", "constraint_patch": {"order_by_date": "<YYYY-MM-DD>"}})
        else:
            kind, summary = "NO_ELIGIBLE_VENDOR", "No vendor is eligible: " + "; ".join(
                f"{x['vendor_id']} ({', '.join(x['reasons'])})" for x in verdicts)
            if cap is not None and rows and any(r.startswith("over_cap") for x in verdicts for r in x["reasons"]):
                low = rows[0]["leveled_total"]
                mitigations.append({"action": f"Raise the budget cap to at least USD {low:,} (lowest leveled total)",
                                    "constraint_patch": {"budget_cap_usd": low}})
            if any(r.startswith("p80_late") for x in verdicts for r in x["reasons"]):
                both = bool(dates["order_by_sensitivity"]) and all(s["late_vs_need"] for s in dates["order_by_sensitivity"].values())
                mitigations += [{"action": "Move the required on-site date later", "constraint_patch": {"required_on_site_date": "<YYYY-MM-DD>"}},
                                {"action": "Pull the planned award earlier or ask vendors to expedite", "constraint_patch": None}]
                if both:
                    summary += ". Late at the planned award and also at the order-by date."
            if any(r.startswith(("excluded", "critical", "unverifiable", "no_")) for x in verdicts for r in x["reasons"]):
                mitigations.append({"action": "Re-open bidding or request a revised quote", "constraint_patch": None})
        return {"kind": kind, "summary": summary, "mitigations": mitigations, "dates": dates,
                "vendor_reasons": {x["vendor_id"]: x["reasons"] for x in verdicts}}

    @staticmethod
    async def _escalate(ctx: NodeContext, reasons: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """R-22: a specialist reason that is blocking, or MEDIUM or worse, opens an escalation ticket here, so the award
        ticket (a descendant of this node) cannot open until a person has seen it. Lower reasons are recorded, not ticketed.
        The ticket carries the reason's citations and no effects, so approving it mints no dispatch receipt."""
        seen: dict[str, dict[str, Any]] = {}
        for r in reasons:
            seen.setdefault(sha256_hex(canonical([r["source"], r["trigger_type"], r["message"]]))[:16], r)
        out = []
        for key, r in sorted(seen.items(), key=lambda kv: (kv[1]["source"], kv[0])):
            entry = {**r, "blocking": bool(r["envelope_blocking"] or r["severity"] in _TICKET_SEVERITIES)}
            if entry["blocking"]:
                res = await ctx.ask_human(
                    trigger_type=r["trigger_type"] if r["trigger_type"] in _TRIGGERS else "LOW_CONFIDENCE",
                    severity=r["severity"] if r["severity"] in {"INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"} else "MEDIUM",
                    title=f"Escalation: {r['message'][:100]}",
                    question=f"{r['message']} (reported by {r['source']}, envelope {r['envelope_status']}). "
                             "Acknowledge to continue to the award recommendation, or stop the award.",
                    options=[{"option_id": "approve", "label": "Acknowledge", "effect": "Continue; no external effect"},
                             {"option_id": "reject", "label": "Stop", "effect": "Stop the award"}],
                    citation_ids=r["citation_ids"], proposed_diff={"escalation": r}, key=f"escalation:{key}")
                if res["status"] != "APPROVED":
                    raise NodeRejected(f"Escalation not acknowledged: {r['message'][:120]}")
                entry["hitl_id"] = res["hitl_id"]
            out.append(entry)
        return out



def po_effect(rec: dict[str, Any], hitl_id: str, project: dict[str, Any]) -> dict[str, Any]:
    """The one canonical PO DRAFT: shown in the award ticket, hashed into its receipt, and dispatched by ``po_draft``."""
    args = {"vendor_id": rec["recommended_vendor"], "erp_item_id": project["erp_item_id"],
            "budget_code": project["budget_code"], "amount_usd": rec["recommended_price_usd"],
            "terms": rec["recommended_terms"], "hitl_approval_id": hitl_id}
    return effect_record("erp", "create_po_draft", args, "DRAFT", vendor_id=args["vendor_id"],
                         amount_usd=args["amount_usd"], terms=args["terms"], owner_adders_usd=rec["owner_adders_usd"],
                         leveled_total_usd=rec["recommended_total_usd"])


class ApproveAward:
    node_type = "procurement.award_approval"
    version = "0.1.0"
    side_effecting = False
    approval = True

    @staticmethod
    async def _infeasible(ctx: NodeContext, rec: dict[str, Any]) -> dict[str, Any]:
        """R-06/R-11: no award is possible. Open a ticket with mitigations instead of failing the node. It carries no
        effects (the PO preview is empty without a vendor), so acknowledging it mints no receipt and creates no PO."""
        inf = rec.get("infeasible") or {"kind": "NO_ELIGIBLE_VENDOR", "summary": "No eligible vendor.", "mitigations": []}
        titles = {"ORDER_BY_EXPIRED": "Order-by deadline expired", "ORDER_BY_UNPARSEABLE": "Infeasible award: order-by date unusable"}

        async def packet(hitl_id: str) -> dict[str, Any]:
            return {**rec, "effects": await ctx.gated_effects(pending={"hitl_id": hitl_id, **rec})}

        res = await ctx.ask_human(
            trigger_type="SCHEDULE_RISK" if inf["kind"].startswith("ORDER_BY") else "BUDGET_THRESHOLD", severity="HIGH",
            title=titles.get(inf["kind"], "Infeasible award: no eligible vendor"),
            question=inf["summary"] + " Mitigations: " + "; ".join(m["action"] for m in inf["mitigations"])
                     + ". Edit with a constraint_patch to re-plan, or acknowledge to close with no award.",
            options=[{"option_id": "ack", "label": "Acknowledge: no award", "effect": "No PO is created"}],
            proposed_diff=packet, key=f"infeasible:{inf['kind']}")
        if res["status"] != "APPROVED":
            raise NodeRejected("Infeasible award was not acknowledged")
        return {"hitl_id": res["hitl_id"], **rec}

    @staticmethod
    async def _changes_since_approval(ctx: NodeContext, rec: dict[str, Any]) -> dict[str, Any] | None:
        """The award was approved before (an earlier generation of this node) and the evidence then changed, e.g. a
        vendor re-priced after the approval but before the PO draft. Shown to the approver as an old -> new diff. The
        earlier approval's receipt is bound to the old ``request_hash`` and that node generation, so it can never
        release the new PO; this diff only explains why a fresh approval is being asked for. Live read, not a node read
        (it must not change the evidence revision)."""
        prior = await ctx.engine.store.read(lambda c: c.execute(
            "SELECT h.hitl_id, h.proposed_diff, h.resolved_by, (SELECT group_concat(r.status) FROM dispatch_receipts r"
            " WHERE r.hitl_id=h.hitl_id) AS receipts FROM hitl_requests h WHERE h.job_id=? AND h.node_id=?"
            " AND h.status='APPROVED' ORDER BY h.resolved_at DESC, h.hitl_id DESC LIMIT 1",
            (ctx.job_id, ctx.node_id)).fetchone())
        old = json.loads(prior["proposed_diff"]) if prior is not None and prior["proposed_diff"] else None
        if not isinstance(old, dict) or old.get("recommended_vendor") is None:
            return None
        diff: dict[str, Any] = {}
        for field_, key in (("vendor", "recommended_vendor"), ("rev", "recommended_rev")):
            if old.get(key) != rec.get(key):
                diff[field_] = {"approved": old.get(key), "proposed": rec.get(key)}
        for field_, key in (("vendor_price_usd", "recommended_price_usd"), ("leveled_total_usd", "recommended_total_usd")):
            if old.get(key) != rec.get(key) and None not in (old.get(key), rec.get(key)):
                diff[field_] = {"approved": old[key], "proposed": rec[key], "delta": rec[key] - old[key]}
        if not diff:
            return None
        return {"approval_hitl_id": prior["hitl_id"], "approved_by": prior["resolved_by"],
                "approved_effect_dispatched": "CONSUMED" in (prior["receipts"] or "").split(","), **diff}

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        rec = await ctx.upstream(params["recommendation"])
        vendor = rec["recommended_vendor"]
        if vendor is None:
            return await ApproveAward._infeasible(ctx, rec)

        changes = await ApproveAward._changes_since_approval(ctx, rec)

        async def packet(hitl_id: str) -> dict[str, Any]:
            return {**rec, "pricing": {"vendor_price_usd": rec["recommended_price_usd"],
                                       "owner_adders_usd": rec["owner_adders_usd"],
                                       "leveled_total_usd": rec["recommended_total_usd"]},
                    **({"changes_since_approval": changes} if changes else {}),
                    "effects": await ctx.gated_effects(pending={"hitl_id": hitl_id, **rec})}

        price = changes.get("vendor_price_usd") if changes else None
        result = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
            title=f"Approve {vendor} Rev {rec['recommended_rev']}",
            question=(f"Create a purchase order draft for {vendor} at USD {rec['recommended_price_usd']:,} (vendor quote). "
                      f"Owner adders USD {rec['owner_adders_usd']:,} give the leveled comparison total "
                      f"USD {rec['recommended_total_usd']:,}. Planned award date {rec['dates']['planned_award_date']} "
                      f"(order-by {rec['dates']['order_by_date'] or 'not set'}; as-of {rec['dates']['as_of']}, "
                      f"{rec['dates']['as_of_clock']})."
                      + (f" Flags: {', '.join(rec['flags'])}." if rec.get("flags") else "")
                      + (f" PRICE CHANGED since approval {changes['approval_hitl_id']}: vendor price USD "
                         f"{price['approved']:,} -> USD {price['proposed']:,} ({price['delta']:+,}). That approval no "
                         "longer authorizes this purchase order." if price else "")),
            options=[{"option_id": "approve", "label": "Approve", "effect": "Create the draft"},
                     {"option_id": "reject", "label": "Reject", "effect": "Stop the award"}],
            citation_ids=rec["award_citation_ids"], proposed_diff=packet)
        if result["status"] != "APPROVED":
            raise NodeRejected("Award was not approved")
        return {"hitl_id": result["hitl_id"], **rec}


class DraftPurchaseOrder:
    node_type = "procurement.po_draft"
    version = "0.1.0"
    side_effecting = True

    def __init__(self, endpoints: dict[str, McpEndpoint]) -> None:
        self.endpoints = endpoints

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        if pending is None or ctx.node_id != params["approval"] or pending.get("recommended_vendor") is None:
            return []  # only the award approval can render this PO; any other gate leaves it without a receipt
        return [po_effect(pending, pending["hitl_id"], await ctx.upstream(params["context"]))]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        approval = await ctx.upstream(params["approval"])
        if approval.get("recommended_vendor") is None:  # R-06/R-11: an acknowledged infeasible award creates no PO
            return {"skipped": "NO_AWARD", "reason": (approval.get("infeasible") or {}).get("kind")}
        project = await ctx.upstream(params["context"])
        e = po_effect(approval, approval["hitl_id"], project)
        endpoint = self.endpoints["mcp-erp"]
        async with _park_on_outage(ctx, endpoint):
            # Probe the system of record BEFORE the ledger prepares (and consumes the approval receipt): a known ERP outage
            # parks the node with nothing prepared, so evidence that changes during the outage (a re-priced quote)
            # re-opens the approval cleanly instead of leaving a PREPARED row bound to the superseded price.
            if not await endpoint.check_health():
                raise ConnectorUnavailable(f"{endpoint.server} is unreachable; no purchase order was prepared")
            return await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])


PROCUREMENT_SERVERS = {"mcp-doc-parser", "mcp-bid-leveler", "mcp-spec-compliance", "mcp-schedule-risk",
                       "mcp-email", "mcp-erp", "mcp-schedule"}


def outbound_handlers(endpoints: dict[str, McpEndpoint]) -> dict[str, Any]:
    handlers = (McpCall(endpoints), ReadProcurementContext(), EvaluateQuote(endpoints), ForecastQuote(endpoints), VendorRfqEmail(endpoints),
                Recommend(), ApproveAward(), DraftPurchaseOrder(endpoints), MailSend())
    from amber_harness.submittal_nodes import submittal_handlers  # local: that module imports this one

    return {**{h.node_type: h for h in handlers}, **submittal_handlers(endpoints)}


def endpoints_from_config(servers: list[dict[str, Any]]) -> dict[str, McpEndpoint]:
    return {
        server["server"]: McpEndpoint(
            server["server"], server["url"],
            timeout_s=float(server.get("timeout_s", 120)),
            max_concurrency=int(server.get("max_concurrency", 4)),
            failure_threshold=int(server.get("failure_threshold", 3)),
            breaker_seconds=float(server.get("breaker_seconds", 30)),
            bearer_token_env=server.get("bearer_token_env"),
        )
        for server in servers if server.get("enabled")
    }


# =====================================================================================================================
# E5 (#39): approved outbound mail. The send is gated by (1) the single-use receipt bound to the exact packet
# (ledger.py/receipts.py), (2) the E1 mandate gate below when identity is enabled, and (3) the elicitation bridges that
# answer the vendor MCP server's own "really send?" form from that same receipt, never auto-accepting.
# =====================================================================================================================
@dataclass(frozen=True)
class Dispatch:
    """The effect currently being dispatched (set around ``connector.act`` so the elicitation bridge can see it)."""
    job_id: str
    node_id: str
    key: str
    approver: str
    recipients: tuple[str, ...]


CURRENT_DISPATCH: contextvars.ContextVar[Dispatch | None] = contextvars.ContextVar("amber_current_dispatch", default=None)


class MandateDenied(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class IdentityMandateGate:
    """E1 ``Authorizer.authorize_action`` at dispatch. The approver recorded on the receipt (``human:user:<id>``) is the
    principal; the job's tenant/project scope comes from the identity store. Fail closed: an unscoped job or an approver that
    is not a provisioned user is refused, except the explicit local-dev static principal (mandate-exempt, and audited as such)."""

    def __init__(self, store: Any, authorizer: Any) -> None:
        self.store, self.authorizer = store, authorizer

    def check(self, *, job_id: str, approver: str, recipients: tuple[str, ...]) -> None:
        from amberd.identity.models import ActionSpec, AuthorizationError, Permission, Principal

        who = approver.removeprefix("human:")
        scope = self.store.resource_scope("job", job_id)
        if who == "legacy_static":
            principal = Principal(actor="legacy_static", tenant_id="legacy", user_id=None, auth_method="legacy_static", legacy=True)
            project = scope["project_id"] if scope else ""
        elif scope is None:
            raise MandateDenied("CROSS_TENANT_OR_UNKNOWN_PROJECT", f"job {job_id} has no tenant/project scope in the identity store")
        elif not who.startswith("user:"):
            raise MandateDenied("APPROVER_NOT_A_USER", f"approver {approver!r} is not a provisioned user; an effect needs a mandate")
        else:
            principal = Principal(actor=who, tenant_id=scope["tenant_id"], user_id=who.removeprefix("user:"), auth_method="dispatch")
            project = scope["project_id"]
        try:
            self.authorizer.authorize_action(principal, project, ActionSpec(Permission.SEND_MESSAGE, recipients=tuple(recipients)))
        except AuthorizationError as e:
            raise MandateDenied(e.code, e.message) from None


def mandate_gate_from_env(environ: Mapping[str, str] | None = None) -> IdentityMandateGate | None:
    """``None`` (no gate; the Round 1 demo is unchanged) unless ``AMBER_IDENTITY_DB`` is set."""
    env = os.environ if environ is None else environ
    path = env.get("AMBER_IDENTITY_DB")
    if not path:
        return None
    from amberd.identity.mandates import Authorizer
    from amberd.identity.store import IdentityStore

    store = IdentityStore(path)
    return IdentityMandateGate(store, Authorizer(store))


class ApprovedMailConnector:
    """Wraps a mail connector (e.g. ``mcp_gmail.sender.GmailOutboundConnector``) for the ledger: mandate check at dispatch,
    dispatch context for the elicitation bridge, and translation of the connector's typed refusals to engine errors."""

    def __init__(self, inner: Any, engine: Any, gate: IdentityMandateGate | None = None) -> None:
        self.inner, self.engine, self.gate = inner, engine, gate
        self.name = inner.name

    @staticmethod
    def _recipients(args: dict[str, Any]) -> tuple[str, ...]:
        return tuple(dict.fromkeys([*args.get("to_addrs", ()), *args.get("cc_addrs", ()), *args.get("bcc_addrs", ())]))

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        info = await self.engine.store.read(lambda c: c.execute(
            "SELECT l.job_id, l.node_id, r.approver FROM idempotency_ledger l LEFT JOIN dispatch_receipts r"
            " ON r.consumed_idem_key=l.idem_key WHERE l.idem_key=?", (idempotency_key,)).fetchone())
        if info is None or info["approver"] is None:
            raise EngineError("CONFLICT", "no ledger row / receipt backs this send")
        d = Dispatch(info["job_id"], info["node_id"], idempotency_key, info["approver"], self._recipients(args))
        if self.gate is not None and mode == "COMMIT":
            try:
                self.gate.check(job_id=d.job_id, approver=d.approver, recipients=d.recipients)
            except MandateDenied as e:
                raise EngineError("CONFLICT", f"mandate refused the send: {e}") from e
        tok = CURRENT_DISPATCH.set(d)
        try:
            return await self.inner.act(action, args, idempotency_key=idempotency_key, mode=mode)
        except Exception as e:
            kind = getattr(e, "amber_kind", None)
            if kind == "refused":
                raise EngineError("UPSTREAM_ERROR", str(e)) from e
            if kind == "invalid":
                raise EngineError("INVALID_INPUT", str(e)) from e
            if kind == "not_delivered":
                raise EngineError("UPSTREAM_ERROR", str(e), retryable=True) from e
            raise
        finally:
            CURRENT_DISPATCH.reset(tok)

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        return await self.inner.lookup(action, idempotency_key=idempotency_key)

    async def probe(self, action: str, *, idempotency_key: str) -> dict[str, Any]:
        return await self.inner.probe(action, idempotency_key=idempotency_key)

    async def operator_release(self, action: str, **kw: Any) -> None:
        await self.inner.operator_release(action, **kw)


_ADDR_IN_TEXT = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _fill_confirm_form(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Content for a pure confirmation form (only boolean properties), else None. Never invents any other value."""
    props = schema.get("properties") or {}
    if not props or any(p.get("type") != "boolean" for p in props.values()):
        return None
    return {k: True for k in props}


class HitlElicitationBridge:
    """``ElicitationBridge`` (E3 adapter contract) for elicitations the receipt cannot answer: opens an Amber HITL ticket whose
    payload is ``{server, message, requested_schema, tool, trace_id}`` and waits for the human decision through the normal
    nonce-checked ``resolve_hitl`` path. APPROVED -> accept (content = the JSON object in the approval comment, else a
    pure-boolean confirm form); REJECTED -> decline; EDITED/SUPERSEDED/expired/timeout -> cancel. Never accepts without a
    recorded human decision."""

    def __init__(self, engine: Any, *, timeout_s: float = 900.0, poll_s: float = 0.25) -> None:
        self.engine, self.timeout_s, self.poll_s = engine, timeout_s, poll_s

    async def request_approval(self, server: str, message: str, requested_schema: dict[str, Any],
                               context: dict[str, Any]) -> ElicitationDecision:
        d = CURRENT_DISPATCH.get()
        if d is None:
            return ElicitationDecision("decline")  # no dispatch to attach a ticket to
        key = f"elicit:{d.key}:{sha256_hex(canonical({'m': message, 's': requested_schema}))[:16]}"
        gen = await self.engine.store.read(lambda c: core.node_generation(c, d.job_id, d.node_id))
        hid = hitl_id_for(d.job_id, d.node_id, gen, key)
        existing = await self.engine.store.read(lambda c: c.execute("SELECT 1 FROM hitl_requests WHERE hitl_id=?", (hid,)).fetchone())
        if existing is None:
            ticket = core.new_ticket(
                d.job_id, d.node_id, gen, trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
                title=f"{server} asks for confirmation", question=message,
                options=[{"option_id": "approve", "label": "Approve", "effect": "accept"},
                         {"option_id": "reject", "label": "Reject", "effect": "decline"}],
                proposed_diff={"elicitation": {"server": server, "message": message, "requested_schema": requested_schema,
                                               "tool": context.get("tool"), "trace_id": context.get("trace_id")}}, key=key)
            await self.engine.store.tx(lambda c: emit(
                c, d.job_id, "HITL_OPENED", node_id=d.node_id, payload={"hitl_id": ticket["id"], "elicitation": True},
                proj=[{"t": "hitl", "status": "OPEN", **ticket}]))
        waited = 0.0
        while True:
            row = await self.engine.store.read(lambda c: c.execute(
                "SELECT status, resolution FROM hitl_requests WHERE hitl_id=?", (hid,)).fetchone())
            if row is not None and row["status"] != "OPEN":
                break
            if waited >= self.timeout_s:
                return ElicitationDecision("cancel")
            await asyncio.sleep(self.poll_s)
            waited += self.poll_s
        if row["status"] == "REJECTED":
            return ElicitationDecision("decline")
        if row["status"] != "APPROVED":
            return ElicitationDecision("cancel")
        comment = (json.loads(row["resolution"]) or {}).get("comment")
        try:
            content = json.loads(comment) if comment else _fill_confirm_form(requested_schema)
        except ValueError:
            content = None
        return ElicitationDecision("accept", content) if isinstance(content, dict) else ElicitationDecision("decline")


class ReceiptElicitationBridge:
    """Answers the vendor's own "send this?" form FROM the approved receipt of the effect being dispatched.

    Accept only if (a) a dispatch is in progress and its consumed receipt is still valid, (b) every address mentioned in the
    server's message is a recipient of the approved packet (the server must not be asking about a different send), and
    (c) the form is a pure confirmation (booleans only). Anything else goes to ``fallback`` (a human ticket) or is declined."""

    def __init__(self, engine: Any, fallback: Any | None = None) -> None:
        self.engine, self.fallback = engine, fallback
        self.accepted: list[str] = []

    async def request_approval(self, server: str, message: str, requested_schema: dict[str, Any],
                               context: dict[str, Any]) -> ElicitationDecision:
        d = CURRENT_DISPATCH.get()
        if d is None:
            return ElicitationDecision("decline")
        why = await self.engine.store.read(lambda c: receipts.authorize(
            c, job_id=d.job_id, key=d.key, request_hash="", claim=False, node_id=""))
        if why is not None:
            return ElicitationDecision("decline")
        allowed = {a.lower() for a in d.recipients}
        if any(a.lower() not in allowed for a in _ADDR_IN_TEXT.findall(message)):
            return ElicitationDecision("decline")  # the server is asking about a send the approver did not see
        content = _fill_confirm_form(requested_schema)
        if content is None:
            return await self.fallback.request_approval(server, message, requested_schema, context) if self.fallback else ElicitationDecision("decline")
        self.accepted.append(d.key)
        return ElicitationDecision("accept", content)


# ------------------------------------------------------------------------------- mail.send node (multi-turn aware)
class MailSend:
    """Approved, ledgered email through the official Gmail MCP connector (``mcp_gmail.sender``).

    Multi-turn (clarifications, quote revisions, reminders, escalations): ``reply_to_node`` names an upstream ``mail.send``
    node whose recorded ``thread_id``/``message_id`` bind this message to the same Gmail thread; ``in_reply_to`` /
    ``references`` are carried in the packet. Every change of recipient, body, attachment or thread binding changes the packet
    hash, so the previous approval cannot release it: a fresh approval of the new exact packet is required."""

    node_type = "mail.send"
    version = "0.1.0"
    side_effecting = True

    @staticmethod
    async def _effect_node(ctx: NodeContext, params: dict[str, Any]) -> str:
        """The mail node this packet belongs to. ``preview`` runs in the APPROVAL node's context, so the node is found by its
        params; two mail nodes with byte-identical params are refused (add a distinguishing ``send_id``)."""
        if ctx.node_type == "mail.send":
            return ctx.node_id
        want = canonical(params)
        rows = await ctx.engine.store.read(lambda c: c.execute(
            "SELECT node_id, params FROM dag_nodes WHERE job_id=? AND node_type='mail.send' ORDER BY node_id", (ctx.job_id,)).fetchall())
        hits = [r["node_id"] for r in rows if canonical(json.loads(r["params"])) == want]
        if len(hits) != 1:
            raise EngineError("INVALID_INPUT", f"cannot bind the mail packet to one node ({len(hits)} mail.send nodes have these "
                                               "params); give each a distinct send_id")
        return hits[0]

    @staticmethod
    async def _packet(ctx: NodeContext, params: dict[str, Any]) -> Any:
        from mcp_gmail.sender import AttachmentRef, render_packet  # lazy: only mail jobs need the gmail package

        thread_id, reply_to = params.get("thread_id"), params.get("reply_to_message_id")
        refs = list(params.get("references") or [])
        if params.get("reply_to_node"):
            up = await ctx.upstream(params["reply_to_node"])
            thread_id, reply_to = up.get("thread_id") or thread_id, up.get("message_id") or reply_to
            refs += [r for r in up.get("references", []) if r not in refs]
        atts = [AttachmentRef(a["filename"], a["sha256"], a.get("mime_type", "application/octet-stream")) for a in params.get("attachments", [])]
        return render_packet(ctx.job_id, await MailSend._effect_node(ctx, params), to=params["to_addrs"], subject=params["subject"],
                             body_text=params.get("body_text", ""), cc=params.get("cc_addrs"), bcc=params.get("bcc_addrs"),
                             attachments=atts, thread_id=thread_id, reply_to_message_id=reply_to,
                             in_reply_to=params.get("in_reply_to"), references=refs)

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        p = await self._packet(ctx, params)
        return [receipts.effect_record(params.get("connector", "gmail"), "send_email", p.args(), params.get("mode", "COMMIT"),
                                       to_addrs=list(p.to), subject=p.subject, body=p.rendered_body(), packet=p.preview())]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        p = await self._packet(ctx, params)
        r = await ctx.side_effect(params.get("connector", "gmail"), "send_email", p.args(), mode=params.get("mode", "COMMIT"))
        return {"message_id": r["external_ref"], "thread_id": r.get("thread_id"), "correlation_id": p.correlation_id,
                "to_addrs": list(p.to), "references": list(p.references)}
