"""``mcp-schedule-risk`` MCP server (stateless specialist): forecast_delivery, critical_path, impact_on_successors."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import networkx as nx
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_schedule_risk import cpm, montecarlo
from mcp_schedule_risk.model import PRIOR_SOURCE, load_model, prior_model

SERVER = "mcp-schedule-risk"
VERSION = "0.1.0"
INSTRUCTIONS = ("Deterministic schedule-risk specialist. forecast_delivery is a seeded numpy Monte Carlo (20k samples) over the "
                "scenario schedule model; critical_path / impact_on_successors run CPM on an immutable schedule_ref from "
                "mcp-schedule. Every number and date is computed in Python, never by a model.")
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)


def _date(name: str, v: str) -> dt.date:
    try:
        return dt.date.fromisoformat(v)
    except ValueError as e:
        raise ToolFailure("INVALID_INPUT", f"{name} {v!r} is not an ISO date") from e


def _normalize_lead(lead: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """R-14b: a quote that says only "40 weeks" (basis UNSTATED / plain ARO) has numeric weeks but no stated start event.
    Forecast it as ARO after approved submittals (the conservative reading) and say so, instead of failing the node."""
    if lead.get("basis") in ("UNSTATED", "ARO") and lead.get("lo_weeks") is not None and lead.get("hi_weeks") is not None:
        note = (f"lead_time.basis {lead['basis']!r} ({lead.get('raw', '')!r}) carries {lead['lo_weeks']}-{lead['hi_weeks']} weeks "
                "but no start event; forecast as ARO_AFTER_APPROVED_SUBMITTALS (approval time added), confirm with the vendor")
        return {**lead, "basis": montecarlo.ARO}, note
    return lead, None


def _check_lead(lead: dict[str, Any]) -> None:
    basis = lead.get("basis")
    if basis == montecarlo.ARO:
        try:
            lo, hi = float(lead["lo_weeks"]), float(lead["hi_weeks"])
        except (KeyError, TypeError, ValueError) as e:
            raise ToolFailure("INVALID_INPUT", f"{basis} needs numeric lo_weeks and hi_weeks") from e
        if not 0 <= lo <= hi:
            raise ToolFailure("INVALID_INPUT", f"lead_time needs 0 <= lo_weeks <= hi_weeks, got {lo}..{hi}")
    elif basis == montecarlo.FIXED_SHIP:
        for k in ("ship_date", "approval_deadline"):
            if k not in lead:
                raise ToolFailure("INVALID_INPUT", f"{basis} needs {k}")
            _date(k, str(lead[k]))
    else:
        raise ToolFailure("INVALID_INPUT", f"lead_time.basis must be one of {list(montecarlo.BASES)}, got {basis!r}")


def load_snapshot(blobs: BlobStore, schedule_ref: str) -> dict[str, Any]:
    try:
        snap = json.loads(blobs.get(schedule_ref))
    except FileNotFoundError as e:
        raise ToolFailure("NOT_FOUND", f"schedule_ref {schedule_ref} is not in the blob store (call mcp-schedule get_schedule)") from e
    except ValueError as e:
        raise ToolFailure("INVALID_INPUT", f"schedule_ref {schedule_ref} is not a schedule snapshot: {e}") from e
    if not isinstance(snap, dict) or snap.get("schema") != "amber.schedule/1":
        raise ToolFailure("INVALID_INPUT", f"schedule_ref {schedule_ref} is not an amber.schedule/1 snapshot")
    return snap


def build_server(*, blob_dir: str | Path | None = None, fixture: str | Path | None = None) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)
    blobs = BlobStore(blob_dir)

    async def forecast_delivery(a: dict[str, Any]) -> ToolOutcome:
        model = load_model(a.get("model_ref"), fixture=fixture, blobs=blobs)
        vid = a["vendor_id"]
        lead, lead_note = _normalize_lead(a["lead_time"])
        _check_lead(lead)
        award, need = _date("award_date", a["award_date"]), _date("need_date", a["need_date"])
        if need <= award:
            raise ToolFailure("INVALID_INPUT", "need_date must be after award_date")
        # R-56: a vendor absent from the model, or present with no slip history, gets an EXPLICIT wide prior band
        # (flagged low-confidence with provenance) instead of NOT_FOUND. The server cannot see ERP, so it distinguishes
        # only NO_SLIP_HISTORY (vendor in the model, no history) from VENDOR_NOT_IN_MODEL; the caller knows ERP membership.
        prior: str | None = None
        seed = a.get("seed")
        if vid not in model.vendor_ids:
            prior = "VENDOR_NOT_IN_MODEL"
        elif lead["basis"] == montecarlo.ARO and vid not in model.mean_slip_weeks:
            prior = "NO_SLIP_HISTORY"
        if prior:
            model, seed = prior_model(model, vid, seed)
        out = montecarlo.forecast(model, vid, lead, award=award, need=need, seed=seed, n=a.get("n_samples"))
        if prior is None and lead_note is None:
            return ToolOutcome(result=out)
        warnings: list[dict[str, str]] = []
        reasons: list[dict[str, Any]] = []
        score = 1.0
        if prior:
            msg = (f"basis=prior; reason={prior}; source={PRIOR_SOURCE}; assumed_mean_slip_weeks={model.mean_slip_weeks[vid]}; "
                   f"vendor {vid} has no schedule-model history, so this is a wide prior band, not a vendor forecast")
            warnings.append({"code": "PRIOR_BAND", "message": msg[:900]})
            reasons.append({"trigger_type": "LOW_CONFIDENCE", "severity": "MEDIUM", "message": msg[:400]})
            score = 0.5
        if lead_note:
            warnings.append({"code": "LEAD_BASIS_ASSUMED", "message": lead_note[:900]})
            reasons.append({"trigger_type": "LOW_CONFIDENCE", "severity": "LOW", "message": lead_note[:400]})
            score = min(score, 0.7)
        confidence = {"score": score, "band": "LOW" if score < 0.6 else "MEDIUM", "method": "rule_composite",
                      "components": {"extraction": score, "citation_coverage": 1.0, "arithmetic": 1.0, "cross_source_agreement": 1.0},
                      "rationale": "prior band, not vendor history" if prior else "lead-time start event assumed, not stated"}
        return ToolOutcome(result=out, status="NEEDS_HUMAN", hitl={"required": True, "blocking": False, "reasons": reasons},
                           warnings=warnings, confidence=confidence)

    def _cpm(schedule_ref: str) -> tuple[dict[str, Any], cpm.Cpm]:
        snap = load_snapshot(blobs, schedule_ref)
        try:
            g = cpm.build_graph(snap)
            return snap, cpm.compute(g, dt.date.fromisoformat(snap["data_date"]))
        except cpm.ScheduleError as e:
            raise ToolFailure("INVALID_INPUT", str(e)) from e

    async def critical_path(a: dict[str, Any]) -> ToolOutcome:
        _, r = _cpm(a["schedule_ref"])
        tasks = [{"task_code": c, "early_start": r.es[c].isoformat(), "early_finish": r.ef[c].isoformat(),
                  "late_start": r.ls[c].isoformat(), "late_finish": r.lf[c].isoformat(),
                  "total_float_days": r.float_days[c], "critical": r.float_days[c] <= 0} for c in sorted(r.order)]
        return ToolOutcome(result={"tasks": tasks, "critical_path": cpm.critical_chain(r)})

    async def impact_on_successors(a: dict[str, Any]) -> ToolOutcome:
        snap, base = _cpm(a["schedule_ref"])
        code = a["task_code"]
        if code not in base.graph:
            raise ToolFailure("NOT_FOUND", f"task_code {code!r} is not in the schedule")
        new_finish = _date("new_finish_date", a["new_finish_date"])
        new_dur = (new_finish - base.es[code]).days
        if new_dur < 0:
            raise ToolFailure("INVALID_INPUT", f"new_finish_date {new_finish} is before {code}'s early start {base.es[code]}")
        after = cpm.compute(base.graph, dt.date.fromisoformat(snap["data_date"]), {code: new_dur})
        downstream = nx.descendants(base.graph, code)
        impacted = []
        for c in after.order:
            if c == code or c not in downstream:
                continue
            if after.ef[c] == base.ef[c]:
                continue
            delay = (after.ef[c] - base.ef[c]).days
            impacted.append({"task_code": c, "old_finish": base.ef[c].isoformat(), "new_finish": after.ef[c].isoformat(),
                             "float_consumed_days": max(0, min(delay, max(base.float_days[c], 0)))})
        return ToolOutcome(result={"impacted": impacted, "project_finish_delta_days": (after.project_finish - base.project_finish).days})

    for name, fn, desc in [
        ("forecast_delivery", forecast_delivery, "Seeded Monte Carlo delivery forecast: P50/P80/P95, P(on time), float at P80, drivers."),
        ("critical_path", critical_path, "CPM early/late dates, total float and the critical chain for a schedule_ref."),
        ("impact_on_successors", impact_on_successors, "Successor tasks pushed (and float consumed) if a task finishes on a new date."),
    ]:
        register_tool(s, server_name=SERVER, tool=name, fn=fn, description=desc, tool_version=VERSION, annotations=RO)
    return s
