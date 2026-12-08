"""Built-in, domain-free node handlers. Domain nodes (extract, level, compliance, ...) register
alongside these in later waves; every handler output is a pure function of its recorded inputs."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from amber_harness import core
from amber_harness.clock import iso
from amber_harness.context import NodeContext, NodeRejected
from amber_harness.events import canonical, sha256_hex
from amber_harness.receipts import effect_record


def email_effect(to_addrs: list[str], subject: str, body_text: str, *, mode: str = "COMMIT", connector: str = "email",
                 action: str = "send_email", extra_args: dict[str, Any] | None = None,
                 **display: Any) -> dict[str, Any]:
    """The canonical rendered email effect: what the approver sees is exactly what the ledger hashes and dispatches."""
    args = {"to_addrs": to_addrs, "subject": subject, "body_text": body_text, **(extra_args or {})}
    return effect_record(connector, action, args, mode, to_addrs=to_addrs, subject=subject, body=body_text, **display)


class _Base:
    version = "0.1.0"
    side_effecting = False
    node_type = ""


class Derive(_Base):
    """Deterministic combinator: output = digest of all parent outputs (+ params, + declared reads)."""

    node_type = "derive"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        ins = await ctx.inputs()
        extra: dict[str, Any] = {}
        for key in params.get("constraints", []):
            extra[f"constraint:{key}"] = await ctx.constraint(key)
        for name in params.get("artifacts", []):
            extra[f"artifact:{name}"] = (await ctx.read_artifact(name)).artifact_id
        return {"node": ctx.node_id, "digest": sha256_hex(canonical({"in": ins, "extra": extra, "p": params}))}


class ArtifactRead(_Base):
    """Read one source artifact by logical name (stand-in for doc parsing until mcp-doc-parser)."""

    node_type = "artifact.read"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        a = await ctx.read_artifact(params["logical_name"])
        return {"logical_name": a.logical_name, "artifact_id": a.artifact_id, "revision": a.revision,
                "byte_size": len(a.data)}


class ArtifactCollect(_Base):
    """Read every listed artifact that exists (missing ones are skipped, not guessed)."""

    node_type = "artifact.collect"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        from amber_harness.core import EngineError
        await ctx.inputs()
        got: dict[str, str] = {}
        for name in params["logical_names"]:
            try:
                got[name] = (await ctx.read_artifact(name)).artifact_id
            except EngineError as e:
                if e.code != "NOT_FOUND":
                    raise
        return {"collected": got, "missing": sorted(set(params["logical_names"]) - set(got))}


class HitlApproval(_Base):
    node_type = "hitl.approval"
    approval = True

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        ins = await ctx.inputs()
        effects = await ctx.gated_effects()
        res = await ctx.ask_human(
            trigger_type=params.get("trigger_type", "IRREVERSIBLE_ACTION"), severity=params.get("severity", "HIGH"),
            title=params.get("title", f"Approve {ctx.node_id}"),
            question=params.get("question", f"Approve the step {ctx.node_id}?"),
            options=params.get("options", [{"option_id": "approve", "label": "Approve", "effect": "continue"},
                                           {"option_id": "reject", "label": "Reject", "effect": "stop"}]),
            citation_ids=params.get("citation_ids"),
            proposed_diff={"inputs": sha256_hex(canonical(ins)), "effects": effects})
        if res["status"] == "REJECTED":
            raise NodeRejected(f"{ctx.node_id} rejected by {res.get('resolved_by')}")
        return {"decision": res["decision"], "option_id": res.get("option_id"), "hitl_id": res["hitl_id"]}


class EmailSend(_Base):
    """Ledgered email (RFQ, reminder, clarification). Output is the stable Message-ID only."""

    node_type = "email.send"
    side_effecting = True

    @staticmethod
    def _effect(params: dict[str, Any]) -> dict[str, Any]:
        extra = {k: params[k] for k in ("thread_id", "in_reply_to") if params.get(k)}
        return email_effect(params["to_addrs"], params["subject"], params.get("body_text", ""),
                            mode=params.get("mode", "COMMIT"), connector=params.get("connector", "email"),
                            action=params.get("action", "send_email"), extra_args=extra)

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [self._effect(params)]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.inputs()
        e = self._effect(params)
        r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"],
                                  compensation={"connector": "email", "action": "send_email",
                                                "args": {"to_addrs": params["to_addrs"],
                                                         "subject": f"RETRACTION: {params['subject']}",
                                                         "body_text": "Please disregard the previous message."}})
        return {"message_id": r["external_ref"], "to_addrs": params["to_addrs"]}


class WaitEvent(_Base):
    """Durable wait for an external event; ``reply_to`` = an upstream email node whose Message-ID the
    awaited message must answer (In-Reply-To). QUORUM via ``quorum`` + ``distinct``.

    ``timeout_at`` (ISO) or ``timeout_after`` (``{days|hours|minutes: n}`` from the engine clock when the wait first
    opens) bounds the wait. The output ``status`` is SATISFIED or TIMED_OUT. A reply that is already in the log wins
    over a timeout that fired for the same wait (an arrival at the deadline is a quote, not a silence). A TIMED_OUT
    output is a SIGNAL for the reminder/escalation chain; it never feeds a quote parser (see ``QuoteEscalationWait``)."""

    node_type = "wait.event"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        ins = await ctx.inputs()
        where = dict(params.get("where", {}))
        if params.get("reply_to"):
            # The validator allows any ancestor email, including the original request in later loop iterations.
            reply = params["reply_to"]
            where["in_reply_to"] = (ins[reply] if reply in ins else await ctx.upstream(reply))["message_id"]
        kind = "QUORUM" if params.get("quorum") else "EVENT"
        timeout_at = params.get("timeout_at")
        if not timeout_at and params.get("timeout_after"):
            timeout_at = iso(ctx.engine.clock.now() + timedelta(**params["timeout_after"]))
        res = await ctx.wait_for(where=where, kind=kind, quorum=params.get("quorum"), distinct=params.get("distinct"),
                                 timeout_at=timeout_at)
        status = "SATISFIED" if res["status"] == "TIMED_OUT" and res["events"] else res["status"]
        return {"status": status, "matched": sorted(canonical(e) for e in res["events"])}


async def quote_received(ctx: NodeContext, where: dict[str, Any]) -> bool:
    """True when an event matching ``where`` is already in the job's log (live read, not recorded as a node read)."""
    spec = {"event_type": "EXTERNAL_EVENT_RECEIVED", "where": where, "kind": "EVENT"}
    return await ctx.engine.store.read(lambda c: bool(core._matching_events(c, ctx.job_id, spec)))


