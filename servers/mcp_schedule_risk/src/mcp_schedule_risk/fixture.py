"""Locate and load ``fixtures/scenario_alpha.json`` (the seed source; never an oracle file)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

NAME = "scenario_alpha.json"


def find_fixture(explicit: str | Path | None = None) -> Path:
    cand = explicit or os.environ.get("AMBER_FIXTURE")
    if cand:
        p = Path(cand)
        if not p.is_file():
            raise FileNotFoundError(f"fixture not found: {p}")
        return p
    for base in (Path(__file__).resolve(), Path.cwd().resolve()):
        for parent in [base, *base.parents]:
            p = parent / "fixtures" / NAME
            if p.is_file():
                return p
    raise FileNotFoundError(f"{NAME} not found; pass --fixture or set AMBER_FIXTURE")


def load_scenario(explicit: str | Path | None = None) -> dict[str, Any]:
    return json.loads(find_fixture(explicit).read_text())
