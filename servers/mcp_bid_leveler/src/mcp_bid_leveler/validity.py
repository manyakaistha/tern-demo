"""Quote-validity grammar (R-67): "valid for 30 days", "Validity: 60 days", "valid until 2027-01-05", "valid through 1/5/2027".

Pure Python. ``valid_until`` is only computed when the quote date is known (the parsed email's ``date``); the award date is
NOT available to ``extract_quote``, so comparing ``valid_until`` with the award date is done by the caller from the
``QUOTE_VALIDITY`` warning this module feeds (see ``extract.validity_warning``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_UNIT_DAYS = {"day": 1, "week": 7, "wk": 7, "month": 30}
_DUR = re.compile(r"(?:valid(?:ity)?(?:\s+(?:for|period|of))?|good\s+for|firm\s+for|held\s+for)\s*[:\-]?\s*(?:a\s+period\s+of\s+)?"
                  r"(?P<n>\d{1,3})\s*(?:calendar\s+)?(?P<u>day|week|wk|month)s?\b", re.I)
_DUR_AFTER = re.compile(r"(?P<n>\d{1,3})[- ](?P<u>day|week|wk|month)s?\s+(?:price\s+)?validity\b", re.I)
_ABS = re.compile(r"(?:valid|validity|good|firm|expires?)\s*(?:until|through|thru|till|to|by|on|:)\s*(?:and\s+including\s+)?"
                  r"(?P<d>\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4})", re.I)


@dataclass(frozen=True)
class Validity:
    raw: str
    days: int | None = None            # relative: valid this many days from the quote date
    until: date | None = None          # absolute expiry date


def _parse_date(s: str) -> date | None:
    s = s.strip().rstrip(".")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s)
        if "/" in s:
            m, d, y = (int(x) for x in s.split("/"))
            return date(y, m, d)
        m1 = re.fullmatch(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", s)
        if m1 and m1[1][:3].lower() in _MONTHS:
            return date(int(m1[3]), _MONTHS[m1[1][:3].lower()], int(m1[2]))
        m2 = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", s)
        if m2 and m2[2][:3].lower() in _MONTHS:
            return date(int(m2[3]), _MONTHS[m2[2][:3].lower()], int(m2[1]))
    except ValueError:
        return None
    return None


def parse_validity(text: str) -> Validity | None:
    m = _ABS.search(text)
    if m and (d := _parse_date(m["d"])):
        return Validity(m.group(0).strip(), until=d)
    m = _DUR.search(text) or _DUR_AFTER.search(text)
    if m:
        return Validity(m.group(0).strip(), days=int(m["n"]) * _UNIT_DAYS[m["u"].lower()])
    return None


def quote_date_of(docs: list[dict[str, Any]]) -> date | None:
    """The parsed email's ``date`` (ISO 8601 from ``parse_email``); ``None`` when there is no dated email."""
    for d in docs:
        raw = d.get("date") if isinstance(d, dict) else None
        if isinstance(raw, str) and raw:
            try:
                return datetime.fromisoformat(raw).date()
            except ValueError:
                continue
    return None


def valid_until(v: Validity, quote_date: date | None) -> date | None:
    if v.until is not None:
        return v.until
    if v.days is not None and quote_date is not None:
        return quote_date + timedelta(days=v.days)
    return None
