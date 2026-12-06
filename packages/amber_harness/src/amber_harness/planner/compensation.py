"""Truthful compensation status for a cancelled job (E7 feature 42).

Cancel never dispatches (R-32/R-33): it makes no provider call and never writes COMPENSATED, so this reports what the
ledger actually says about external effects the job left behind, never what we wish had happened:

``NO_EXTERNAL_EFFECTS``           no effect reached a provider (local-only drafts do not count)
``REVERSED``                      every effect that reached a provider was already compensated (ledger COMPENSATED)
``MANUAL_COMPENSATION_REQUIRED``  at least one effect is still standing at a provider: a COMMITTED send/order, a provider
                                  DRAFT left in place, or a PREPARED row whose outcome was never reconciled (the provider
                                  may or may not have acted). Each is listed with the compensation the node recorded, if any.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

NO_EXTERNAL_EFFECTS = "NO_EXTERNAL_EFFECTS"
REVERSED = "REVERSED"
MANUAL_COMPENSATION_REQUIRED = "MANUAL_COMPENSATION_REQUIRED"


def compensation_summary(c: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    standing: list[dict[str, Any]] = []
    reversed_: list[dict[str, Any]] = []
    for r in c.execute("SELECT idem_key, node_id, connector, action, mode, status, external_ref, compensation"
                       " FROM idempotency_ledger WHERE job_id=? AND status IN ('COMMITTED','COMPENSATED','PREPARED')"
                       " ORDER BY prepared_at, idem_key", (job_id,)):
        row = {"node_id": r["node_id"], "connector": r["connector"], "action": r["action"], "mode": r["mode"],
               "ledger_status": r["status"], "external_ref": r["external_ref"],
               "compensation": json.loads(r["compensation"]) if r["compensation"] else None}
        if r["status"] == "COMPENSATED":
            reversed_.append(row)
        elif r["status"] == "PREPARED":
            standing.append({**row, "note": "outcome unreconciled: the provider may have acted"})
        elif r["mode"] == "DRAFT" and not r["external_ref"]:
            continue  # a local-only draft never reached a provider
        else:
            standing.append(row)
    status = MANUAL_COMPENSATION_REQUIRED if standing else (REVERSED if reversed_ else NO_EXTERNAL_EFFECTS)
    return {"compensation_status": status, "standing_effects": standing, "reversed_effects": reversed_}
