"""Dispatch receipts (R-28): the only thing that lets an external effect reach a connector.

    approve (APPROVED ticket, never EDITED)  ->  mint one receipt per ``proposed_diff.effects[*]`` (per effect NODE)
    ledger.side_effect, first dispatch         ->  claim a receipt in the SAME tx that inserts PREPARED
    PREPARED re-run, lookup hit                ->  reconciliation: records what already happened, no receipt
    PREPARED re-run, lookup miss               ->  re-validate the receipt this key already consumed, INCLUDING its
                                                   expiry: an expired one re-opens the approval (``reauthorize``)
    immediately before conn.act                ->  re-validate again (cancel / invalidation that landed since the claim)

A receipt is bound to the effect node, ``request_hash`` (= the ledger hash of connector/action/args/mode, i.e. the exact
packet the approver saw), the approver, the evidence revision (digest of the approval node's recorded reads) and an
expiry (R-60, on the engine's injectable clock). It is valid only while its ticket is still APPROVED, the approval node
is neither STALE nor CANCELLED with all its reads still current, and the job is not CANCELLED. A claimed receipt carries
``consumed_idem_key`` (UNIQUE), so one effect can never consume two receipts nor one receipt two effects.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import timedelta
from typing import Any

from amber_harness import core
from amber_harness.clock import SystemClock, iso, parse_iso
from amber_harness.events import canonical, sha256_hex

RECEIPT_TTL_HOURS = 24  # default; override with AMBER_RECEIPT_TTL_HOURS (read at mint time, engine clock)
TTL_ENV = "AMBER_RECEIPT_TTL_HOURS"


def receipt_ttl_hours() -> float:
    """Receipt lifetime in hours: ``AMBER_RECEIPT_TTL_HOURS`` when set to a positive number, else 24.

    An expired, UNCLAIMED receipt never fails or skips its effect: the dispatch raises ``ReceiptExpired`` and the
    approval is re-opened as a fresh, re-rendered ticket (``core.reopen_approval``). A receipt already claimed by a
    PREPARED ledger row stays valid for that one effect (the ledger guarantees it is sent at most once)."""
    raw = os.environ.get(TTL_ENV)
    try:
        v = float(raw) if raw else float(RECEIPT_TTL_HOURS)
    except ValueError:
        return float(RECEIPT_TTL_HOURS)
    return v if v > 0 else float(RECEIPT_TTL_HOURS)


def effect_hash(connector: str, action: str, args: dict[str, Any], mode: str) -> str:
    """The ledger ``request_hash``: also the hash of a packet effect."""
    return sha256_hex(canonical({"connector": connector, "action": action, "args": args, "mode": mode}))


def effect_record(connector: str, action: str, args: dict[str, Any], mode: str, **display: Any) -> dict[str, Any]:
    """One canonical gated effect as shown to (and bound by) the approver."""
    return {"connector": connector, "action": action, "mode": mode, "args": args,
            "request_hash": effect_hash(connector, action, args, mode), **display}


def packet_hash(effects: list[dict[str, Any]]) -> str:
    return sha256_hex(canonical(effects))


def evidence_revision(c: sqlite3.Connection, job_id: str, node_id: str) -> str:
    """Digest of what the approval node had read when the approver decided (graph-derived evidence versions)."""
    reads = [list(r) for r in c.execute(
        "SELECT read_kind, read_key, version_ref FROM node_reads WHERE job_id=? AND node_id=? ORDER BY 1,2,3",
        (job_id, node_id))]
    return sha256_hex(canonical(reads))


def _now(now: str | None) -> str:
    return now or iso(SystemClock().now())


def mint(c: sqlite3.Connection, *, hitl_id: str, job_id: str, node_id: str, proposed_diff: Any, approver: str,
         now: str | None = None) -> list[str]:
    """Mint one receipt per (effect node, effect) of an APPROVED ticket. Never called for EDITED/REJECTED (R-59)."""
    effects = proposed_diff.get("effects") if isinstance(proposed_diff, dict) else None
    if not effects:
        return []
    pkt, rev = packet_hash(effects), evidence_revision(c, job_id, node_id)
    expires = iso(parse_iso(_now(now)) + timedelta(hours=receipt_ttl_hours()))
    minted: list[tuple[str, str]] = []
    for e in effects:
        h, target = effect_hash(e["connector"], e["action"], e["args"], e["mode"]), e["node_id"]
        if (target, h) in minted:
            continue
        c.execute(
            "INSERT INTO dispatch_receipts(receipt_id,job_id,hitl_id,approval_node_id,effect_node_id,request_hash,"
            "packet_hash,evidence_revision,approver,minted_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"rcpt_{sha256_hex(f'{hitl_id}|{target}|{h}')[:24]}", job_id, hitl_id, node_id, target, h, pkt, rev,
             approver, _now(now), expires))
        minted.append((target, h))
    return [h for _, h in minted]


def _valid(c: sqlite3.Connection, r: sqlite3.Row, *, now: str | None, check_expiry: bool) -> str | None:
    """None when the receipt still authorizes, else the reason it does not."""
    t = c.execute("SELECT status FROM hitl_requests WHERE hitl_id=?", (r["hitl_id"],)).fetchone()
    if t is None or t["status"] != "APPROVED":
        return f"approval {r['hitl_id']} is {t['status'] if t else 'missing'}, not APPROVED"
    n = c.execute("SELECT status FROM dag_nodes WHERE job_id=? AND node_id=?", (r["job_id"], r["approval_node_id"])).fetchone()
    if n is not None and (n["status"] in ("STALE", "CANCELLED") or not core.reads_current(c, r["job_id"], r["approval_node_id"])):
        return f"evidence behind approval {r['hitl_id']} was invalidated ({n['status']})"
    if evidence_revision(c, r["job_id"], r["approval_node_id"]) != r["evidence_revision"]:
        return f"evidence changed since {r['hitl_id']} was approved"
    if check_expiry and parse_iso(r["expires_at"]) <= parse_iso(_now(now)):
        return f"approval {r['hitl_id']} expired at {r['expires_at']}"
    return None


def authorize(c: sqlite3.Connection, *, job_id: str, key: str, request_hash: str, claim: bool, node_id: str,
              now: str | None = None) -> str | None:
    """Gate one dispatch inside the caller's transaction. ``claim=True`` consumes an ACTIVE receipt minted for THIS
    effect node and ``request_hash`` (call it AFTER the PREPARED row exists: the receipt references the ledger key);
    ``claim=False`` re-validates the receipt this key consumed earlier. Returns None when authorized, else the reason."""
    if c.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()["status"] == "CANCELLED":
        return "job is CANCELLED"
    if not claim:
        r = c.execute("SELECT * FROM dispatch_receipts WHERE consumed_idem_key=?", (key,)).fetchone()
        return "no receipt was consumed for this effect" if r is None else _valid(c, r, now=now, check_expiry=False)
    reason = "no approved ticket carries this exact effect for this node (no receipt)"
    for r in c.execute("SELECT * FROM dispatch_receipts WHERE job_id=? AND effect_node_id=? AND request_hash=?"
                       " AND status='ACTIVE' ORDER BY minted_at DESC, receipt_id", (job_id, node_id, request_hash)).fetchall():
        reason = _valid(c, r, now=now, check_expiry=True) or ""
        if not reason:
            cur = c.execute("UPDATE dispatch_receipts SET status='CONSUMED', consumed_idem_key=?, consumed_at=?"
                            " WHERE receipt_id=? AND status='ACTIVE'", (key, _now(now), r["receipt_id"]))
            if cur.rowcount != 1:
                return "receipt was claimed concurrently"
            return None
    return reason


def expired_receipt(c: sqlite3.Connection, *, job_id: str, node_id: str, request_hash: str,
                    now: str | None = None) -> sqlite3.Row | None:
    """The latest ACTIVE receipt for this effect whose ONLY defect is its age (so a re-approval can fix it)."""
    for r in c.execute("SELECT * FROM dispatch_receipts WHERE job_id=? AND effect_node_id=? AND request_hash=?"
                       " AND status='ACTIVE' ORDER BY minted_at DESC, receipt_id", (job_id, node_id, request_hash)).fetchall():
        if _valid(c, r, now=now, check_expiry=False) is None and parse_iso(r["expires_at"]) <= parse_iso(_now(now)):
            return r
    return None


def reauthorize(c: sqlite3.Connection, *, job_id: str, key: str, node_id: str, request_hash: str,
                now: str | None = None) -> tuple[str | None, sqlite3.Row | None]:
    """A PREPARED row whose lookup MISSED is a first dispatch again, so the receipt it consumed must still be fresh.
    Returns ``(None, None)`` when authorized. A receipt that expired (or was invalidated) while the row sat PREPARED is
    swapped for a fresh ACTIVE one if the approval was already re-opened and re-approved (the dead receipt row is kept, re-pointed
    at a FAILED ``superseded:<receipt_id>`` tombstone ledger row that records the key and the fresh receipt); otherwise ``(reason, expired_row)`` where ``expired_row`` is the receipt whose ONLY defect is its
    age (the caller re-opens that approval) or None."""
    if c.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()["status"] == "CANCELLED":
        return "job is CANCELLED", None
    old = c.execute("SELECT * FROM dispatch_receipts WHERE consumed_idem_key=?", (key,)).fetchone()
    if old is None:
        return "no receipt was consumed for this effect", None
    why = _valid(c, old, now=now, check_expiry=True)
    if why is None:
        return None, None
    fresh = [r for r in c.execute(
        "SELECT * FROM dispatch_receipts WHERE job_id=? AND effect_node_id=? AND request_hash=? AND status='ACTIVE'"
        " ORDER BY minted_at DESC, receipt_id", (job_id, node_id, request_hash)).fetchall()
        if _valid(c, r, now=now, check_expiry=True) is None]
    if fresh:
        # The dead receipt is audit evidence: the row is KEPT (the frozen DDL has no EXPIRED status or spare column).
        # Its UNIQUE consumed_idem_key moves to a FAILED tombstone ledger row that records the real key and the fresh
        # receipt, which frees the real key for the fresh receipt.
        tomb = f"superseded:{old['receipt_id']}"
        pr = c.execute("SELECT * FROM idempotency_ledger WHERE idem_key=?", (key,)).fetchone()
        c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,mode,status,response_json)"
                  " VALUES (?,?,?,?,?,?,?,'FAILED',?)",
                  (tomb, job_id, pr["node_id"], pr["connector"], pr["action"], pr["request_hash"], pr["mode"],
                   canonical({"superseded_receipt": old["receipt_id"], "prior_idem_key": key,
                              "superseded_by_receipt_id": fresh[0]["receipt_id"], "reason": why})))
        c.execute("UPDATE dispatch_receipts SET consumed_idem_key=? WHERE receipt_id=?", (tomb, old["receipt_id"]))
        c.execute("UPDATE dispatch_receipts SET status='CONSUMED', consumed_idem_key=?, consumed_at=? WHERE receipt_id=?",
                  (key, _now(now), fresh[0]["receipt_id"]))
        return None, None
    if _valid(c, old, now=now, check_expiry=False) is None:
        return why, old
    return why, None
