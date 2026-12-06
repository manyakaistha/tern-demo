"""Deterministic selection of overdue submittals from ERP records.

The cutoff is exclusive: an item exactly at the threshold is not late enough.
The caller must supply the as-of date; wall-clock time is never consulted.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

CLOSED = frozenset({"APPROVED", "APPROVED_AS_NOTED"})


def overdue_cutoff(as_of: str, threshold_days: int) -> str:
    if isinstance(threshold_days, bool) or not isinstance(threshold_days, int) or threshold_days < 0:
        raise ValueError("threshold_days must be a nonnegative integer")
    return (date.fromisoformat(as_of) - timedelta(days=threshold_days)).isoformat()


def group_overdue(rows: list[dict[str, Any]], *, as_of: str, threshold_days: int) -> dict[str, list[dict[str, Any]]]:
    cutoff = overdue_cutoff(as_of, threshold_days)
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        # Parse even though ISO date strings sort chronologically: reject malformed source data.
        due = date.fromisoformat(row["due_date"]).isoformat()
        if row["status"] in CLOSED or due >= cutoff:
            continue
        party = row.get("responsible_vendor_id") if row["ball_in_court"] == "VENDOR" else row["ball_in_court"]
        if not party or party == "VENDOR" and not row.get("responsible_vendor_id"):
            raise ValueError(f"missing responsible party for {row['submittal_id']}")
        groups.setdefault(party, []).append(row)
    return {party: sorted(items, key=lambda item: item["submittal_id"]) for party, items in sorted(groups.items())}


def days_overdue(due_date: str, as_of: str) -> int:
    return (date.fromisoformat(as_of) - date.fromisoformat(due_date)).days


def party_kind(party: str, vendors: dict[str, dict[str, Any]]) -> str:
    """``VENDOR`` iff the party is an ERP vendor id; anything else is a project role (ball-in-court)."""
    return "VENDOR" if party in vendors else "ROLE"


def resolve_contact(party: str, vendors: dict[str, dict[str, Any]],
                    parties: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Address a party only from ERP records: vendors by ``rfq_email``, roles by the ERP project directory.

    A role with no ACTIVE project-directory row gets no address and is drafted for manual routing.

    A vendor-shaped party that is absent from (or not ACTIVE and prequalified in) the ERP directory is an error:
    the follow-up must never reach a vendor the ERP does not know.
    """
    row = vendors.get(party)
    if row is not None:
        if row.get("status") != "ACTIVE" or not row.get("prequalified") or not row.get("rfq_email"):
            raise ValueError(f"vendor {party!r} is not an ACTIVE prequalified ERP vendor with an address")
        return {"kind": "VENDOR", "to_addrs": [row["rfq_email"]], "erp_ref": row["db_ref"]}
    if party.startswith("V-"):
        raise ValueError(f"vendor {party!r} does not exist in the ERP vendor directory")
    entry = (parties or {}).get(party)
    if entry is not None and entry.get("status") == "ACTIVE" and entry.get("email"):
        return {"kind": "ROLE", "to_addrs": [entry["email"]], "erp_ref": entry["db_ref"]}
    return {"kind": "ROLE", "to_addrs": None, "erp_ref": None}


def draft_followups(groups: dict[str, list[dict[str, Any]]], *, as_of: str, threshold_days: int,
                    vendors: dict[str, dict[str, Any]], schedule: dict[str, Any] | None = None,
                    parties: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One deterministic follow-up per party, citing every submittal-log row; no LLM, no wall clock."""
    messages = []
    for party, items in sorted(groups.items()):
        contact = resolve_contact(party, vendors, parties)
        lines = [f"- {r['submittal_id']} | spec {r['spec_section']} | {r['title']} | status {r['status']} | due "
                 f"{r['due_date']} ({days_overdue(r['due_date'], as_of)} days overdue)" for r in items]
        gating = ""
        if schedule and any(r["spec_section"] == schedule.get("spec_section") for r in items):
            gating = (f"\nSpec {schedule['spec_section']} items gate package {schedule['package_id']}: schedule task "
                      f"{schedule['task_code']} must finish by {schedule['need_date']}.\n")
        body = (f"Status as of {as_of}: the following {len(items)} submittal(s) are open and more than "
                f"{threshold_days} days past due, and the next action is with {party}.\n\n" + "\n".join(lines) + "\n" + gating
                + "\nPlease reply with the current status and a committed date for each item.")
        messages.append({
            "party": party, "party_kind": contact["kind"], "to_addrs": contact["to_addrs"], "erp_ref": contact["erp_ref"],
            "subject": f"Overdue submittals ({len(items)}) awaiting {party} as of {as_of}",
            "body_text": body, "submittal_ids": [r["submittal_id"] for r in items],
            "citations": [r["db_ref"] for r in items],
        })
    return messages
