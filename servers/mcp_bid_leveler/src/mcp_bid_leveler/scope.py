"""Deterministic scope sweep (E-20): exclusion recall net + inclusion evidence, per scope item, over EVERY unit
(blocks incl. footnotes, table rows, spreadsheet cells). Needs no LLM; the LLM's scope answers are unioned with it
and any disagreement becomes AMBIGUOUS.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from amber_specialist_common.sources import SourceSet, Unit

from mcp_bid_leveler.drafts import LineDraft, Ref, ScopeDraft

EXCLUSION_CUES = re.compile(
    r"exclud\w*|\bnot\s+included\b|\bnot\s+in\s+(?:our\s+|the\s+)?(?:scope|price|quote|bid)\b|\bby\s+others\b"
    r"|\bby\s+(?:the\s+)?(?:electrical\s+|general\s+|installing\s+|mechanical\s+)?contractor\b"
    r"|\bby\s+(?:the\s+)?(?:owner|purchaser|buyer|customer|gc|ec)\b"
    r"|\b(?:supplied|furnished|provided|performed)\s+by\s+(?:others|owner|contractor)\b"
    r"|\bFOB\s+(?:factory|shop|plant|origin|mill|our)\b|\bavailable\s+at\s+additional\s+cost\b|\bat\s+(?:additional|extra)\s+cost\b"
    r"|\badditional\s+charge\b|\boptional\b|\bNIC\b", re.I)
INCLUSION_CUES = re.compile(
    r"\binclu\w*|\bdeliver\w*\s+(?:to\s+(?:the\s+)?(?:job\s*)?site|(?:&|and)\s+set)|\bset\s+in\s+place\b"
    r"|\bFOB\s+(?:job\s*site|site|destination)\b", re.I)

ITEM_KEYWORDS: dict[str, str] = {
    "freight_to_jobsite": r"freight|shipping|transport\w*|\bdeliver\w*\s+to\s+(?:the\s+)?(?:job\s*)?site|\bFOB\b",
    "rigging_offload_set": r"rigging|off-?load\w*|unload\w*|\bsetting\b|\bset\s+in\s+place\b|delivered\s*(?:&|and)\s*set",
    "seismic_cert_anchoring": r"seismic|anchorage|anchoring",
    "factory_witness_test": r"witness|\bFAT\b|factory\s+(?:acceptance\s+)?test\w*",
    "startup_field_service": r"start-?\s?up|commissioning|field\s+service",
}
_INCLUSION_LIST = re.compile(r"\b(?:price|quote|proposal|bid|scope)\s+includes?\b", re.I)
_STOP = {"to", "of", "and", "the", "for", "a", "in"}


def keywords_for(item: str) -> re.Pattern[str]:
    if item in ITEM_KEYWORDS:
        return re.compile(ITEM_KEYWORDS[item], re.I)
    toks = [t for t in item.lower().split("_") if t and t not in _STOP]
    return re.compile("|".join(rf"\b{re.escape(t)}\w*" for t in toks) or re.escape(item), re.I)


def _clauses(text: str) -> list[tuple[str, str | None]]:
    """Return each clause and any explicit inclusion list that governs it."""
    out = []
    for line in text.splitlines():
        for sentence in re.split(r"(?<=[a-z\)])\.\s+(?=[A-Z])", line):
            parts = sentence.split(";")
            included = bool(_INCLUSION_LIST.search(parts[0]) and not EXCLUSION_CUES.search(sentence))
            out.extend((part.strip(), sentence.strip() if included else None) for part in parts if part.strip())
    return out


def unit_clauses(u: Unit) -> list[tuple[str | None, str, str | None]]:
    texts = u.cells.items() if u.kind == "row" else [(None, u.text)]
    return [(column, clause, included) for column, text in texts for clause, included in _clauses(text)]


@dataclass
class SweepResult:
    scope: dict[str, ScopeDraft]
    exclusions: list[tuple[Ref, list[str]]] = field(default_factory=list)   # every exclusion clause + items it maps to
    unmapped: list[Ref] = field(default_factory=list)                        # exclusion cue with no known scope item


def _first_words(desc: str, n: int = 3) -> str:
    return " ".join(re.findall(r"\w+", desc)[:n])


def sweep_scope(src: SourceSet, scope_items: list[str], lines: list[LineDraft]) -> SweepResult:
    kw = {i: keywords_for(i) for i in scope_items}
    excl: dict[str, list[Ref]] = {i: [] for i in scope_items}
    incl: dict[str, list[Ref]] = {i: [] for i in scope_items}
    res = SweepResult(scope={})
    for u in src.units:
        for col, clause, included in unit_clauses(u):
            ref = Ref(u.uid, clause, col)
            hit_items = [i for i in scope_items if kw[i].search(clause)]
            if EXCLUSION_CUES.search(clause):
                res.exclusions.append((ref, hit_items))
                if not hit_items:
                    res.unmapped.append(ref)
                for i in hit_items:
                    excl[i].append(ref)
            elif included or INCLUSION_CUES.search(clause):
                for i in hit_items:
                    incl[i].append(Ref(u.uid, included or clause, col))
    for i in scope_items:
        line_hit = next((ln for ln in lines if kw[i].search(_first_words(ln.desc))), None)
        text_hits = [r for r in incl[i] if not (line_hit and r.uid == line_hit.ref.uid)]
        if excl[i] and (line_hit or text_hits):
            refs = excl[i] + ([line_hit.ref] if line_hit else []) + text_hits
            res.scope[i] = ScopeDraft("AMBIGUOUS", refs, note="exclusion text and inclusion evidence disagree")
        elif excl[i]:
            res.scope[i] = ScopeDraft("EXCLUDED", excl[i])
        elif line_hit:
            res.scope[i] = (ScopeDraft("INCLUDED_PRICED", [line_hit.ref], amount=line_hit.amount) if line_hit.amount > 0
                            else ScopeDraft("INCLUDED_ZERO", [line_hit.ref] + text_hits))
        elif text_hits:
            res.scope[i] = ScopeDraft("INCLUDED_ZERO", text_hits)
        else:
            res.scope[i] = ScopeDraft("MISSING", [], note="no evidence in any document")
    return res
