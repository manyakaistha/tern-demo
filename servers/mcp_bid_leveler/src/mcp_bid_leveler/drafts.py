"""The data an ``Extractor`` returns: claims anchored to evidence units, NOT yet citations.

``extract_quote`` turns every ``Ref`` into a verified citation (or drops the claim), so no extractor, live or
deterministic, can put an unanchored fact into a ``QuoteExtraction``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from amber_specialist_common.llm import LlmUsage
from amber_specialist_common.sources import SourceSet
from amber_specialist_common.tech import TechHit

from mcp_bid_leveler.amounts import AmountNote


@dataclass(frozen=True)
class Ref:
    uid: str            # "d0/b17" | "d0/t1.r5" | "d1/Pricing!D8"
    quote: str          # text located at that unit
    col: str | None = None


@dataclass
class LineDraft:
    line: int
    desc: str
    amount: int
    ref: Ref


@dataclass
class ScopeDraft:
    status: str                      # INCLUDED_PRICED | INCLUDED_ZERO | EXCLUDED | MISSING | AMBIGUOUS
    refs: list[Ref] = field(default_factory=list)
    amount: int | None = None
    note: str | None = None


@dataclass
class LeadDraft:
    raw: str
    basis: str
    ref: Ref
    lo_weeks: float | None = None
    hi_weeks: float | None = None
    ship_date: str | None = None
    approval_deadline: str | None = None


@dataclass
class ExtractionDraft:
    name: str
    lines: list[LineDraft] = field(default_factory=list)
    printed_total: tuple[int, Ref] | None = None
    package_alias: tuple[str, Ref] | None = None
    scope: dict[str, ScopeDraft] = field(default_factory=dict)
    lead_time: LeadDraft | None = None
    tech: list[TechHit] = field(default_factory=list)
    rev: str | None = None
    usage: LlmUsage = field(default_factory=LlmUsage)
    notes: list[str] = field(default_factory=list)
    amounts: list[AmountNote] = field(default_factory=list)     # cents / credit figures behind lines + total (R-14b)


@dataclass
class ExtractRequest:
    vendor_id: str
    package_id: str
    scope_items: list[str]
    rev: str | None = None
    quote_date: date | None = None          # the quote email's Date, when a parsed email is among the inputs (R-67)


class Extractor(Protocol):
    """Injectable quote extractor. Implementations: ``TableExtractor`` (deterministic, no LLM) and
    ``ClaudeExtractor`` (Claude Sonnet 5.5 structured output over block-IDed text)."""

    name: str
    deterministic: bool

    async def extract(self, src: SourceSet, req: ExtractRequest) -> ExtractionDraft: ...
