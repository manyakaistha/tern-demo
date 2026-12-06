"""A cited plain-text email quote -> a ``QuoteExtraction`` envelope that ``level_bids`` accepts (#54, E6 feature 28).

``mcp_doc_parser.emailquote.extract_email_quote`` reads the four commercial fields (price, validity, lead time,
exclusions) of a quote written in an email body, every one with an ``EMAIL_SPAN`` citation. This module is the pure,
deterministic bridge from that reading into the stored quote shape (``amber_specialist_common.records``), so a vendor who
answers in plain text is leveled by the same ``level_bids`` as one who attaches a PDF. It is NOT an MCP tool (the frozen
tool shape is unchanged); the harness calls it in-process.

Rules (nothing is guessed):

* The caller passes only a COMPLETE extraction. Anything unresolved never reaches this module.
* Money is parsed with the shared signed ``parse_amount`` from the cited text and must equal the extractor's integer
  cents. The contract carries whole USD, so cents are rounded half away from zero and the rounding is REPORTED
  (``AMOUNT_CENTS_ROUNDED`` warning + a MEDIUM hitl reason), exactly as ``extract_quote`` does for attachments. The exact
  figure is kept as integer ``price_cents`` in the returned meta.
* A lump-sum text quote has one line item (the total). Scope: ``no exclusions`` -> every scope item ``INCLUDED_ZERO``;
  a stated exclusion list -> an item that textually matches an exclusion is ``EXCLUDED`` (so ``level_bids`` adds its cited
  allowance), every other item is ``INCLUDED_ZERO`` (the vendor enumerated its exclusions). Exclusions that match no
  scope item are listed in an ``EMAIL_QUOTE_EXCLUSIONS`` warning, not dropped.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from amber_schemas.models import tools as T
from amber_specialist_common import confidence as conf
from pydantic import ValidationError

from mcp_bid_leveler.amounts import parse_amount, to_whole_usd


class EmailQuoteError(ValueError):
    """The extraction cannot be turned into a quote; the harness opens a clarification instead of leveling it."""

    def __init__(self, field: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.field, self.reason = field, reason


def _tokens(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", text.lower()))


def _matches(scope_item: str, exclusion: str) -> bool:
    a, b = _tokens(scope_item), _tokens(exclusion)
    return bool(a and b and (a <= b or b <= a))


def _validity_warning(field: dict[str, Any], quote_date: date | None) -> dict[str, str]:
    until: str | None = field.get("until")
    days = field.get("days")
    if until is None and days is not None and quote_date is not None:
        until = (quote_date + timedelta(days=int(days))).isoformat()
    return {"code": "QUOTE_VALIDITY", "message": (
        f"valid_until={until or 'unknown'}; quote_date={quote_date.isoformat() if quote_date else 'unknown'}; "
        f"validity_days={days if days is not None else 'n/a'}; text={field['citation']['quoted_text']!r}")[:900]}


def email_quote_envelope(*, extraction: dict[str, Any], cite: Callable[[dict[str, Any]], dict[str, Any]], vendor_id: str,
                         rev: str, package_id: str, scope_items: list[str],
                         quote_date: date | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """-> (stored quote envelope, meta). ``cite`` turns an extractor span into an envelope ``Citation`` object (the
    caller re-verifies it against the preserved raw message). ``meta`` = ``{"price_cents", "citation_ids"}``."""
    if extraction.get("status") != "COMPLETE":
        raise EmailQuoteError("*", "INCOMPLETE", "only a COMPLETE email quote can be leveled")
    f = extraction["fields"]
    price, validity, lead, excl = f["price"], f["validity"], f["lead_time"], f["exclusions"]
    got = to_whole_usd(price["citation"]["quoted_text"])
    if got is None:
        raise EmailQuoteError("price", "AMOUNT_UNPARSEABLE", f"cannot read an amount from {price['citation']['quoted_text']!r}")
    whole, note = got
    exact = parse_amount(price["citation"]["quoted_text"])
    if exact is None or int(exact * 100) != int(price["amount_cents"]):
        raise EmailQuoteError("price", "AMOUNT_MISMATCH",
                              f"the cited text {price['citation']['quoted_text']!r} does not equal {price['amount_cents']} cents")
    if exact < 0:
        raise EmailQuoteError("price", "NEGATIVE_AMOUNT", "a negative total is a credit, not a price")

    cites: dict[str, dict[str, Any]] = {}

    def cid(name: str, span: dict[str, Any]) -> str:
        cites.setdefault(name, cite(span))
        return cites[name]["citation_id"]

    pc = cid("price", price["citation"])
    vc = cid("validity", validity["citation"])
    lc = cid("lead_time", lead["citation"])
    ec = cid("exclusions", excl["citation"])
    excluded_items: list[str] = [] if excl.get("none") else list(excl.get("items", []))
    scope: dict[str, Any] = {}
    matched: set[str] = set()
    for item in scope_items:
        hit = next((x for x in excluded_items if _matches(item, x)), None)
        if hit is not None:
            matched.add(hit)
            scope[item] = {"status": "EXCLUDED", "citation_ids": [ec], "note": f"vendor excludes: {hit}"}
        else:
            scope[item] = {"status": "INCLUDED_ZERO", "citation_ids": [ec if excl.get("none") else pc],
                           "note": "covered by the vendor's lump-sum email total; "
                                   + ("vendor states no exclusions" if excl.get("none") else "not named in the vendor's exclusions")}
    result: dict[str, Any] = {
        "vendor_id": vendor_id, "rev": rev, "package_alias": {"text": package_id, "citation_id": pc},
        "line_items": [{"line": 1, "desc": "Lump-sum total stated in the vendor's email", "amount": whole, "citation_id": pc}],
        "printed_total": {"amount": whole, "citation_id": pc}, "scope": scope,
        "lead_time": {"raw": lead["citation"]["quoted_text"][:300], "basis": "ARO",
                      "lo_weeks": lead["min_days"] / 7, "hi_weeks": lead["max_days"] / 7, "citation_id": lc},
        "tech": {}}
    try:
        T.QuoteExtraction.model_validate(result)
    except ValidationError as e:
        raise EmailQuoteError("*", "SCHEMA", f"email quote failed QuoteExtraction validation: {e.errors()[0]}") from e

    warnings = [_validity_warning(validity, quote_date)]
    unmapped = [x for x in excluded_items if x not in matched]
    if unmapped:
        warnings.append({"code": "EMAIL_QUOTE_EXCLUSIONS", "message": (
            "vendor exclusions that match no scope item (priced outside this leveling): " + "; ".join(unmapped))[:900]})
    hitl = None
    if note is not None:
        warnings.append({"code": "AMOUNT_CENTS_ROUNDED" if note.kind == "CENTS" else "AMOUNT_CREDIT", "message": (
            f"{note.text!r} is exactly {note.exact}; the contract carries whole USD, so {note.whole_usd:,} is used "
            "(rounded half away from zero)")[:900]})
        hitl = {"required": True, "blocking": False, "reasons": [{
            "trigger_type": "LOW_CONFIDENCE", "severity": "MEDIUM",
            "message": f"email quote figure with cents was rounded to whole USD: {note.text} -> {note.whole_usd:,}"[:400],
            "citation_ids": [pc]}]}
    used = sorted({pc, vc, lc, ec})
    confidence = conf.composite(
        extraction=conf.NATIVE_TEXT_QUALITY, citation_coverage=1.0, arithmetic=1.0, cross_source_agreement=1.0,
        method="deterministic", rationale="email-quote/1: every field cited at an EMAIL_SPAN re-verified on the raw message")
    envelope: dict[str, Any] = {
        "schema_version": "amber.envelope/1.0", "status": "OK", "result": result,
        "citations": [cites[k] for k in sorted(cites, key=lambda n: cites[n]["citation_id"])],
        "warnings": warnings, "confidence": confidence, "source": "EMAIL_TEXT"}
    if hitl:
        envelope["hitl"] = hitl
    return envelope, {"price_cents": int(price["amount_cents"]), "citation_ids": used}
