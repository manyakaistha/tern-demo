"""Absent-approver delegation (``approval_delegation`` in ``<config>/policy.yaml``; off unless enabled there).

    approval_delegation:
      enabled: true
      timeout_hours: 48                      # on the engine clock (FileClock in the simulated-days demo)
      backup_approver: "script:backup-approver"
      trigger_types: [IRREVERSIBLE_ACTION]   # which tickets carry a decision deadline

A ticket of a listed trigger type is opened with ``expires_at = opened + timeout_hours`` and its HITL wait carries that
deadline as ``wake_at``. When the deadline passes with the ticket still OPEN, the node re-runs and, in ONE transaction
(``core.suspend_on_wait``), the primary ticket becomes EXPIRED (resolution names the delegate and the new ticket) and a
delegated ticket assigned to ``backup_approver`` opens. Only the assignee may decide the delegated ticket; a late
decision on the expired ticket is refused (``core.resolve_hitl``). The delegated ticket has no deadline of its own.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DELEGATION_KEY = "approval_delegation"  # the proposed_diff field of a delegated ticket
HITL_TRIGGERS = frozenset({"CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT", "LOW_CONFIDENCE", "BUDGET_THRESHOLD",
                           "SCHEDULE_RISK", "MISSING_DATA", "VENDOR_ARITHMETIC_DISCREPANCY", "IRREVERSIBLE_ACTION",
                           "COST_GUARD"})


@dataclass(frozen=True)
class ApprovalDelegation:
    timeout_hours: float
    backup_approver: str
    trigger_types: frozenset[str]

    def applies(self, trigger_type: str) -> bool:
        return trigger_type in self.trigger_types


def parse(section: Any) -> ApprovalDelegation | None:
    """``None`` when the section is absent or ``enabled`` is false; ``ValueError`` on a malformed enabled section
    (fail closed at startup rather than silently running without a deadline)."""
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(f"{DELEGATION_KEY} must be a mapping")
    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{DELEGATION_KEY}.enabled must be a boolean")
    if not enabled:
        return None
    hours, backup = section.get("timeout_hours"), section.get("backup_approver")
    types = section.get("trigger_types", ["IRREVERSIBLE_ACTION"])
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise ValueError(f"{DELEGATION_KEY}.timeout_hours must be a finite positive number")
    if not isinstance(backup, str) or not backup.strip():
        raise ValueError(f"{DELEGATION_KEY}.backup_approver must name an actor")
    if not isinstance(types, list) or not types or not set(types) <= HITL_TRIGGERS:
        raise ValueError(f"{DELEGATION_KEY}.trigger_types must be a non-empty list of {sorted(HITL_TRIGGERS)}")
    return ApprovalDelegation(float(hours), backup.strip(), frozenset(types))


def load(path: Path) -> ApprovalDelegation | None:
    """Read the section from a policy file; a missing file means delegation is off."""
    if not path.exists():
        return None
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a mapping")
    return parse(data.get(DELEGATION_KEY))