class QuoteReminderApproval(HitlApproval):
    """The approval gate in front of a vendor reminder. Skipped (no ticket) when the quote already arrived; otherwise
    an ordinary approval whose ticket carries the rendered reminder effect, so its receipt releases exactly that send."""

    node_type = "quote.remind_approval"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        waited = await ctx.upstream(params["await"])
        if waited["status"] != "TIMED_OUT" or await quote_received(ctx, params.get("where", {})):
            return {"skipped": "QUOTE_RECEIVED"}
        return await super().run(ctx, params)


class VendorReminder(_Base):
    """Ledgered reminder email to one ERP-directory vendor; reachable only through ``quote.remind_approval``."""

    node_type = "email.remind"
    side_effecting = True

    @staticmethod
    async def _row(ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any] | None:
        directory = (await ctx.upstream(params["directory"]))["result"]["vendors"]
        row = next((v for v in directory if v["vendor_id"] == params["vendor_id"]), None)
        return row if row and row.get("prequalified") and row.get("status") == "ACTIVE" else None

    @staticmethod
    def _effect(row: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        return email_effect([row["rfq_email"]], params["subject"], params.get("body_text", ""),
                            mode=params.get("mode", "COMMIT"), vendor_id=row["vendor_id"], phase="reminder")

    async def preview(self, ctx: NodeContext, params: dict[str, Any], pending: dict[str, Any] | None) -> list[dict[str, Any]]:
        row = await self._row(ctx, params)
        return [] if row is None else [self._effect(row, params)]

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        if (await ctx.upstream(params["gate"])).get("skipped") or await quote_received(ctx, params.get("where", {})):
            return {"skipped": "QUOTE_RECEIVED"}
        row = await self._row(ctx, params)
        if row is None:
            raise core.EngineError("INVALID_INPUT", f"vendor {params['vendor_id']!r} is not an ACTIVE prequalified vendor")
        e = self._effect(row, params)
        r = await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])
        return {"message_id": r["external_ref"], "to_addrs": e["to_addrs"], "vendor_id": params["vendor_id"],
                "phase": "reminder"}


class QuoteEscalationWait(_Base):
    """The last stage of a quote wait, and the ONLY gate in front of quote parsing. If the post-reminder wait also
    timed out it opens ONE escalation ticket (the approver decides to keep waiting or stop); then it waits with no
    deadline for the real quote. It completes only with SATISFIED (a quote is in the log), so a TIMED_OUT result can
    never reach ``procurement.quote``."""

    node_type = "quote.escalate_wait"

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]:
        where = dict(params.get("where", {}))
        waited = await ctx.upstream(params["await"])
        escalated = False
        if waited["status"] == "TIMED_OUT" and not await quote_received(ctx, where):
            vendor = params.get("vendor_id", "the vendor")
            res = await ctx.ask_human(
                trigger_type="MISSING_DATA", severity="HIGH", title=f"Vendor silent: {vendor} has not quoted after a reminder",
                question=(f"{vendor} has not answered the RFQ or the approved reminder. Keep waiting for the quote, or stop "
                          "this job."),
                options=[{"option_id": "keep_waiting", "label": "Keep waiting", "effect": "Continue to wait for the quote"},
                         {"option_id": "stop", "label": "Stop", "effect": "Fail this step"}],
                proposed_diff={"vendor_id": vendor, "waited": waited["status"]}, key="silent")
            if res["status"] == "REJECTED":
                raise NodeRejected(f"{vendor} escalation: stopped by {res.get('resolved_by')}")
            escalated = True
        res = await ctx.wait_for(where=where, kind="EVENT")
        return {"status": "SATISFIED", "escalated": escalated, "matched": sorted(canonical(e) for e in res["events"])}


from amber_harness.composed_nodes import CompleteCheck, ComposedEmail  # noqa: E402  (catalog planner, #27 B; flag-gated at intake)

BUILTIN_HANDLERS = {h.node_type: h for h in (Derive(), ArtifactRead(), ArtifactCollect(), HitlApproval(), EmailSend(), WaitEvent(),
                                             QuoteReminderApproval(), VendorReminder(), QuoteEscalationWait(),
                                             ComposedEmail(), CompleteCheck())}
