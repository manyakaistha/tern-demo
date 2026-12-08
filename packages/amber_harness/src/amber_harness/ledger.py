"""Idempotent side-effect ledger (blueprint 4.3; protocol proven by tools/proto_idempotent_send.py).

    key = sha256(job_id | node_id | action | canonical_json(args))
    tx: INSERT ledger PREPARED + SIDE_EFFECT_PREPARED          (durable BEFORE acting)
    connector.act(args, idempotency_key=key, mode)               (provider dedupes on key)
    tx: UPDATE ledger COMMITTED + SIDE_EFFECT_COMMITTED

    on (re)run: COMMITTED -> stored response, no call
                PREPARED  -> connector.lookup(key) first; found -> COMMITTED (via reconcile); else act()
                FAILED    -> the provider permanently refused this request: raise, never re-send (#6)
                same key, different request_hash -> refuse (programming error; never re-send)

UNKNOWN_OUTCOME (E5): an effect whose outcome cannot be known (the request left and the answer was lost: timeout, 5xx,
crash between PREPARED and COMMITTED on a connector that cannot prove non-delivery) is parked in status UNKNOWN_OUTCOME.
It is NEVER re-sent. It leaves that status only through positive provider evidence (``probe``/``lookup`` finds it ->
COMMITTED) or an explicit, attributed operator resolution (``resolve_unknown``). A connector MAY expose
``probe(action, idempotency_key=) -> {"state": "DELIVERED"|"NEVER_SENT"|"UNKNOWN", "response": {...}}``; without it the
legacy rule applies (lookup hit -> reconcile, miss -> first dispatch again).

Dispatch gate (R-28): a first dispatch (no ledger row) must claim a single-use receipt minted from an APPROVED ticket
(``receipts.py``) in the SAME tx that inserts PREPARED, so an unauthorized effect leaves no ledger row and a cancel can
never interleave between authorization and PREPARED. A PREPARED row whose lookup HITS is reconciliation (it records
something already done: no receipt). A lookup MISS is a first dispatch again and re-validates the receipt this key consumed.
"""
from __future__ import annotations

import json
from typing import Any

from amber_connectors_sdk.protocols import LedgeredConnector

from amber_harness import chaos, core, receipts
from amber_harness.clock import iso
from amber_harness.core import EngineError
from amber_harness.events import DuplicateEvent, canonical, emit, sha256_hex


class PermanentRefusal(EngineError):
    """The provider rejected an effect and the ledger recorded it as terminal."""


class UnknownOutcome(EngineError):
    """The effect may or may not have happened. Nothing is re-sent; an operator reconciliation item is required."""

    def __init__(self, connector: str, action: str, key: str, reason: str):
        super().__init__("UNKNOWN_OUTCOME", f"{connector}/{action} outcome unknown ({reason}); reconciliation required, "
                                            "the effect is never re-sent blindly")
        self.connector, self.action, self.key, self.reason = connector, action, key, reason


class DispatchRefused(PermanentRefusal):
    """No valid single-use receipt authorizes this effect (never retried: a retry cannot make it approved)."""

    def __init__(self, connector: str, action: str, reason: str):
        super().__init__("CONFLICT", f"dispatch refused for {connector}/{action}: {reason}")


class ReceiptExpired(DispatchRefused):
    """The approval authorizing this effect is valid except that it expired before the effect was dispatched: the
    caller re-opens a re-rendered approval ticket (never a failure, never a silent skip)."""

    def __init__(self, connector: str, action: str, reason: str, *, approval_node_id: str, hitl_id: str):
        super().__init__(connector, action, reason)
        self.approval_node_id, self.hitl_id = approval_node_id, hitl_id


def idem_key(job_id: str, node_id: str, action: str, args: dict[str, Any]) -> str:
    return sha256_hex(f"{job_id}|{node_id}|{action}|{canonical(args)}")


def request_hash(connector: str, action: str, args: dict[str, Any], mode: str) -> str:
    return receipts.effect_hash(connector, action, args, mode)


