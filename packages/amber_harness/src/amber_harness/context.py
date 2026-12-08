"""NodeContext: the only way a node handler touches the world (blueprint 4.2 handler contract).

Every read is recorded in ``node_reads`` (that is what makes invalidation graph-derived), every
side effect goes through the ledger, and waiting/asking a human raises ``Suspend`` (node -> WAITING;
it is re-run from the start when woken, which is safe because reads are pure and effects ledgered).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_harness import core, ledger
from amber_harness.brand import PRODUCT_NAME
from amber_harness.clock import iso
from amber_harness.events import canonical, sha256_hex
from amber_harness.ids import hitl_id_for, wait_id_for

if TYPE_CHECKING:
    from amber_harness.engine import Engine
    from amber_harness.telemetry import Span


class Suspend(Exception):
    _amber_ok = True  # a normal outcome for spans

    def __init__(self, *, wait_id: str, kind: str, spec: dict[str, Any], quorum_n: int | None = None,
                 wake_at: str | None = None, ticket: dict[str, Any] | None = None):
        super().__init__(f"suspend on {kind} {wait_id}")
        self.wait_id, self.kind, self.spec, self.quorum_n, self.wake_at, self.ticket = (
            wait_id, kind, spec, quorum_n, wake_at, ticket)


class NodeReopened(Suspend):
    """The run was abandoned because its approval was re-opened (expired receipt). The engine discards it: the effect
    node is no longer the live claim, so nothing is written for this run."""

    def __init__(self) -> None:
        super().__init__(wait_id="reopened", kind="EVENT", spec={})


class ConnectorRateLimited(ConnectorUnavailable):
    """A specialist hit a provider usage limit (``LlmRateLimited``). The engine parks the node until ``reset_at`` (default
    backoff when None) WITHOUT consuming an attempt and never marks it FAILED; past a bound it opens a ticket."""

    def __init__(self, message: str, reset_at: datetime | None = None):
        super().__init__(message)
        self.reset_at = reset_at


class NodeRejected(Exception):
    """A human rejected the step: the node FAILS without retry."""


class NodeHandler(Protocol):
    """``preview`` (effect nodes only) renders the exact effects ``run`` will dispatch, from the same code path, so an
    approval ticket can bind them. ``approval`` (handlers that gate effects) marks a node that opens such tickets."""

    node_type: str
    version: str
    side_effecting: bool

    async def run(self, ctx: NodeContext, params: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class ArtifactView:
    artifact_id: str
    logical_name: str
    revision: str
    kind: str
    meta: dict[str, Any]
    data: bytes


class NodeContext:
    def __init__(self, engine: Engine, *, job_id: str, node_id: str, node_type: str, params: dict[str, Any],
                 attempt: int, span: Span) -> None:
        self.engine, self.job_id, self.node_id, self.node_type = engine, job_id, node_id, node_type
        self.params, self.attempt, self.span = params, attempt, span
        self.reads: dict[tuple[str, str], str] = {}

    def _record(self, kind: str, key: str, version: str) -> None:
        self.reads[(kind, key)] = version

    def reads_list(self) -> list[dict[str, str]]:
        return [{"kind": k, "key": key, "version": v} for (k, key), v in sorted(self.reads.items())]

    # ---- reads ------------------------------------------------------------------------
    async def read_artifact(self, logical_name: str) -> ArtifactView:
        row = await self.engine.store.read(lambda c: core.latest_artifact(c, self.job_id, logical_name))
        if row is None:
            raise core.EngineError("NOT_FOUND", f"artifact {logical_name!r} not available to {self.node_id}")
        self._record("ARTIFACT", logical_name, row["artifact_id"])
        return ArtifactView(row["artifact_id"], logical_name, row["revision"], row["kind"], json.loads(row["meta"]),
                            self.engine.store.blobs.get(row["artifact_id"]))

    async def predecessor_id(self, artifact: ArtifactView) -> str | None:
        """The predecessor of this recorded artifact is immutable."""
        return await self.engine.store.read(lambda c: c.execute(
            "SELECT supersedes FROM artifacts WHERE artifact_id IN (?, ?) AND job_id=?",
            (artifact.artifact_id, f"{artifact.artifact_id}@{self.job_id}", self.job_id)).fetchone()[0])

    async def constraint(self, key: str) -> Any:
        gs = await self.engine.store.read(lambda c: json.loads(core.job_row(c, self.job_id)["goal_spec"]))
        val = gs.get(key)
        self._record("CONSTRAINT", key, sha256_hex(canonical(val)))
        return val

    async def upstream(self, node_id: str) -> dict[str, Any]:
        ref = await self.engine.store.read(
            lambda c: c.execute("SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?",
                                (self.job_id, node_id)).fetchone())
        if ref is None or ref[0] is None:
            raise core.EngineError("NOT_FOUND", f"{node_id} has no output yet")
        self._record("NODE_OUTPUT", node_id, ref[0])
        return json.loads(self.engine.store.blobs.get(ref[0]))

    async def inputs(self) -> dict[str, dict[str, Any]]:
        """Outputs of every parent that has one (records a NODE_OUTPUT read per parent)."""
        parents = await self.engine.store.read(
            lambda c: [r[0] for r in c.execute("SELECT from_node FROM dag_edges WHERE job_id=? AND to_node=? ORDER BY 1",
                                               (self.job_id, self.node_id))])
        out = {}
        for p in parents:
            try:
                out[p] = await self.upstream(p)
            except core.EngineError:
                continue
        return out

    # ---- effects ----------------------------------------------------------------------
    async def side_effect(self, connector: str, action: str, args: dict[str, Any], *, mode: str = "COMMIT",
                          compensation: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await ledger.side_effect(self.engine, job_id=self.job_id, node_id=self.node_id, connector=connector,
                                            action=action, args=args, mode=mode, compensation=compensation,
                                            parent_span_id=self.span.span_id)
        except ledger.ReceiptExpired as e:  # owner directive: re-open a re-rendered approval; never FAIL or skip the send
            await self.engine.store.tx(lambda c: core.reopen_approval(c, self.job_id, e.approval_node_id, self.node_id,
                                                                      reason=e.message))
            raise NodeReopened() from e
        except ledger.UnknownOutcome as e:
            await self._reconcile_unknown(e)
            return await self.side_effect(connector, action, args, mode=mode, compensation=compensation)

    async def _reconcile_unknown(self, e: ledger.UnknownOutcome) -> None:
        """The send may or may not have happened: open (or read back) the operator reconciliation ticket and park the node
        on it. Once a human resolved it, apply the decision to the ledger; the caller then re-runs the effect, which is
        answered from the COMMITTED row (delivered) or re-sent exactly once under the same key (not delivered)."""
        rnd = await self.engine.store.read(lambda c: ledger.unknown_round(c, self.job_id, e.key))
        res = await self.ask_human(
            trigger_type="IRREVERSIBLE_ACTION", severity="HIGH",
            title=f"Reconcile uncertain send: {e.connector}/{e.action}",
            question=(f"The outcome of {e.connector}/{e.action} (key {e.key[:12]}) is unknown: {e.reason}. {PRODUCT_NAME} will NOT "
                      "re-send. Check the provider's Sent items. Confirm it was delivered (put the provider message id in "
                      "the comment) or confirm it was NOT delivered (the same approved packet is then sent once)."),
            options=[{"option_id": "confirm_delivered", "label": "It was delivered", "effect": "commit_without_resend"},
                     {"option_id": "confirm_not_delivered", "label": "It was NOT delivered", "effect": "resend_once"}],
            key=f"reconcile:{e.key}:{rnd}")
        option = res.get("option_id")
        if res.get("status") != "APPROVED" or option not in ("confirm_delivered", "confirm_not_delivered"):
            raise ledger.PermanentRefusal("CONFLICT", f"reconciliation of {e.connector}/{e.action} was not resolved "
                                                      "(the effect stays UNKNOWN_OUTCOME and is never re-sent)")
        await ledger.resolve_unknown(
            self.engine, job_id=self.job_id, node_id=self.node_id, key=e.key,
            resolution="DELIVERED" if option == "confirm_delivered" else "NOT_DELIVERED",
            resolved_by=str(res.get("resolved_by") or ""), external_ref=(res.get("comment") or "").strip() or None,
            note=f"hitl {res.get('hitl_id')}")

    # ---- suspension -------------------------------------------------------------------
    async def _generation(self) -> int:
        return await self.engine.store.read(lambda c: core.node_generation(c, self.job_id, self.node_id))

    async def wait_for(self, *, where: dict[str, Any], kind: str = "EVENT", key: str | None = None,
                       quorum: int | None = None, distinct: str | None = None,
                       timeout_at: str | None = None) -> dict[str, Any]:
        """Return the satisfying events (or ``status=TIMED_OUT``) once available; otherwise suspend."""
        if kind not in ("EVENT", "QUORUM", "TIMER"):
            raise ValueError(kind)
        spec: dict[str, Any] = {"event_type": "EXTERNAL_EVENT_RECEIVED", "where": where, "kind": kind}
        if distinct:
            spec["distinct"] = distinct
        gen = await self._generation()
        wid = wait_id_for(self.job_id, self.node_id, gen, key or canonical(spec))
        res = await self.engine.store.read(lambda c: core.wait_result(c, self.job_id, wid))
        if res is not None:
            return res
        raise Suspend(wait_id=wid, kind=kind, spec=spec, quorum_n=quorum, wake_at=timeout_at)

    async def gated_effects(self, pending: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Canonical effect records of every effect node downstream of this approval node (stopping at the next
        approval, which gates what lies beyond it). ``pending`` = this node's would-be output (it is not stored yet)."""
        edges, nodes = await self.engine.store.read(lambda c: (
            [(r[0], r[1]) for r in c.execute("SELECT from_node, to_node FROM dag_edges WHERE job_id=?", (self.job_id,))],
            {r[0]: (r[1], json.loads(r[2])) for r in c.execute(
                "SELECT node_id, node_type, params FROM dag_nodes WHERE job_id=?", (self.job_id,))}))
        out: list[dict[str, Any]] = []
        sent: dict[str, set[str]] = {}
        for nid, rh in await self.engine.store.read(lambda c: c.execute(
                "SELECT node_id, request_hash FROM idempotency_ledger WHERE job_id=? AND status='COMMITTED'",
                (self.job_id,)).fetchall()):
            sent.setdefault(nid, set()).add(rh)
        seen, frontier = {self.node_id}, [self.node_id]
        while frontier:
            cur = frontier.pop()
            for src, dst in sorted(edges):
                if src != cur or dst in seen or dst not in nodes:
                    continue
                seen.add(dst)
                ntype, params = nodes[dst]
                handler = self.engine.handlers[ntype]
                if getattr(handler, "approval", False):
                    continue
                if hasattr(handler, "preview"):
                    for e in await handler.preview(self, params, pending):
                        if dst in sent and e["request_hash"] in sent[dst]:
                            continue  # already dispatched under an earlier approval: nothing left to authorize
                        out.append({**e, "node_id": dst})
                frontier.append(dst)
        return sorted(out, key=lambda e: (e["node_id"], e["request_hash"]))

    async def ask_human(self, *, trigger_type: str, severity: str, title: str, question: str,
                        options: list[dict[str, Any]], citation_ids: list[str] | None = None,
                        proposed_diff: Any = None, key: str = "") -> dict[str, Any]:
        """Open (or read back) a ticket. ``proposed_diff`` may be ``async (hitl_id) -> diff``: it runs on EVERY re-run so
        the reads that define the evidence revision are re-recorded identically. An EDITED ticket never authorizes
        (R-59): the node re-renders and opens a fresh ticket for the same decision."""
        gen = await self._generation()

        def read(h: str) -> Any:
            return self.engine.store.read(lambda c: c.execute(
                "SELECT status, resolution, expires_at FROM hitl_requests WHERE hitl_id=?", (h,)).fetchone())

        async def latest(base: str) -> tuple[str, str, Any]:
            """The first ticket in ``base``'s EDITED chain that is not EDITED (an edit re-opens a fresh ticket)."""
            for n in range(20):
                k = base if n == 0 else f"{base}#edit{n}"
                h = hitl_id_for(self.job_id, self.node_id, gen, k)
                r = await read(h)
                if r is None or r["status"] != "EDITED":
                    break
            return k, h, r

        tkey, hid, row = await latest(key)
        delegation = getattr(self.engine, "approval_delegation", None)
        if delegation is not None and not delegation.applies(trigger_type):
            delegation = None
        primary: dict[str, Any] | None = None  # set when the primary approver's window closed: the backup decides
        if delegation is not None and row is not None and row["status"] in ("OPEN", "EXPIRED"):
            wid = core.ticket_wait_id(self.job_id, self.node_id, gen, hid)
            timed_out = row["status"] == "EXPIRED" or await self.engine.store.read(lambda c: (c.execute(
                "SELECT status FROM waits WHERE wait_id=?", (wid,)).fetchone() or [None])[0]) == "TIMED_OUT"
            if timed_out:
                primary = {"hitl_id": hid, "expires_at": row["expires_at"], "open": row["status"] == "OPEN"}
                tkey, hid, row = await latest(f"{tkey}#delegated")
        diff = await proposed_diff(hid) if callable(proposed_diff) else proposed_diff
        if row is not None and row["status"] in ("APPROVED", "REJECTED"):
            return {"hitl_id": hid, "status": row["status"], **json.loads(row["resolution"])}
        ticket, wake_at = None, None
        if row is None:
            if primary is not None:  # the absent primary's ticket is expired and this one opens in ONE transaction
                note = {"assigned_to": delegation.backup_approver, "delegated_from": primary["hitl_id"],
                        "primary_deadline": primary["expires_at"], "timeout_hours": delegation.timeout_hours}
                diff = {**diff, "approval_delegation": note} if isinstance(diff, dict) else \
                    {"approval_delegation": note, "proposed": diff}
                title = f"{title} (delegated to {delegation.backup_approver})"
                question = (f"The primary approver did not decide by {primary['expires_at']}; this decision is delegated "
                            f"to {delegation.backup_approver}, and only that approver's decision is accepted. {question}")
            ticket = core.new_ticket(
                self.job_id, self.node_id, gen, trigger_type=trigger_type, severity=severity, title=title,
                question=question, options=options, citation_ids=citation_ids, proposed_diff=diff, key=tkey)
            if primary is not None and primary["open"]:  # expire the primary in the same transaction
                ticket["delegates"] = {"hitl_id": primary["hitl_id"], "to": delegation.backup_approver, "ticket": hid}
            elif delegation is not None:
                wake_at = iso(self.engine.clock.now() + timedelta(hours=delegation.timeout_hours))
                ticket["expires_at"] = wake_at
        elif primary is None and delegation is not None:
            wake_at = row["expires_at"]  # unchanged deadline on a re-run (the wait row already exists)
        wid = core.ticket_wait_id(self.job_id, self.node_id, gen, hid)
        raise Suspend(wait_id=wid, kind="HITL", spec={"event_type": "HITL_RESOLVED", "hitl_id": hid}, ticket=ticket,
                      wake_at=wake_at)
