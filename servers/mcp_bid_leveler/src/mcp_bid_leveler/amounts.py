"""Signed, cents-exact money parsing for quote figures (R-14b). Pure Python; the model never emits a number.

``specialist_common.money.parse_money`` is whole-dollar and unsigned: it refuses cents and reads ``($12,000)`` as a
charge. Quote extraction needs the exact figure, so this parses to ``Decimal`` first and only then maps to the contract's
integer-USD ``Money``: credits stay negative, and a figure with cents is rounded half away from zero to whole dollars and
REPORTED (``AmountNote``) so the harness can flag it; it is never rounded silently.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from amber_specialist_common.money import parse_amount  # noqa: F401  (re-exported; one shared implementation)


@dataclass(frozen=True)
class AmountNote:
    kind: str           # "CENTS" | "CREDIT"
    text: str           # the cited text the figure came from
    exact: str          # the exact decimal, e.g. "1294350.50" / "-12000"
    whole_usd: int      # what the integer-USD contract carries


def to_whole_usd(v: Any) -> tuple[int, AmountNote | None] | None:
    d = parse_amount(v)
    if d is None:
        return None
    whole = int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))   # ROUND_HALF_UP is away from zero for negatives too
    text = str(v).strip()
    if d != whole:
        return whole, AmountNote("CENTS", text, format(d, "f"), whole)
    if d < 0:
        return whole, AmountNote("CREDIT", text, format(d, "f"), whole)
    return whole, None