def _prepare(c: Any, *, key: str, job_id: str, node_id: str, connector: str, action: str, request_hash: str,
             mode: str, compensation: dict[str, Any] | None, now: str | None = None) -> tuple[str, dict[str, Any] | None]:
    r = c.execute("SELECT status, request_hash, response_json FROM idempotency_ledger WHERE idem_key=?", (key,)).fetchone()
    if r is not None:
        if r["request_hash"] != request_hash:
            raise EngineError("INTERNAL", f"idempotency key {key[:12]} reused with a different request")
        if r["status"] in ("COMMITTED", "COMPENSATED"):
            return "COMMITTED", json.loads(r["response_json"]) if r["response_json"] else {}
        if r["status"] == "FAILED":  # terminal: the provider permanently refused this exact request (#6)
            return "FAILED", json.loads(r["response_json"]) if r["response_json"] else {}
        if r["status"] == "UNKNOWN_OUTCOME":
            return "UNKNOWN", None
        return "RECONCILE", None
    # The stop event may arrive after this effect was claimed. Re-check in the transaction that begins dispatch,
    # before preparing a row or consuming its receipt; already prepared effects retain reconciliation semantics.
    node = c.execute("SELECT params FROM dag_nodes WHERE job_id=? AND node_id=?", (job_id, node_id)).fetchone()
    if node is not None and core.loop_confirmation(c, job_id, json.loads(node["params"])) is not None:
        raise DispatchRefused(connector, action, "loop confirmation received")
    c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,mode,status,compensation)"
              " VALUES (?,?,?,?,?,?,?,'PREPARED',?)",
              (key, job_id, node_id, connector, action, request_hash, mode,
               canonical(compensation) if compensation is not None else None))
    emit(c, job_id, "SIDE_EFFECT_PREPARED", node_id=node_id,
         payload={"key": key, "connector": connector, "action": action, "mode": mode}, dedupe_key=f"prepare:{key}")
    if (why := receipts.authorize(c, job_id=job_id, key=key, request_hash=request_hash, claim=True, node_id=node_id,
                                  now=now)) is not None:
        if (r := receipts.expired_receipt(c, job_id=job_id, node_id=node_id, request_hash=request_hash, now=now)) is not None:
            raise ReceiptExpired(connector, action, why, approval_node_id=r["approval_node_id"], hitl_id=r["hitl_id"])
        raise DispatchRefused(connector, action, why)  # rolls back the PREPARED row and its event: nothing was recorded
    return "NEW", None


def _revalidate(c: Any, *, key: str, job_id: str, connector: str, action: str, now: str | None = None) -> None:
    if (why := receipts.authorize(c, job_id=job_id, key=key, request_hash="", claim=False, node_id="", now=now)) is not None:
        raise DispatchRefused(connector, action, why)


def _revalidate_recovered(c: Any, *, key: str, job_id: str, node_id: str, connector: str, action: str,
                          request_hash: str, now: str | None = None) -> None:
    """Lookup MISS on a PREPARED row = first dispatch again: the receipt it consumed must not have expired meanwhile.
    An expired one re-opens a re-rendered approval (``ReceiptExpired``), exactly as an expired unclaimed receipt does."""
    why, expired = receipts.reauthorize(c, job_id=job_id, key=key, node_id=node_id, request_hash=request_hash, now=now)
    if why is None:
        return
    if expired is not None:
        raise ReceiptExpired(connector, action, why, approval_node_id=expired["approval_node_id"], hitl_id=expired["hitl_id"])
    raise DispatchRefused(connector, action, why)


def _fail(c: Any, *, key: str, error: dict[str, Any]) -> None:
    """Permanent (non-retryable) refusal: terminal FAILED row, so a re-run never re-sends (#6)."""
    c.execute("UPDATE idempotency_ledger SET status='FAILED', response_json=? WHERE idem_key=? AND status='PREPARED'",
              (canonical({"error": error}), key))


def _commit(c: Any, *, key: str, job_id: str, node_id: str, response: dict[str, Any], via: str) -> None:
    c.execute("UPDATE idempotency_ledger SET status='COMMITTED', external_ref=?, response_json=?,"
              " committed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE idem_key=? AND status IN ('PREPARED','UNKNOWN_OUTCOME')",
              (response.get("external_ref"), canonical(response), key))
    try:
        emit(c, job_id, "SIDE_EFFECT_COMMITTED", node_id=node_id,
             payload={"key": key, "external_ref": response.get("external_ref"), "via": via}, dedupe_key=f"commit:{key}")
    except DuplicateEvent:
        pass


def unknown_round(c: Any, job_id: str, key: str) -> int:
    """How many times this effect was parked UNKNOWN_OUTCOME (a re-sent-then-lost effect can be parked again)."""
    return int(c.execute("SELECT COUNT(*) FROM event_log WHERE job_id=? AND dedupe_key LIKE ?",
                         (job_id, f"unknown:{key}:%")).fetchone()[0])


