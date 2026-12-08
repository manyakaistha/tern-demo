"""Quote ordering uses supplier revisions and dates, never the time a message arrived."""
from __future__ import annotations

import json
import re
from datetime import date
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from typing import Any


def revision_key(revision: str) -> tuple[tuple[int, Any], ...]:
    label = re.sub(r"^rev(?:ision)?[\s._-]*", "", revision.strip(), flags=re.I).casefold()
    return tuple((1, int(part)) if part.isdigit() else (0, part)
                 for part in re.split(r"(\d+)", label) if part)


def quote_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def quote_metadata(data: bytes, mime_type: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Preserve a supplied quote date, or derive it from the source, before choosing the current quote.

    PDF/workbook ingestion can supply the document's date in ``meta.quote_date``. Email uses its Date header;
    structured quotes use their quote_date field. Unknown dates do not imply an ordering.
    """
    result = dict(meta)
    own_date = quote_date(meta.get("quote_date"))
    if own_date is None:
        if mime_type.split(";", 1)[0].strip().lower() == "message/rfc822":
            header = BytesHeaderParser().parsebytes(data).get("Date")
            try:
                own_date = parsedate_to_datetime(str(header)).date() if header else None
            except (ValueError, TypeError, OverflowError):
                pass
        elif mime_type.split(";", 1)[0].strip().lower() == "application/json":
            try:
                value = json.loads(data)
                own_date = quote_date(value.get("quote_date")) if isinstance(value, dict) else None
            except (ValueError, UnicodeDecodeError):
                pass
    if own_date is not None:
        result["quote_date"] = own_date.isoformat()
    return result


def stale_reasons(revision: str, meta: dict[str, Any], current_revision: str,
                  current_meta: dict[str, Any]) -> list[str]:
    reasons = []
    incoming_revision, previous_revision = revision_key(revision), revision_key(current_revision)
    # An absent label (including a bare "Rev") conveys no revision order. A known date can still order it.
    if incoming_revision and previous_revision and incoming_revision < previous_revision:
        reasons.append("older_revision")
    incoming, current = quote_date(meta.get("quote_date")), quote_date(current_meta.get("quote_date"))
    if incoming is not None and current is not None and incoming < current:
        reasons.append("older_quote_date")
    return reasons
