"""Deterministic lead-time grammar (E-25): ranges in weeks and fixed ship dates with an approval condition."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

_DATE = r"(?:\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
_FIXED = re.compile(rf"\bship(?:s|ping|ment)?\s+(?:on\s+|by\s+)?(?P<ship>{_DATE})(?P<rest>[^\n]*)", re.I)
_APPROVAL = re.compile(rf"approved\s+submittals?\s+(?:returned|received|released|approved)\s+(?:to\s+\w+\s+)?by\s+(?P<d>{_DATE})", re.I)
_RANGE = re.compile(r"(?P<lo>\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(?P<hi>\d+(?:\.\d+)?)\s*(?:weeks?|wks?)\b(?P<tail>[^.;\n]*)", re.I)
_SINGLE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*(?:weeks?|wks?)\b(?P<tail>[^.;\n]*)", re.I)
CONTEXT = re.compile(r"lead\s*time|deliver|ship|\bARO\b|weeks?|wks?", re.I)


def iso(d: str) -> str:
    if "/" in d:
        m, dd, y = (int(x) for x in d.split("/"))
        return date(y, m, dd).isoformat()
    return date.fromisoformat(d).isoformat()


def _num(s: str) -> float | int:
    f = float(s)
    return int(f) if f == int(f) else f


def parse_lead_time(line: str) -> dict[str, Any] | None:
    """``{"raw", "basis", "lo_weeks"?, "hi_weeks"?, "ship_date"?, "approval_deadline"?}`` or ``None``.

    ``raw`` is a substring of ``line`` so it can be cited verbatim.
    """
    m = _FIXED.search(line)
    if m:
        raw = line[m.start():].strip().rstrip(".")
        out: dict[str, Any] = {"raw": raw, "basis": "FIXED_SHIP_DATE", "ship_date": iso(m["ship"])}
        a = _APPROVAL.search(m["rest"])
        if a:
            out["basis"] = "FIXED_SHIP_DATE_CONDITIONAL"
            out["approval_deadline"] = iso(a["d"])
        return out
    m = _RANGE.search(line)
    if m:
        lo, hi = _num(m["lo"]), _num(m["hi"])
    else:
        m = _SINGLE.search(line)
        if not m:
            return None
        lo = hi = _num(m["n"])
    tail = m["tail"]
    if re.search(r"approved\s+submittals?", tail, re.I):
        basis = "ARO_AFTER_APPROVED_SUBMITTALS"
    elif re.search(r"\bARO\b|receipt\s+of\s+order", tail, re.I):
        basis = "ARO"
    else:
        basis = "UNSTATED"
    return {"raw": m.group(0).strip().rstrip("."), "basis": basis, "lo_weeks": lo, "hi_weeks": hi}
