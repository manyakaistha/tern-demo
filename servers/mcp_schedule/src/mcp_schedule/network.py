"""The 60-task P6-shaped network for project DC02 (SYNTHETIC; generic activity names, no vendors or products).

The switchgear procurement chain is anchored on ``scenario_alpha.json``: its durations are chosen so that, from the data
date (``project.rfq_issue_date``), award lands on ``planned_award_date`` and ``PR-SWGR-2A-DLV`` finishes exactly on
``required_on_site_date`` (the FINISH_ON_OR_BEFORE constraint), i.e. it is on the critical path with zero float. Successors
of delivery: set, terminate, energize, then commissioning. Every other chain runs in parallel with positive float.

``TASKS``: (code, name, wbs, duration_days, constraint_type, constraint_date | "@need", is_long_lead)
``RELS`` : (pred, succ, rel_type, lag_days)
"""
from __future__ import annotations

from typing import Any

NEED = "@need"  # replaced by project.required_on_site_date

TASKS: list[tuple[str, str, str, int, str | None, str | None, int]] = [
    # --- switchgear 2A procurement chain (critical)
    ("PR-SWGR-2A-RFQ", "RFQ issue to bid due, switchgear 2A", "DC02.PR.01", 10, None, None, 0),
    ("PR-SWGR-2A-AWD", "Bid evaluation and award, switchgear 2A", "DC02.PR.02", 31, None, None, 0),
    ("PR-SWGR-2A-PO", "PO execution and order release, switchgear 2A", "DC02.PR.03", 10, None, None, 0),
    ("PR-SWGR-2A-SUB", "Vendor submittal preparation, switchgear 2A", "DC02.PR.04", 21, None, None, 0),
    ("PR-SWGR-2A-REV", "A/E submittal review, switchgear 2A", "DC02.PR.05", 14, None, None, 0),
    ("PR-SWGR-2A-MFG", "Manufacture switchgear 2A lineup", "DC02.PR.06", 252, None, None, 1),
    ("PR-SWGR-2A-FWT", "Factory witness test, switchgear 2A", "DC02.PR.07", 10, None, None, 0),
    ("PR-SWGR-2A-REL", "Release for shipment, switchgear 2A", "DC02.PR.08", 7, None, None, 0),
    ("PR-SWGR-2A-SHP", "Transit to site, switchgear 2A", "DC02.PR.09", 7, None, None, 0),
    ("PR-SWGR-2A-DLV", "Delivery and offload at site, switchgear 2A", "DC02.PR.10", 3, "FINISH_ON_OR_BEFORE", NEED, 1),
    # --- after delivery: set, terminate, energize, commissioning
    ("PR-SWGR-2A-SET", "Set switchgear 2A in electrical room", "DC02.EL.01", 14, None, None, 0),
    ("PR-SWGR-2A-TRM", "Terminate feeders and controls, switchgear 2A", "DC02.EL.02", 21, None, None, 0),
    ("PR-SWGR-2A-ENR", "Energize switchgear 2A", "DC02.EL.03", 5, None, None, 0),
    ("PR-CX-L4L5", "Level 4-5 commissioning", "DC02.CX.01", 30, None, None, 0),
    ("PR-CX-IST", "Integrated systems test", "DC02.CX.02", 21, None, None, 0),
    ("PR-CX-COMPLETE", "Substantial completion", "DC02.CX.03", 0, None, None, 0),
    # --- design, permit, site and building
    ("PR-DESIGN-IFC", "Issue drawings for construction", "DC02.GN.01", 60, None, None, 0),
    ("PR-PERMIT", "Building and electrical permits", "DC02.GN.02", 45, None, None, 0),
    ("PR-SITE-MOB", "Site mobilization", "DC02.SI.01", 14, None, None, 0),
    ("PR-SITE-UTIL", "Site utilities tie-in", "DC02.SI.02", 40, None, None, 0),
    ("PR-SITE-EXC", "Excavation and earthwork", "DC02.SI.03", 45, None, None, 0),
    ("PR-SITE-FND", "Foundations", "DC02.SI.04", 60, None, None, 0),
    ("PR-SITE-SLAB", "Electrical room slab", "DC02.SI.05", 30, None, None, 0),
    ("PR-SITE-ROOF", "Structure and roof", "DC02.SI.06", 60, None, None, 0),
    ("PR-SITE-ENV", "Building envelope dried-in", "DC02.SI.07", 30, None, None, 0),
    ("PR-ELEC-RM-READY", "Electrical room ready for equipment", "DC02.SI.08", 0, "FINISH_ON_OR_BEFORE", "2027-11-15", 0),
    # --- electrical infrastructure
    ("PR-DUCT-UG", "Underground duct bank", "DC02.EI.01", 40, None, None, 0),
    ("PR-GRND", "Grounding grid", "DC02.EI.02", 20, None, None, 0),
    ("PR-CONDUIT-OH", "Overhead conduit rough-in", "DC02.EI.03", 60, None, None, 0),
    ("PR-CABLE-PROC", "Feeder cable procurement", "DC02.EI.04", 90, None, None, 0),
    ("PR-CABLE-PULL", "Feeder cable pulling", "DC02.EI.05", 40, None, None, 0),
    ("PR-MV-ENERGIZE", "Utility medium-voltage energization", "DC02.EI.06", 10, None, None, 0),
    # --- mechanical
    ("PR-CRAH-RFQ", "Air handler RFQ and award", "DC02.ME.01", 30, None, None, 0),
    ("PR-CRAH-MFG", "Air handler manufacture", "DC02.ME.02", 200, None, None, 1),
    ("PR-CRAH-DLV", "Air handler delivery", "DC02.ME.03", 5, None, None, 1),
    ("PR-CRAH-SET", "Set air handlers", "DC02.ME.04", 30, None, None, 0),
    ("PR-CHW-PIPE", "Chilled water piping", "DC02.ME.05", 90, None, None, 0),
    ("PR-CHW-FLUSH", "Chilled water flush and fill", "DC02.ME.06", 10, None, None, 0),
    ("PR-CHW-START", "Chilled water startup", "DC02.ME.07", 15, None, None, 0),
    # --- standby generation
    ("PR-GEN-ORDER", "Generator order release", "DC02.GE.01", 15, None, None, 0),
    ("PR-GEN-MFG", "Generator manufacture", "DC02.GE.02", 260, None, None, 1),
    ("PR-GEN-DLV", "Generator delivery", "DC02.GE.03", 5, None, None, 1),
    ("PR-GEN-SET", "Set generators", "DC02.GE.04", 21, None, None, 0),
    ("PR-GEN-FUEL", "Fuel system installation", "DC02.GE.05", 45, None, None, 0),
    ("PR-GEN-LB", "Generator load bank test", "DC02.GE.06", 14, None, None, 0),
    # --- UPS
    ("PR-UPS-ORDER", "UPS order release", "DC02.UP.01", 15, None, None, 0),
    ("PR-UPS-MFG", "UPS manufacture", "DC02.UP.02", 180, None, None, 1),
    ("PR-UPS-DLV", "UPS delivery", "DC02.UP.03", 5, None, None, 1),
    ("PR-UPS-SET", "Set UPS", "DC02.UP.04", 14, None, None, 0),
    ("PR-UPS-BATT", "Battery installation", "DC02.UP.05", 21, None, None, 0),
    # --- controls, fire, monitoring
    ("PR-BMS-DESIGN", "Controls design", "DC02.CT.01", 40, None, None, 0),
    ("PR-BMS-PROC", "Controls equipment procurement", "DC02.CT.02", 60, None, None, 0),
    ("PR-BMS-INSTALL", "Controls installation", "DC02.CT.03", 90, "START_ON_OR_AFTER", "2027-04-01", 0),
    ("PR-FIRE-DESIGN", "Fire protection design", "DC02.CT.04", 30, None, None, 0),
    ("PR-FIRE-INSTALL", "Fire protection installation", "DC02.CT.05", 80, None, None, 0),
    ("PR-FIRE-TEST", "Fire protection acceptance test", "DC02.CT.06", 10, None, None, 0),
    ("PR-EPMS", "Power monitoring integration", "DC02.CT.07", 30, None, None, 0),
    # --- closeout
    ("PR-TRAIN", "Operator training", "DC02.CL.02", 10, None, None, 0),
    ("PR-DOCS", "O&M manuals and closeout documents", "DC02.CL.03", 21, None, None, 0),
    ("PR-PUNCH", "Punch list and turnover", "DC02.CL.04", 14, None, None, 0),
]

