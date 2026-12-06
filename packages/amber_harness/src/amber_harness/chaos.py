"""Deterministic crash points for chaos evals (T-01). Inert unless AMBER_CHAOS_KILL is set.

AMBER_CHAOS_KILL="<point>@<node_id>", point in {after_prepare, after_send}. The process SIGKILLs
itself at exactly that ledger window, which random external kills rarely hit.
"""
from __future__ import annotations

import os

from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill  # noqa: F401  (re-exported: the one shared helper)


def maybe_kill(point: str, node_id: str) -> None:
    spec = os.environ.get("AMBER_CHAOS_KILL")
    if spec and spec == f"{point}@{node_id}":
        hard_kill(os.getpid())
