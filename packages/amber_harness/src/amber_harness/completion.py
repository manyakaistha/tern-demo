"""R-07 / E6 (C-09): what a finished job actually delivered, derived from EXTERNAL EVIDENCE only.

Job status SUCCEEDED means every node finished, not that the user's goal is closed. ``COMPLETED_WITH_HANDOFF`` = the job
ended with work a person must still do (a DRAFT to issue, or a purchase order that is not yet delivered).

Purchase orders get a per-PO domain label read from COMMITTED ledger rows, never from node status:

    DRAFTED     ``erp/create_po_draft``                        the supplier has been told nothing
    ISSUED      ``erp/issue_po``                               its own approval receipt was consumed
    ACCEPTED    ``erp/record_supplier_ack`` with status ACCEPTED (no price/qty/date discrepancy)
    DELIVERED   ``erp/record_delivery`` reporting the full undamaged quantity and no open exception
    HANDED_OFF  the job SUCCEEDED while a PO is still below DELIVERED: the remaining work (awaiting ack, shortage,
                damage, amendment) is listed for a person. ``reached`` names the last evidence state.

A draft therefore never reads ISSUED, ACCEPTED, DELIVERED or "ordered", and a partial delivery never reads DELIVERED.
The frozen ``outcome`` enum is unchanged (COMPLETED | COMPLETED_WITH_HANDOFF); the PO labels are in ``domain``.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

PO_ACTIONS = frozenset({"create_po_draft", "issue_po", "amend_po", "record_supplier_ack", "record_delivery"})


def _label(row: sqlite3.Row) -> str:
    args = json.loads(row["response_json"] or "{}")
    ref = row["external_ref"] or args.get("external_ref") or ""
    return f"{row['connector']}/{row['action']} by {row['node_id']}" + (f" ({ref})" if ref else "")


def _po_evidence(rows: list[sqlite3.Row]) -> dict[str, dict[str, Any]]:
    """Fold the COMMITTED ERP ledger rows (in commit order) into one record per PO number."""
    pos: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["connector"] != "erp" or r["action"] not in PO_ACTIONS:
            continue
        resp = json.loads(r["response_json"] or "{}")
        po = resp.get("po_number") or r["external_ref"]
        if not po:
            continue
        rec = pos.setdefault(po, {"po_number": po, "reached": "DRAFTED", "detail": {}, "evidence": []})
        rec["evidence"].append(f"{r['action']} by {r['node_id']}")
        act = r["action"]
        if act == "create_po_draft":
            rec["reached"] = "DRAFTED"
        elif act == "amend_po":
            detail = {"version": resp.get("version"), "superseded_version": resp.get("superseded_version"),
                      "amount_usd": resp.get("amount_usd")}
            if resp.get("status") == "PENDING_APPROVAL":  # an ISSUED PO was amended: no longer a commitment until re-issued
                rec["reached"] = "AMENDMENT_PENDING"
            rec["detail"] = {**rec["detail"], **detail}  # amending a still-unissued draft keeps its DRAFTED label
        elif act == "issue_po":
            rec["reached"], rec["detail"] = "ISSUED", {"version": resp.get("version"), "ordered_qty": resp.get("ordered_qty")}
        elif act == "record_supplier_ack":
            if resp.get("status") == "ACCEPTED":
                if rec["reached"] == "ISSUED":
                    rec["reached"] = "ACCEPTED"
            elif rec["reached"] in ("ISSUED", "ACCEPTED"):
                rec["reached"] = "ISSUED"
                rec["detail"] = {**rec["detail"], "ack_discrepancies": resp.get("discrepancies", [])}
        elif act == "record_delivery":
            state = resp.get("state")
            rec["reached"] = "DELIVERED" if state == "DELIVERED" else state or "PARTIALLY_DELIVERED"
            rec["detail"] = {"ordered_qty": resp.get("ordered_qty"), "received_qty": resp.get("received_qty"),
                             "damaged_qty": resp.get("damaged_qty"), "shortage_qty": resp.get("shortage_qty"),
                             "open_exceptions": resp.get("open_exceptions", [])}
    return pos


def completion(c: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    """``{"outcome": COMPLETED|COMPLETED_WITH_HANDOFF|None, "met": [...], "handed_off": [...], "domain": {...}}``."""
    status = c.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
    rows = list(c.execute("SELECT connector, action, node_id, mode, external_ref, response_json FROM idempotency_ledger"
                          " WHERE job_id=? AND status='COMMITTED' ORDER BY committed_at, node_id", (job_id,)))
    pos = _po_evidence(rows)
    met: list[str] = []
    handed: list[str] = []
    for r in rows:
        is_draft = r["mode"] == "DRAFT" or (r["connector"] == "erp" and r["action"] == "create_po_draft")  # a draft is a draft
        if is_draft:
            later = pos.get(r["external_ref"] or "", {}).get("reached", "DRAFTED")
            if later == "DRAFTED" or r["action"] != "create_po_draft":
                handed.append(_label(r) + ": draft, issue handed off")  # else: this PO moved past DRAFT on later evidence
        else:
            met.append(_label(r))
    finished = status == "SUCCEEDED"
    po_domain = []
    for rec in pos.values():
        reached = rec["reached"]
        done = reached == "DELIVERED"
        entry = {"po_number": rec["po_number"], "state": "HANDED_OFF" if finished and not done and reached != "DRAFTED" else reached,
                 "reached": reached, "detail": rec["detail"], "evidence": rec["evidence"]}
        if reached not in ("DRAFTED", "DELIVERED"):
            remaining = {"ISSUED": "awaiting a clean supplier acknowledgment and delivery",
                         "ACCEPTED": "awaiting delivery",
                         "AMENDMENT_PENDING": "amended; awaiting its own issue approval",
                         "PARTIALLY_DELIVERED": f"shortage of {rec['detail'].get('shortage_qty')} unit(s)",
                         "DELIVERED_WITH_EXCEPTIONS": "delivery exceptions are still open"}.get(reached, "not delivered")
            entry["remaining"] = remaining
            if finished:
                handed.append(f"erp/{rec['po_number']} {reached}: {remaining}")
        po_domain.append(entry)
    outcome = None
    if finished:
        all_delivered = bool(po_domain) and all(p["reached"] == "DELIVERED" for p in po_domain)
        open_po = any(p["reached"] != "DELIVERED" for p in po_domain)
        outcome = "COMPLETED_WITH_HANDOFF" if handed or open_po else "COMPLETED"
        if all_delivered and not handed:
            outcome = "COMPLETED"
    return {"outcome": outcome, "met": met, "handed_off": handed, "domain": {"purchase_orders": po_domain}}