RELS: list[tuple[str, str, str, int]] = [
    # procurement chain
    ("PR-SWGR-2A-RFQ", "PR-SWGR-2A-AWD", "FS", 0), ("PR-SWGR-2A-AWD", "PR-SWGR-2A-PO", "FS", 0),
    ("PR-SWGR-2A-PO", "PR-SWGR-2A-SUB", "FS", 0), ("PR-SWGR-2A-SUB", "PR-SWGR-2A-REV", "FS", 0),
    ("PR-SWGR-2A-REV", "PR-SWGR-2A-MFG", "FS", 0), ("PR-SWGR-2A-MFG", "PR-SWGR-2A-FWT", "FS", 0),
    ("PR-SWGR-2A-FWT", "PR-SWGR-2A-REL", "FS", 0), ("PR-SWGR-2A-REL", "PR-SWGR-2A-SHP", "FS", 0),
    ("PR-SWGR-2A-SHP", "PR-SWGR-2A-DLV", "FS", 0),
    # delivery successors: set, terminate, energize
    ("PR-SWGR-2A-DLV", "PR-SWGR-2A-SET", "FS", 0), ("PR-ELEC-RM-READY", "PR-SWGR-2A-SET", "FS", 0),
    ("PR-SWGR-2A-SET", "PR-SWGR-2A-TRM", "FS", 0), ("PR-CABLE-PULL", "PR-SWGR-2A-TRM", "FS", 0),
    ("PR-SWGR-2A-TRM", "PR-SWGR-2A-ENR", "FS", 0), ("PR-MV-ENERGIZE", "PR-SWGR-2A-ENR", "FS", 0),
    ("PR-SWGR-2A-ENR", "PR-CX-L4L5", "FS", 0), ("PR-GEN-LB", "PR-CX-L4L5", "FS", 0), ("PR-UPS-BATT", "PR-CX-L4L5", "FS", 0),
    ("PR-CHW-START", "PR-CX-L4L5", "FS", 0),
    ("PR-CX-L4L5", "PR-CX-IST", "FS", 0), ("PR-BMS-INSTALL", "PR-CX-IST", "FS", 0), ("PR-FIRE-TEST", "PR-CX-IST", "FS", 0),
    ("PR-EPMS", "PR-CX-IST", "FS", 0),
    ("PR-CX-IST", "PR-CX-COMPLETE", "FS", 0), ("PR-PUNCH", "PR-CX-COMPLETE", "FS", 0),
    ("PR-TRAIN", "PR-PUNCH", "FS", 0), ("PR-DOCS", "PR-PUNCH", "FS", 0),
    ("PR-CX-L4L5", "PR-TRAIN", "SS", 10), ("PR-SWGR-2A-TRM", "PR-DOCS", "SS", 7),
    # design -> permit -> site -> building
    ("PR-DESIGN-IFC", "PR-PERMIT", "FS", 0), ("PR-PERMIT", "PR-SITE-EXC", "FS", 0), ("PR-SITE-MOB", "PR-SITE-EXC", "FS", 0),
    ("PR-SITE-MOB", "PR-SITE-UTIL", "FS", 0), ("PR-SITE-EXC", "PR-SITE-FND", "FS", 0), ("PR-SITE-FND", "PR-SITE-SLAB", "FS", 0),
    ("PR-SITE-SLAB", "PR-SITE-ROOF", "FS", 0), ("PR-SITE-ROOF", "PR-SITE-ENV", "FS", 0), ("PR-SITE-ENV", "PR-ELEC-RM-READY", "FS", 0),
    ("PR-SITE-UTIL", "PR-MV-ENERGIZE", "FS", 0),
    # electrical infrastructure
    ("PR-SITE-EXC", "PR-DUCT-UG", "SS", 10), ("PR-DUCT-UG", "PR-GRND", "SS", 14), ("PR-SITE-ENV", "PR-CONDUIT-OH", "SS", -30),
    ("PR-DESIGN-IFC", "PR-CABLE-PROC", "FS", 0), ("PR-CABLE-PROC", "PR-CABLE-PULL", "FS", 0), ("PR-CONDUIT-OH", "PR-CABLE-PULL", "SS", 20),
    ("PR-DUCT-UG", "PR-CABLE-PULL", "FS", 0), ("PR-GRND", "PR-SITE-SLAB", "FS", 0),
    # mechanical
    ("PR-DESIGN-IFC", "PR-CRAH-RFQ", "FS", 0), ("PR-CRAH-RFQ", "PR-CRAH-MFG", "FS", 0), ("PR-CRAH-MFG", "PR-CRAH-DLV", "FS", 0),
    ("PR-CRAH-DLV", "PR-CRAH-SET", "FS", 0), ("PR-ELEC-RM-READY", "PR-CRAH-SET", "FS", 0), ("PR-SITE-ROOF", "PR-CHW-PIPE", "SS", 0),
    ("PR-CHW-PIPE", "PR-CHW-FLUSH", "FS", 0), ("PR-CRAH-SET", "PR-CHW-FLUSH", "FF", 5), ("PR-CHW-FLUSH", "PR-CHW-START", "FS", 0),
    # generators
    ("PR-DESIGN-IFC", "PR-GEN-ORDER", "FS", 0), ("PR-GEN-ORDER", "PR-GEN-MFG", "FS", 0), ("PR-GEN-MFG", "PR-GEN-DLV", "FS", 0),
    ("PR-GEN-DLV", "PR-GEN-SET", "FS", 0), ("PR-SITE-SLAB", "PR-GEN-FUEL", "FS", 0), ("PR-GEN-SET", "PR-GEN-LB", "FS", 0),
    ("PR-GEN-FUEL", "PR-GEN-LB", "FS", 0),
    # UPS
    ("PR-DESIGN-IFC", "PR-UPS-ORDER", "FS", 0), ("PR-UPS-ORDER", "PR-UPS-MFG", "FS", 0), ("PR-UPS-MFG", "PR-UPS-DLV", "FS", 0),
    ("PR-UPS-DLV", "PR-UPS-SET", "FS", 0), ("PR-ELEC-RM-READY", "PR-UPS-SET", "FS", 0), ("PR-UPS-SET", "PR-UPS-BATT", "FS", 0),
    # controls and fire
    ("PR-DESIGN-IFC", "PR-BMS-DESIGN", "FS", 0), ("PR-BMS-DESIGN", "PR-BMS-PROC", "FS", 0), ("PR-BMS-PROC", "PR-BMS-INSTALL", "FS", 0),
    ("PR-DESIGN-IFC", "PR-FIRE-DESIGN", "FS", 0), ("PR-FIRE-DESIGN", "PR-FIRE-INSTALL", "FS", 0), ("PR-SITE-ENV", "PR-FIRE-INSTALL", "FS", 0),
    ("PR-FIRE-INSTALL", "PR-FIRE-TEST", "FS", 0), ("PR-SWGR-2A-TRM", "PR-EPMS", "SS", 0),
]


def task_dicts(need_date: str) -> dict[str, dict[str, Any]]:
    out = {}
    for code, name, wbs, dur, ctype, cdate, long_lead in TASKS:
        out[code] = {"task_code": code, "task_name": name, "wbs": wbs, "duration_days": dur, "constraint_type": ctype,
                     "constraint_date": need_date if cdate == NEED else cdate, "is_long_lead": long_lead}
    return out


def rel_dicts() -> list[dict[str, Any]]:
    return [{"pred": p, "succ": s, "rel_type": k, "lag_days": lag} for p, s, k, lag in RELS]
