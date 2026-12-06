"""Deterministic reading of a vendor's reply to a submittal chaser (R-17).

No LLM and no wall clock. A reply is tied to its chaser by ``in_reply_to`` (or ``thread_id``) = the chaser's Message-ID,
and only to submittal ids the chaser itself listed (an id is never invented from the reply). Every finding carries a
citation: the exact character span of the reply text it was read from.

Reading rules, per line/sentence "segment" of the reply (a segment mentioning no id applies to the chaser's ids that no
other segment addressed):

* ``SUBMITTED``       the segment says it has been submitted/uploaded/resubmitted and is not future or negated
* ``COMMITTED_DATE``  the segment states a calendar date together with a commitment cue (will/commit/by/expect/...)
* otherwise the item is ``UNCLEAR`` (a human reads it; nothing is written to the log)

Two segments that disagree about one id make it ``UNCLEAR`` rather than a guess.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_LONG = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
                   re.I)
_DONE = re.compile(r"\b(?:(?:has|have|had|was|were)\s+(?:now\s+|just\s+|already\s+)?(?:been\s+)?(?:submitted|uploaded|resubmitted)"
                   r"|(?:we|i)\s+(?:just\s+|have\s+|already\s+)?(?:submitted|resubmitted|uploaded)"
                   r"|(?:submitted|resubmitted|uploaded)\s+(?:today|yesterday|this morning|on\s+\S+))", re.I)
_NOT_DONE = re.compile(r"\b(?:not|n't|never|yet to|will|shall|going to|to be|expect|plan|hope|once|until|unless)\b", re.I)
_COMMIT = re.compile(r"\b(?:commit|will|expect|by|no later than|target|promise|deliver|plan|should|on or before)\b", re.I)
_ANY_ID = re.compile(r"\b\d{2} \d{2} \d{2}(?:\.\d{2})?-\d{3}\b")
_SPLIT = re.compile(r"(?:(?!\n|;|\.(?:\s|$)).)+")  # lines and sentences


def parse_dates(text: str) -> list[tuple[str, int, int]]:
    """Every calendar date in ``text`` as ``(iso, start, end)``; impossible dates (2027-02-30) are skipped."""
    found: list[tuple[str, int, int]] = []
    for m in _ISO.finditer(text):
        try:
            found.append((date(int(m[1]), int(m[2]), int(m[3])).isoformat(), m.start(), m.end()))
        except ValueError:
            continue
    for m in _LONG.finditer(text):
        try:
            found.append((date(int(m[3]), _MONTHS[m[1].lower()[:3]], int(m[2])).isoformat(), m.start(), m.end()))
        except ValueError:
            continue
    return sorted(found, key=lambda d: d[1])


def _segments(body: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _SPLIT.finditer(body) if m.group().strip()]


def _classify(seg: str) -> dict[str, Any] | None:
    dates = parse_dates(seg)
    if _DONE.search(seg) and not _NOT_DONE.search(_DONE.sub(" ", seg)):
        return {"kind": "SUBMITTED", "committed_date": None}
    if dates and _COMMIT.search(seg):
        return {"kind": "COMMITTED_DATE", "committed_date": dates[-1][0]}
    return None


def extract_reply(body: str, *, submittal_ids: list[str], reply_message_id: str) -> list[dict[str, Any]]:
    """One finding per id the chaser listed: ``{submittal_id, kind, committed_date, citation}``."""
    segs = [(a, b, body[a:b], [i for i in submittal_ids if i in body[a:b]]) for a, b in _segments(body)]
    addressed = {i for *_, ids in segs for i in ids}
    claims: dict[str, list[dict[str, Any]]] = {i: [] for i in submittal_ids}
    for a, b, text, ids in segs:
        c = _classify(text)
        if c is None:
            continue
        if not ids and _ANY_ID.search(text):  # about an item this chaser never listed: not ours to apply
            continue
        targets = ids or [i for i in submittal_ids if i not in addressed]
        for i in targets:
            claims[i].append({**c, "span": [a, b]})
    out = []
    for i in submittal_ids:
        mine = claims[i]
        agreed = {(c["kind"], c["committed_date"]) for c in mine}
        if len(agreed) == 1:
            c = mine[0]
            kind, cdate, span = c["kind"], c["committed_date"], c["span"]
        else:
            kind, cdate, span = "UNCLEAR", None, (mine[0]["span"] if mine else [0, 0])
        out.append({"submittal_id": i, "kind": kind, "committed_date": cdate,
                    "citation": _citation(body, span, reply_message_id) if mine else None})
    return out


def _citation(body: str, span: Any, message_id: str) -> dict[str, Any]:
    """Round 1 keys (``source``/``span``/``quote``) plus the E2 ``EMAIL_SPAN`` anchor, whose ``char_start``/``char_end``
    slice ``body`` (the E2 ``body_text``) to exactly ``quoted_text`` (the trimmed segment)."""
    seg = body[span[0]:span[1]]
    lo = span[0] + (len(seg) - len(seg.lstrip()))
    hi = lo + len(seg.strip())
    return {"source": "email", "message_id": message_id, "span": list(span), "quote": body[span[0]:span[1]].strip(),
            "anchor_type": "EMAIL_SPAN", "email_id": message_id, "char_start": lo, "char_end": hi, "quoted_text": body[lo:hi]}


def outcome(f: dict[str, Any], *, as_of: str) -> str:
    """CLOSED (reported submitted), RECOVERED (committed date; the schedule absorbs it or no task is linked), ESCALATED
    (needs a person: schedule exposure, unknown exposure, or an unreadable reply), STALE (committed date already past)."""
    if f["kind"] == "SUBMITTED":
        return "CLOSED"
    if f["kind"] != "COMMITTED_DATE":
        return "ESCALATED"
    if f["committed_date"] < as_of:
        return "STALE"
    status = (f.get("exposure") or {}).get("status")
    return "ESCALATED" if status in ("EXPOSED", "UNAVAILABLE") else "RECOVERED"


def plan_change(f: dict[str, Any], *, as_of: str) -> dict[str, Any] | None:
    """The one ``update_submittal`` patch a finding justifies, or None (stale/unclear replies never touch the log).

    ``status`` moves only on a reported submission. A committed date is not a column of the log, so it stamps
    ``last_activity_at`` with the reply's own timestamp; the date itself is carried in the approval and the report."""
    if outcome(f, as_of=as_of) == "STALE" or f["kind"] == "UNCLEAR":
        return None
    stamp = f.get("received_at") or f"{as_of}T00:00:00Z"
    patch = {"status": "SUBMITTED", "last_activity_at": stamp} if f["kind"] == "SUBMITTED" else {"last_activity_at": stamp}
    return {"submittal_id": f["submittal_id"], "patch": patch, "outcome": outcome(f, as_of=as_of),
            "committed_date": f["committed_date"], "citation": f["citation"], "party": f.get("party")}


def _chain(reply: dict[str, Any]) -> list[str]:
    """Every Message-ID the reply points at: in_reply_to, References (list or header string), thread_id."""
    refs = reply.get("references")
    if isinstance(refs, str):
        refs = re.findall(r"<[^<>\s]+>", refs) or refs.split()
    return [r for r in [reply.get("in_reply_to"), *(refs or []), reply.get("thread_id")] if r]


def correlate(reply: dict[str, Any], chasers: dict[str, dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """The chaser (keyed by Message-ID) this reply answers, plus why it was or was not accepted.

    Accepted only when some id in the reply's thread (``in_reply_to``, the full ``References`` chain, ``thread_id``)
    is a chaser Message-ID and the sender is one of that chaser's recipients (a stranger quoting the thread is not
    the vendor). A reply to an intermediate message still carries the chaser id in its References."""
    for ref in _chain(reply):
        chaser = chasers.get(ref)
        if chaser is not None:
            sender = str(reply.get("from_addr", "")).strip().lower()
            if sender not in {a.lower() for a in chaser["to_addrs"]}:
                return None, "SENDER_NOT_A_CHASER_RECIPIENT"
            return chaser, "OK"
    return None, "NO_CHASER_MATCH"