def _mark_unknown(c: Any, *, key: str, job_id: str, node_id: str, connector: str, action: str, reason: str) -> None:
    cur = c.execute("UPDATE idempotency_ledger SET status='UNKNOWN_OUTCOME' WHERE idem_key=? AND status='PREPARED'", (key,))
    if cur.rowcount:
        emit(c, job_id, "MCP_CALL_INTERRUPTED", node_id=node_id,
             payload={"key": key, "connector": connector, "action": action, "reason": f"UNKNOWN_OUTCOME: {reason}"},
             dedupe_key=f"unknown:{key}:{unknown_round(c, job_id, key) + 1}")


def _reopen_prepared(c: Any, *, key: str) -> None:
    c.execute("UPDATE idempotency_ledger SET status='PREPARED' WHERE idem_key=? AND status='UNKNOWN_OUTCOME'", (key,))


async def _probe(conn: Any, action: str, key: str, *, was_unknown: bool) -> tuple[str, dict[str, Any] | None]:
    """``(DELIVERED, response) | (NEVER_SENT, None) | (UNKNOWN, None)``. Only a connector that can PROVE non-delivery may
    answer NEVER_SENT; a bare lookup miss proves it only for a row that was never declared UNKNOWN_OUTCOME."""
    probe = getattr(conn, "probe", None)
    if probe is not None:
        v = await probe(action, idempotency_key=key)
        state = v.get("state")
        if state == "DELIVERED":
            return "DELIVERED", dict(v.get("response") or {})
        return ("NEVER_SENT", None) if state == "NEVER_SENT" else ("UNKNOWN", None)
    found = await conn.lookup(action, idempotency_key=key)
    if found is not None:
        return "DELIVERED", found
    return ("UNKNOWN", None) if was_unknown else ("NEVER_SENT", None)


async def resolve_unknown(engine: Any, *, job_id: str, node_id: str, key: str, resolution: str, resolved_by: str,
                          external_ref: str | None = None, note: str = "") -> dict[str, Any]:
    """Explicit operator resolution of an UNKNOWN_OUTCOME row (the ONLY way out besides provider evidence).

    ``DELIVERED`` -> COMMITTED with the operator-supplied ``external_ref`` (recorded as operator evidence);
    ``NOT_DELIVERED`` -> the connector's ``operator_release`` hook is told first (so its own journal agrees), then the row
    returns to PREPARED: the next dispatch re-validates the receipt and re-sends ONCE under the SAME key."""
    if resolution not in ("DELIVERED", "NOT_DELIVERED"):
        raise EngineError("INVALID_INPUT", "resolution must be DELIVERED or NOT_DELIVERED")
    if not resolved_by.strip():
        raise EngineError("INVALID_INPUT", "an operator resolution must name the operator")
    row = await engine.store.read(lambda c: c.execute(
        "SELECT status, connector, action FROM idempotency_ledger WHERE idem_key=? AND job_id=?", (key, job_id)).fetchone())
    if row is None or row["status"] != "UNKNOWN_OUTCOME":
        raise EngineError("CONFLICT", f"{key[:12]} is not UNKNOWN_OUTCOME")
    if resolution == "DELIVERED":
        if not external_ref:
            raise EngineError("INVALID_INPUT", "DELIVERED needs the provider message reference the operator verified")
        resp = {"external_ref": external_ref, "resolved_by": resolved_by, "resolution": "operator_confirmed_delivered",
                "note": note}
        await engine.store.tx(lambda c: _commit(c, key=key, job_id=job_id, node_id=node_id, response=resp, via="operator"))
        return resp
    conn = engine.connectors.get(row["connector"])
    release = getattr(conn, "operator_release", None)
    if release is not None:
        await release(row["action"], idempotency_key=key, operator=resolved_by, note=note)
    await engine.store.tx(lambda c: _reopen_prepared(c, key=key))
    return {"resolution": "operator_confirmed_not_delivered", "resolved_by": resolved_by, "note": note}


