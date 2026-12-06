"""Pure PO lifecycle rules (E6 features 32-36). No I/O, no wall clock: every date is an explicit argument.

``po_state`` is the ONE place a purchase order's domain state is derived, strictly from recorded evidence:

    DRAFTED               a draft exists; nothing was sent to the supplier
    AMENDMENT_PENDING     an issued PO was amended; the new version still needs its own issue approval
    ISSUED                issued to the supplier (the issue approval + mandate were consumed), no clean supplier ack yet
    ACCEPTED              the supplier acknowledged THIS version with price, quantity and date matching
    PARTIALLY_DELIVERED   some good units received, fewer than ordered (``shortage_qty`` > 0)
    DELIVERED             at least the ordered quantity of undamaged units received and no open exception
    DELIVERED_WITH_EXCEPTIONS  the full quantity arrived but damage / over-delivery exceptions are still open
    VOID                  voided

A draft therefore can never read ISSUED, ACCEPTED or DELIVERED.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any


def parse_iso(v: Any) -> date | None:
    """Strict ISO calendar date, else ``None`` (dates are never read from free text here)."""
    try:
        return date.fromisoformat(v) if isinstance(v, str) and len(v) == 10 else None
    except ValueError:
        return None


def deadline_violations(*, as_of: date, order_by: date | None, required_on_site: date | None,
                        lead_time_days: int | None) -> list[dict[str, Any]]:
    """Hard date gates evaluated before an issue: the order-by date has not passed, and ordering on ``as_of`` with the
    supplier's lead time still lands on or before ``required_on_site``."""
    out: list[dict[str, Any]] = []
    if order_by is not None and as_of > order_by:
        out.append({"code": "ORDER_BY_EXPIRED", "as_of": as_of.isoformat(), "order_by_date": order_by.isoformat(),
                    "days_late": (as_of - order_by).days})
    if required_on_site is not None and lead_time_days is not None:
        arrival = as_of + timedelta(days=lead_time_days)
        if arrival > required_on_site:
            out.append({"code": "REQUIRED_ON_SITE_UNREACHABLE", "as_of": as_of.isoformat(),
                        "lead_time_days": lead_time_days, "earliest_arrival": arrival.isoformat(),
                        "required_on_site": required_on_site.isoformat(), "days_late": (arrival - required_on_site).days})
    return out


def ack_discrepancies(*, po_amount_usd: int, ordered_qty: int, required_on_site: str | None,
                      acked_amount: Decimal, acked_qty: int, acked_delivery_date: date) -> list[dict[str, Any]]:
    """Differences between a supplier acknowledgment and the issued PO version (price, quantity, date)."""
    out: list[dict[str, Any]] = []
    if acked_amount != Decimal(po_amount_usd):
        out.append({"field": "price", "po": f"{Decimal(po_amount_usd):.2f}", "ack": f"{acked_amount:.2f}",
                    "delta": f"{acked_amount - Decimal(po_amount_usd):.2f}"})
    if acked_qty != ordered_qty:
        out.append({"field": "quantity", "po": ordered_qty, "ack": acked_qty})
    need = parse_iso(required_on_site)
    if need is not None and acked_delivery_date > need:
        out.append({"field": "delivery_date", "po": required_on_site, "ack": acked_delivery_date.isoformat(),
                    "days_late": (acked_delivery_date - need).days})
    return out


def po_state(po: dict[str, Any]) -> dict[str, Any]:
    """``po`` = ``{status, issued: {version, ordered_qty} | None, ack: {acked_version, status} | None,
    deliveries: [{received_qty, damaged_qty}], open_exceptions: [...], current_version}``."""
    status = po["status"]
    if status == "VOID":
        return {"state": "VOID", "shortage_qty": None}
    if status == "DRAFT":
        return {"state": "DRAFTED", "shortage_qty": None}
    if status == "PENDING_APPROVAL":
        return {"state": "AMENDMENT_PENDING", "shortage_qty": None}
    issued = po["issued"]
    ordered = issued["ordered_qty"]
    good = sum(d["received_qty"] - d["damaged_qty"] for d in po["deliveries"] if d["version"] == issued["version"])
    received = sum(d["received_qty"] for d in po["deliveries"] if d["version"] == issued["version"])
    open_ex = [e for e in po["open_exceptions"] if e["kind"] != "ACK_DISCREPANCY"]
    base = {"ordered_qty": ordered, "received_qty": received, "good_qty": good, "shortage_qty": max(0, ordered - good)}
    if received and good < ordered:
        return {**base, "state": "PARTIALLY_DELIVERED"}
    if received and good >= ordered:
        return {**base, "state": "DELIVERED_WITH_EXCEPTIONS" if open_ex else "DELIVERED"}
    ack = po.get("ack")
    if ack and ack["acked_version"] == issued["version"] and ack["status"] == "ACCEPTED":
        return {**base, "state": "ACCEPTED"}
    return {**base, "state": "ISSUED"}
