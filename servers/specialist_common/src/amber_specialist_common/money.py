"""Integer-USD parsing. The model never emits a number; Python parses it out of cited text."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

_MONEY = re.compile(r"\$?\s*(\d[\d,]*)(?:\.(\d+))?")


def cell_text(v: Any) -> str:
    """Canonical text of a spreadsheet cell value (the string a citation quotes)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def parse_money(v: Any) -> int | None:
    """``$1,234`` / ``1234`` / ``"$0 - included"`` -> whole dollars; ``None`` when there is no whole-dollar figure."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float):
        return int(v) if v >= 0 and v == int(v) else None
    m = _MONEY.search(str(v))
    if not m:
        return None
    whole, frac = m.group(1).replace(",", ""), m.group(2)
    if frac and Decimal(f"0.{frac}") != 0:
        return None  # cents are not whole dollars; refuse rather than round
    return int(whole)


# ------------------------------------------------------------------------------------------------ signed, cents-exact
# Shared by bid leveler quote extraction and harness citation checks. ``parse_money`` above stays whole-dollar/unsigned.
_AMOUNT = re.compile(r"(?P<open>\(|-|−|–)?\s*\$?\s*(?P<neg2>-|−)?\s*(?P<whole>\d[\d,]*)(?:\.(?P<frac>\d+))?\s*(?P<close>\))?")


def parse_amount(v: Any) -> Decimal | None:
    """``$1,294,350.50`` -> Decimal; ``($12,000)`` / ``-$12,000`` / ``$-12,000`` -> negative; no figure -> ``None``."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(str(v))
    m = _AMOUNT.search(str(v))
    if not m:
        return None
    amount = Decimal(m["whole"].replace(",", "") + ("." + m["frac"] if m["frac"] else ""))
    negative = bool(m["neg2"]) or m["open"] in ("-", "−", "–") or (m["open"] == "(" and m["close"] == ")")
    return -amount if negative else amount
