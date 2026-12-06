"""Deterministic extraction of a vendor quote written in the plain text of an email (E6 feature 28, C-08).

No LLM and no wall clock. The input is the email's plain ``body`` text (the string every ``EMAIL_SPAN`` offsets into);
every value returned carries a citation whose ``char_start``/``char_end`` slice the body to exactly ``quoted_text``.

A quote is usable only when it states all four commercial fields: a firm price, a validity period, a lead time and its
exclusions (an explicit "no exclusions" counts). Anything else is NEVER guessed:

* a field that is absent                          -> listed in ``missing``
* a field stated twice with different values      -> listed in ``ambiguous`` with every candidate and its span
* a price hedged as an estimate/budgetary/"TBD"   -> ``ambiguous`` (``NON_BINDING_PRICE``)
* a unit price with no total                      -> ``ambiguous`` (``UNIT_PRICE_ONLY``)

and the result carries a ``clarification`` ticket body (questions for the vendor) instead of ``fields`` that look
complete. Quoted reply text (``>`` lines, everything after an ``On ... wrote:`` line) is ignored: figures from an earlier
message are not this message's quote. Money is exact: a ``Decimal`` read from the text, reported as integer cents.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

EXTRACTOR_VERSION = "email-quote/1"
REQUIRED_FIELDS = ("price", "validity", "lead_time", "exclusions")

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_LONG = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
_MONEY = re.compile(r"(?:(?:US)?\$|USD\s*)\s*(\d[\d,]*(?:\.\d{1,2})?)(?![\d,]*\d)(?!\s*(?:[km]\b|mm\b|million|thousand))", re.I)
_SHORTHAND = re.compile(r"(?:(?:US)?\$|USD\s*)\s*\d[\d,]*(?:\.\d+)?\s*(?:[km]\b|mm\b|million|thousand)", re.I)
_PRICE_CUE = re.compile(r"\b(?:total|lump[- ]sum|price|pricing|quote[sd]?|bid|net|amount|cost|delivered|ex[- ]works|fob)\b", re.I)
_HEDGE = re.compile(r"\b(?:approx(?:imate(?:ly)?)?\.?|about|around|roughly|ballpark|budgetary|estimate[sd]?|est\.|tbd|"
                    r"to be determined|subject to change|non[- ]binding|indicative|up to)\b", re.I)
_UNIT = re.compile(r"(?:\bper\s+(?:unit|each|ea|item|lf|foot|piece)\b|/\s*(?:ea|unit|lf|ft)\b|\beach\b|\bunit price\b)", re.I)
_SEG = re.compile(r"[^\n]+")
# Any currency other than USD is NEVER read as dollars: the figure stays out of leveling until the vendor states USD.
_FOREIGN_CCY = re.compile(r"(?:[€£¥₹]|\bC\$|\bCA\$|\bA\$|\b(?:EUR|GBP|CAD|AUD|NZD|CHF|JPY|CNY|RMB|MXN|INR|SEK|NOK|DKK)\b)")
_VAL_DAYS = re.compile(r"\b(?:valid|good|firm|held|hold|open)\b[^.\n]{0,30}?\b(\d{1,3})\s*(?:calendar\s+|business\s+)?days?\b", re.I)
_VAL_DAYS2 = re.compile(r"\b(\d{1,3})[- ]days?\s+(?:validity|quote|pricing|price|proposal|offer)\b", re.I)
_VAL_UNTIL = re.compile(r"\b(?:valid|good|firm|held|expires?|expiring|open)\b[^.\n]{0,30}?\b(?:until|through|thru|till|on|by|to)\b\s*(?P<d>[^.\n]{4,24})", re.I)
_LEAD = re.compile(r"(?P<a>\d{1,3})(?:\s*(?:-|–|to)\s*(?P<b>\d{1,3}))?\s*(?P<u>weeks?|wks?|days?|months?)\b", re.I)
_LEAD_CUE = re.compile(r"\b(?:lead[- ]?time|ship(?:s|ping|ment)?|deliver(?:y|ies|ed)?|ARO|after (?:receipt|order|po|approval|release))\b", re.I)
_EXCL = re.compile(r"\b(?:exclu(?:de[sd]?|ding|sions?)|not included|not in (?:our )?(?:scope|price|quote))\b", re.I)
_NO_EXCL = re.compile(r"\b(?:no|zero|without any|nothing)\s+(?:exclusions?|exceptions?|excluded)\b|\bnothing (?:is )?excluded\b", re.I)
_WROTE = re.compile(r"^\s*(?:On\b.{0,120}\bwrote:|-{2,}\s*Original Message\s*-{2,}|From:\s.+)\s*$", re.I)


def _cite(email_id: str, body: str, start: int, end: int) -> dict[str, Any]:
    return {"anchor_type": "EMAIL_SPAN", "email_id": email_id, "char_start": start, "char_end": end,
            "quoted_text": body[start:end]}


def _lines(body: str) -> list[tuple[int, int]]:
    """``(start, end)`` of every non-empty line of the NEW message text (quoted history is dropped)."""
    out = []
    for m in _SEG.finditer(body):
        line = m.group()
        if _WROTE.match(line):
            break
        if line.lstrip().startswith(">") or not line.strip():
            continue
        out.append((m.start(), m.end()))
    return out


def _sentences(body: str, a: int, b: int) -> list[tuple[int, int]]:
    """Sentence-ish pieces of one line (split after ``. `` and on ``;``), never inside a decimal like 1.5 or $1,200.50."""
    cuts, i = [a], a
    for m in re.finditer(r"(?<=[a-z\)])\.(?=\s)|;", body[a:b]):
        i = a + m.end()
        cuts.append(i)
    cuts.append(b)
    return [(s, e) for s, e in zip(cuts, cuts[1:], strict=False) if body[s:e].strip(" ;.")]


def _to_iso(text: str) -> tuple[str, int, int] | None:
    for rx, mk in ((_ISO, lambda m: (int(m[1]), int(m[2]), int(m[3]))),
                   (_LONG, lambda m: (int(m[3]), _MONTHS[m[1].lower()[:3]], int(m[2])))):
        m = rx.search(text)
        if m:
            try:
                return date(*mk(m)).isoformat(), m.start(), m.end()
            except ValueError:
                return None
    return None


def _cents(s: str) -> int:
    return int((Decimal(s.replace(",", "")) * 100).to_integral_value())


def _is_negative(seg: str, start: int, end: int) -> bool:
    """A leading minus (``-$5,000``) or accounting parentheses (``($5,000)``) makes a figure a credit, never a price."""
    prev, nxt = seg[start - 1:start] if start else "", seg[end:end + 1]
    if prev == "(" and nxt == ")":
        return True
    return prev in ("-", "−", "–") and (start < 2 or seg[start - 2] in " \t:(;,")


def _distinct(cands: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    seen: dict[Any, dict[str, Any]] = {}
    for c in cands:
        seen.setdefault(c[key] if not isinstance(c[key], dict) else tuple(sorted(c[key].items())), c)
    return list(seen.values())


def _price(body: str, email_id: str, segs: list[tuple[int, int]]) -> tuple[list[dict[str, Any]], list[str]]:
    cands, notes = [], []
    for a, b in segs:
        for s, e in _sentences(body, a, b):
            seg = body[s:e]
            if not _PRICE_CUE.search(seg):
                continue
            for m in _SHORTHAND.finditer(seg):  # "$1.2M": never read as $1.20
                cands.append({"amount_cents": None, "amount": m.group().strip(), "kind": "TOTAL", "hedged": True,
                              "shorthand": True, "citation": _cite(email_id, body, s + m.start(), s + m.end())})
            for m in _MONEY.finditer(seg):
                span = (s + m.start(), s + m.end())
                tail = seg[m.end():m.end() + 24]
                head = seg[max(0, m.start() - 40):m.start()]
                cents = _cents(m.group(1))
                if _is_negative(seg, m.start(), m.end()):
                    cands.append({"amount_cents": -cents, "amount": f"{Decimal(-cents) / 100:.2f}", "kind": "TOTAL", "hedged": True,
                                  "negative": True, "citation": _cite(email_id, body, *span)})
                    continue
                kind = "UNIT" if _UNIT.search(seg[m.end() - 1:m.end() + 18]) or _UNIT.search(head[-14:]) else "TOTAL"
                hedged = bool(_HEDGE.search(head) or _HEDGE.search(tail))
                if re.search(r"\b(?:freight|shipping|tax|deposit|adder|option|alternate|add)\b", head[-30:] + tail[:12], re.I) \
                        and not re.search(r"\btotal\b", seg, re.I):
                    notes.append("SECONDARY_AMOUNT_IGNORED")
                    continue
                cands.append({"amount_cents": cents, "amount": f"{Decimal(cents) / 100:.2f}", "kind": kind, "hedged": hedged,
                              "citation": _cite(email_id, body, *span)})
    return cands, notes


def _validity(body: str, email_id: str, segs: list[tuple[int, int]]) -> list[dict[str, Any]]:
    cands = []
    for a, b in segs:
        for s, e in _sentences(body, a, b):
            seg = body[s:e]
            for m in _VAL_DAYS.finditer(seg):
                cands.append({"days": int(m[1]), "citation": _cite(email_id, body, s + m.start(), s + m.end())})
            for m in _VAL_DAYS2.finditer(seg):
                cands.append({"days": int(m[1]), "citation": _cite(email_id, body, s + m.start(), s + m.end())})
            for m in _VAL_UNTIL.finditer(seg):
                got = _to_iso(m["d"])
                if got:
                    iso, i, j = got
                    off = s + m.start("d")
                    cands.append({"until": iso, "citation": _cite(email_id, body, s + m.start(), off + j)})
    return cands


def _lead(body: str, email_id: str, segs: list[tuple[int, int]]) -> list[dict[str, Any]]:
    cands = []
    for a, b in segs:
        for s, e in _sentences(body, a, b):
            seg = body[s:e]
            if not _LEAD_CUE.search(seg) or _VAL_DAYS.search(seg) and not re.search(r"lead|ship|deliver|ARO", seg, re.I):
                continue
            for m in _LEAD.finditer(seg):
                if re.search(r"\b(?:valid|good|firm|hold|held)\b", seg[max(0, m.start() - 30):m.start()], re.I):
                    continue  # that is a validity period
                unit = m["u"].lower()
                per = 7 if unit.startswith(("w",)) else 30 if unit.startswith("m") else 1
                lo, hi = int(m["a"]) * per, int(m["b"] or m["a"]) * per
                cands.append({"min_days": lo, "max_days": hi, "citation": _cite(email_id, body, s + m.start(), s + m.end())})
    return cands


def _exclusions(body: str, email_id: str, segs: list[tuple[int, int]]) -> list[dict[str, Any]]:
    cands = []
    for idx, (a, b) in enumerate(segs):
        for s, e in _sentences(body, a, b):
            seg = body[s:e]
            n = _NO_EXCL.search(seg)
            if n:
                cands.append({"items": [], "none": True, "citation": _cite(email_id, body, s + n.start(), s + n.end())})
                continue
            m = _EXCL.search(seg)
            if not m:
                continue
            rest = seg[m.end():].lstrip(" :-")
            items = [x.strip(" .") for x in re.split(r",|;|\band\b", rest) if x.strip(" .")]
            end = e
            if not items and idx + 1 < len(segs):  # "Exclusions:" followed by bullet lines
                j = idx + 1
                while j < len(segs) and re.match(r"\s*(?:[-*•]|\d+[.)])\s+", body[segs[j][0]:segs[j][1]]):
                    items.append(re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", body[segs[j][0]:segs[j][1]]).strip(" ."))
                    end = segs[j][1]
                    j += 1
            if items:
                cands.append({"items": items, "none": False, "citation": _cite(email_id, body, s + m.start(), end)})
    return cands


_QUESTIONS = {"price": "State one firm total price in USD (not an estimate, budgetary figure or unit price).",
              "currency": "State the currency of every figure (USD is required).",
              "validity": "State how long the quote is valid (days or an end date).",
              "lead_time": "State the lead time from order to delivery in weeks or days.",
              "exclusions": "List what is excluded, or state that there are no exclusions."}


def build_clarification(email_id: str, missing: list[str], ambiguous: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The ticket body for whatever is missing or ambiguous (``None`` when the quote is complete)."""
    needed = list(dict.fromkeys([*missing, *(a["field"] for a in ambiguous)]))
    if not needed:
        return None
    return {"kind": "EMAIL_QUOTE_CLARIFICATION", "email_id": email_id, "fields_needed": needed,
            "questions": [_QUESTIONS[f] for f in needed],
            "reasons": {**{f: "MISSING" for f in missing}, **{a["field"]: a["reason"] for a in ambiguous}}}