async def side_effect(engine: Any, *, job_id: str, node_id: str, connector: str, action: str, args: dict[str, Any],
                      mode: str = "COMMIT", compensation: dict[str, Any] | None = None,
                      parent_span_id: str | None = None) -> dict[str, Any]:
    if mode not in ("DRAFT", "COMMIT"):
        raise EngineError("INVALID_INPUT", f"mode must be DRAFT or COMMIT, got {mode}")
    conn: LedgeredConnector = engine.connectors.get(connector)
    if conn is None:
        raise EngineError("UPSTREAM_ERROR", f"no connector named {connector!r}")
    key = idem_key(job_id, node_id, action, args)
    rhash = request_hash(connector, action, args, mode)
    state, stored = await engine.store.tx(lambda c: _prepare(
        c, key=key, job_id=job_id, node_id=node_id, connector=connector, action=action, request_hash=rhash,
        mode=mode, compensation=compensation, now=iso(engine.clock.now())))
    if state == "COMMITTED":
        return dict(stored or {})
    if state == "FAILED":
        err = (stored or {}).get("error", {})
        raise PermanentRefusal(err.get("code", "UPSTREAM_ERROR"),
                               f"{connector}/{action} was refused earlier: {err.get('message', '')}")

    async def park_unknown(reason: str) -> UnknownOutcome:
        await engine.store.tx(lambda c: _mark_unknown(c, key=key, job_id=job_id, node_id=node_id, connector=connector,
                                                      action=action, reason=reason))
        return UnknownOutcome(connector, action, key, reason)
    async with engine.spans.span(job_id, "CONNECTOR", f"{connector}/{action}", node_id=node_id,
                                 parent_span_id=parent_span_id, attrs={"idem_key": key, "mode": mode}) as sp:
        if state in ("RECONCILE", "UNKNOWN"):
            verdict, found = await _probe(conn, action, key, was_unknown=state == "UNKNOWN")
            if verdict == "DELIVERED":
                sp.attrs["via"] = "reconcile"
                await engine.store.tx(lambda c: _commit(c, key=key, job_id=job_id, node_id=node_id, response=found or {},
                                                       via="reconcile"))
                return found or {}
            if verdict == "UNKNOWN":
                raise await park_unknown("no positive provider evidence and non-delivery cannot be proven")
            if state == "UNKNOWN":
                await engine.store.tx(lambda c: _reopen_prepared(c, key=key))
            # proven not sent: this is a first dispatch and must still be authorized, expiry included
            await engine.store.tx(lambda c: _revalidate_recovered(
                c, key=key, job_id=job_id, node_id=node_id, connector=connector, action=action, request_hash=rhash,
                now=iso(engine.clock.now())))
        chaos.maybe_kill("after_prepare", node_id)
        # Cancel vs dispatch (#31 item 3): the dispatch is registered in flight BEFORE the last receipt look and stays so
        # until the ledger row is COMMITTED/FAILED. engine.cancel_job waits for in-flight dispatches of its job (and new
        # ones are refused once a cancel is pending), so a cancel can never land between the final revalidation and
        # connector.act: the effect either never starts (cancel first) or finishes consistently before the cancel commits.
        async with engine.dispatching(job_id, connector, action):
            await engine.store.tx(lambda c: _revalidate(c, key=key, job_id=job_id, connector=connector, action=action,
                                                        now=iso(engine.clock.now())))
            try:
                resp = await conn.act(action, args, idempotency_key=key, mode=mode)
            except EngineError as e:
                if e.retryable:
                    raise  # PREPARED stays: the retry reconciles with the SAME key
                await engine.store.tx(lambda c: _fail(c, key=key, error={"code": e.code, "message": e.message}))
                raise PermanentRefusal(e.code, e.message) from e
            except Exception as e:
                if getattr(e, "outcome_unknown", False):  # the request left and the answer was lost: never re-send
                    reason = f"{type(e).__name__}: {e}"[:300]
                    await engine.store.tx(lambda c: _mark_unknown(c, key=key, job_id=job_id, node_id=node_id,
                                                                  connector=connector, action=action, reason=reason))
                    try:  # one immediate evidence check; anything but positive evidence leaves the row UNKNOWN_OUTCOME
                        verdict, found = await _probe(conn, action, key, was_unknown=True)
                    except Exception:  # noqa: BLE001 - an inconclusive probe is not a negative
                        verdict, found = "UNKNOWN", None
                    if verdict == "DELIVERED":
                        sp.attrs["via"] = "reconcile"
                        await engine.store.tx(lambda c: _commit(c, key=key, job_id=job_id, node_id=node_id,
                                                               response=found or {}, via="reconcile"))
                        return found or {}
                    raise UnknownOutcome(connector, action, key, reason) from e
                raise
            chaos.maybe_kill("after_send", node_id)
            sp.attrs["via"] = "act"
            await engine.store.tx(lambda c: _commit(c, key=key, job_id=job_id, node_id=node_id, response=resp, via="act"))
            return resp
