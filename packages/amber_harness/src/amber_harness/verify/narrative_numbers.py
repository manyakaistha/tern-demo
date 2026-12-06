"""Match numeric lexemes to a deterministic evidence rendering."""
from __future__ import annotations

import re
from collections import Counter

_NUMERIC = re.compile(r"\d[\d,.]*")


def unsupported_numbers(prose: str, evidence: str) -> list[str]:
    observed = Counter(_NUMERIC.findall(prose))
    allowed = Counter(_NUMERIC.findall(evidence))
    return sorted((observed - allowed).elements())