def extract_email_quote(body: str, *, email_id: str) -> dict[str, Any]:
    """Read a plain-text email quote. See the module docstring for the never-guess contract."""
    segs = _lines(body)
    price_c, notes = _price(body, email_id, segs)
    fields: dict[str, Any] = {}
    missing: list[str] = []
    ambiguous: list[dict[str, Any]] = []

    totals = [c for c in price_c if c["kind"] == "TOTAL"]
    firm = [c for c in totals if not c["hedged"]]
    if firm and len({c["amount_cents"] for c in firm}) == 1 and not [c for c in totals if c["hedged"]]:
        c = firm[0]
        fields["price"] = {"amount": c["amount"], "amount_cents": c["amount_cents"], "currency": "USD", "citation": c["citation"]}
    elif totals or price_c:
        reason = ("UNSUPPORTED_AMOUNT_FORMAT" if any(c.get("shorthand") for c in totals) else
                  "NEGATIVE_AMOUNT" if any(c.get("negative") for c in totals) else
                  "NON_BINDING_PRICE" if totals and not firm else
                  "CONFLICTING_PRICES" if len({c["amount_cents"] for c in totals}) > 1 or (firm and len(firm) != len(totals)) else
                  "UNIT_PRICE_ONLY")
        ambiguous.append({"field": "price", "reason": reason, "candidates": [
            {"amount": c["amount"], "kind": c["kind"], "hedged": c["hedged"], "citation": c["citation"]} for c in (totals or price_c)]})
    else:
        missing.append("price")

    for name, cands, ident in (("validity", _validity(body, email_id, segs), None),
                               ("lead_time", _lead(body, email_id, segs), None),
                               ("exclusions", _exclusions(body, email_id, segs), None)):
        keyed = [{**c, "_k": repr({k: v for k, v in c.items() if k != "citation"})} for c in cands]
        uniq = _distinct(keyed, "_k")
        if not uniq:
            missing.append(name)
        elif len(uniq) > 1:
            ambiguous.append({"field": name, "reason": "CONFLICTING_STATEMENTS",
                              "candidates": [{k: v for k, v in c.items() if k != "_k"} for c in uniq]})
        else:
            fields[name] = {k: v for k, v in uniq[0].items() if k != "_k"}
    if "lead_time" in fields and fields["lead_time"]["min_days"] != fields["lead_time"]["max_days"]:
        fields["lead_time"]["range"] = True  # a range is reported as a range; gates use max_days (the conservative end)

    foreign = [{"text": m.group(), "citation": _cite(email_id, body, a + m.start(), a + m.end())}
               for a, b in segs for m in _FOREIGN_CCY.finditer(body[a:b])]
    if foreign:  # a non-USD currency mention anywhere in the new message: the price is not usable as dollars
        ambiguous.append({"field": "currency", "reason": "NON_USD_CURRENCY", "candidates": foreign})
        if "price" in fields:
            del fields["price"]
            missing.append("price")
    clarification = build_clarification(email_id, missing, ambiguous)
    return {"extractor_version": EXTRACTOR_VERSION, "email_id": email_id,
            "status": "NEEDS_CLARIFICATION" if clarification else "COMPLETE",
            "fields": fields, "missing": missing, "ambiguous": ambiguous, "notes": sorted(set(notes)),
            "clarification": clarification}
