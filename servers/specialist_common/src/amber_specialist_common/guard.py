"""No-invented-entities output guard (E-33): every vendor, manufacturer or model-number-like string in an output must
appear in the input documents (or be an explicitly allowed request input such as the package id)."""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_SUFFIX = (r"Co\.?|Inc\.?|LLC|Ltd\.?|Corp\.?|Corporation|Company|Systems|Electric|Electrical|Power|Supply|Partners|Mfg\.?|"
           r"Manufacturing|Switchgear|Gear|Industries|Technologies")
ENTITY = re.compile(
    rf"\b(?:[A-Z][A-Za-z&.]+\s+){{1,4}}(?:{_SUFFIX})(?=\W|$)"          # Northline Electrical Supply, Cobalt Switchgear Co.
    r"|\b(?:[A-Z][A-Za-z]{2,}\s+){1,3}[A-Z]{1,4}[A-Za-z]*\s*\d[\w.-]*\b"    # Eaton Magnum DS 100 style
    r"|\b[A-Z]{2,}[A-Z0-9]*-\d[\w.-]*\b|\bItem\s*#\s*[\w.-]+")        # model / tag numbers: MSG-2, SWG-480V-DC02, Item #26-04
_TOK = re.compile(r"[a-z0-9]+")


def norm(s: str) -> str:
    return " ".join(_TOK.findall(s.lower()))


def entities_in(text: str) -> set[str]:
    return {m.group(0).strip().rstrip(".") for m in ENTITY.finditer(text)}


def string_leaves(obj: Any, skip_keys: frozenset[str] = frozenset({"citation_id", "citation_ids", "spec_citation_id",
                                                                      "vendor_citation_ids", "artifact_id", "schema_version"})) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in skip_keys:
                yield from string_leaves(v, skip_keys)
    elif isinstance(obj, list):
        for v in obj:
            yield from string_leaves(v, skip_keys)


def corpus_of(docs: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for d in docs:
        parts += [b["text"] for b in d.get("blocks", [])]
        for t in d.get("tables", []):
            parts += [str(v) for r in t["rows"] for v in r["cells"].values()]
        for s in d.get("sheets") or []:
            parts += [str(v) for v in s["cells"].values() if v is not None]
    return "\n".join(parts)


def unseen_entities(obj: Any, corpus: str, allow: Iterable[str] = ()) -> list[str]:
    """Entity-like strings in ``obj`` that do not occur in ``corpus`` (nor in ``allow``)."""
    hay = norm(corpus) + " " + " ".join(norm(a) for a in allow)
    bad = []
    for s in string_leaves(obj):
        for e in entities_in(s):
            if norm(e) not in hay:
                bad.append(e)
    return sorted(set(bad))
