"""Shared prompt pieces and schema fragments for the live Claude extractors (no forced tool_choice, no Citations API)."""
from __future__ import annotations

from typing import Any

UNIT_RULES = (
    "Evidence is given as lines `[unit_id pPAGE] text`. Cite ONLY unit ids that appear in the input, exactly as written "
    "(for example d0/b17, d0/t1.r5, d1/Pricing!D8). Every `quote` must be copied VERBATIM from that unit's text; a quote "
    "that cannot be found there is discarded. Never compute, sum, convert or round a number: copy the text that shows it. "
    "Never invent a vendor, manufacturer, model or number that is not in the input. If something is not stated, return an "
    "empty array for it rather than guessing."
)

CITED = {"type": "object", "additionalProperties": False, "required": ["unit_id", "quote"],
         "properties": {"unit_id": {"type": "string"}, "quote": {"type": "string"}}}


def array_of(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item}


def obj(required: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(required), "properties": required}


S = {"type": "string"}
I = {"type": "integer"}  # noqa: E741
