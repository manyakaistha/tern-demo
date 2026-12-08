"""Resolve explicitly carried-forward quotation evidence before comparing extractors."""
from __future__ import annotations

import re
from dataclasses import replace

from amber_specialist_common.sources import SourceSet

from mcp_bid_leveler.drafts import ExtractionDraft, Ref, ScopeDraft

REV_TITLE = re.compile(r"\b(?:quotation|quote)\s+Rev(?:ision)?\.?\s*([A-Z])\b", re.I)
CARRY_FORWARD = re.compile(
    r"\ball other terms of Rev(?:ision)?\.?\s*([A-Z])\s+(?:remain|are) unchanged\b", re.I)


def revision_sources(src: SourceSet, rev: str | None) -> tuple[SourceSet, SourceSet | None]:
    """Use explicitly referenced prior revisions only as evidence for unchanged terms.

    Evidence indices stay tied to the original input refs. A carry-forward statement
    alone cannot establish any value when the prior quotation is absent.
    """
    prior = next((m[1].upper() for u in src.units if (m := CARRY_FORWARD.search(u.text))), None)
    if prior is None or prior == rev:
        return src, None
    archived = {u.doc for u in src.units if u.kind in ("block", "cell") and
                any(m[1].upper() == prior for m in REV_TITLE.finditer(u.text))}
    if not archived or len(archived) == len(src.docs):
        return src, None

    def select(prior_only: bool) -> SourceSet:
        docs = [d if (i in archived) == prior_only else {"artifact_id": d["artifact_id"]}
                for i, d in enumerate(src.docs)]
        return SourceSet(docs, src.refs)

    return select(False), select(True)


def reconcile_revisions(drafts: list[ExtractionDraft], src: SourceSet, rev: str | None) -> list[ExtractionDraft]:
    """Apply the same revision boundary to every extractor, keeping original citation anchors.

    A prior quotation supplies unchanged terms only. Its prices and any terms explicitly
    replaced in the current quotation are historical evidence, not current disagreements.
    Conflicting readings within the current sources still reach the ordinary merge.
    """
    current, prior = revision_sources(src, rev)
    if prior is None:
        return drafts

    def current_ref(ref: Ref | None) -> bool:
        return ref is not None and current.cite(ref.uid, ref.quote, ref.col) is not None

    updated = {h.param for d in drafts for h in d.tech if current.cite(h.uid, h.quote, h.col)}
    scoped = {item for d in drafts for item, entry in d.scope.items() if any(current_ref(r) for r in entry.refs)}
    lead_updated = any(d.lead_time and current_ref(d.lead_time.ref) for d in drafts)
    out = []
    for d in drafts:
        scope = {}
        for item, entry in d.scope.items():
            refs = [r for r in entry.refs if current_ref(r) or
                    (item not in scoped and prior.cite(r.uid, r.quote, r.col))]
            scope[item] = replace(entry, refs=refs) if refs else ScopeDraft("MISSING")
        tech = [h for h in d.tech if current.cite(h.uid, h.quote, h.col) or
                (h.param not in updated and prior.cite(h.uid, h.quote, h.col))]
        out.append(replace(d, lines=[ln for ln in d.lines if current_ref(ln.ref)],
                           printed_total=d.printed_total if d.printed_total and current_ref(d.printed_total[1]) else None,
                           package_alias=d.package_alias if d.package_alias and current_ref(d.package_alias[1]) else None,
                           lead_time=d.lead_time if d.lead_time and (current_ref(d.lead_time.ref) or not lead_updated) else None,
                           scope=scope, tech=tech))
    return out
