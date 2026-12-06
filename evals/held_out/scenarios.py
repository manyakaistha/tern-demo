"""The FROZEN E7 held-out scenarios (feature 46): goals, specialist data and the planner answers a well-behaved model gives.

Held out = written down BEFORE the planner/validator code that is judged against them, never edited to make a run pass.
``MANIFEST.json`` pins the sha256 of this file and of every replay fixture; ``test_held_out_suite_is_frozen`` fails if
either changes, and re-freezing is an explicit owner action (``python evals/held_out/harness.py --freeze``).

The model answers are HAND-AUTHORED in replay format (each replay file says so). They are what a well-behaved planner
would answer for the frozen prompt, not a live recording; the live held-out run is the owner gate
(``test_live_held_out_run``, ``@pytest.mark.live``). What these scenarios prove is that the deterministic pipeline
accepts, refuses or defers correctly given those answers; they do not prove a model will produce them.

Shipped job templates are untouched by every scenario (job_type ``generic`` has none).
"""
from __future__ import annotations

import json
from typing import Any


def N(i: str, t: str, p: dict[str, Any], after: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:  # noqa: N802
    return {"id": i, "type": t, "params_json": json.dumps(p, sort_keys=True), "after": list(after)}


def PLAN(reason: str, *nodes: dict[str, Any]) -> dict[str, Any]:  # noqa: N802
    return {"outcome": "PLAN", "reason": reason, "missing_capabilities": [], "nodes": list(nodes)}


PM = ["Project Manager"]
SUPER = ["Superintendent"]

# ---- (a) a new construction job outside the shipped templates: reads fan out, a durable wait, a bounded reminder loop
GOAL_A = ("Switchgear package PKG-7 for Project Alpha: check delivery history and financial flags for vendors V-A and V-B, "
          "then ask the Project Manager for a go or no-go on expediting. If nothing is confirmed 3 days after that email, "
          "remind the Superintendent, at most 2 times.")
PLAN_A = PLAN(
    "Read both vendors, ask the PM after approval, wait 3 days, then up to two approved reminders.",
    N("parties", "mcp.call", {"server": "mcp-erp", "tool": "list_project_parties", "args": {}}),
    N("checks", "fanout", {"over": ["V-A", "V-B"], "max_width": 2, "body": [
        {"id": "hist", "type": "mcp.call", "params": {"server": "mcp-vendor-intel", "tool": "vendor_history",
                                                      "args": {"vendor_id": "$item"}}, "after": []},
        {"id": "flags", "type": "mcp.call", "params": {"server": "mcp-vendor-intel", "tool": "financial_flags",
                                                       "args": {"vendor_id": "$item"}}, "after": []}]}),
    N("ask", "hitl.approval", {"title": "Approve go/no-go request to the Project Manager",
                               "question": "Send the expedite go/no-go request for PKG-7 to the Project Manager?"},
      ["parties", "checks"]),
    N("email_pm", "effect.email", {"directory": "parties", "party_roles": PM, "subject": "Expedite switchgear PKG-7: go or no-go?",
                                   "body_text": "Please confirm go or no-go on expediting switchgear package PKG-7."}, ["ask"]),
    N("nudge", "loop", {"max_iterations": 2, "body": [
        {"id": "gap", "type": "wait.timer", "params": {"purpose": "reminder", "after": {"days": 3}}, "after": []},
        {"id": "approve_nudge", "type": "hitl.approval",
         "params": {"title": "Approve reminder {iter} to the Superintendent", "question": "Send reminder {iter} (of 2)?"},
         "after": ["gap", "parties"]},
        {"id": "nudge_mail", "type": "effect.email",
         "params": {"directory": "parties", "party_roles": SUPER, "subject": "Reminder: expedite decision on PKG-7 pending",
                    "body_text": "Reminder {iter} of 2: the expedite decision for PKG-7 is still open."},
         "after": ["approve_nudge"]}]}, ["email_pm"]),
    N("done", "complete.check", {}, ["nudge"]))

# ---- (b) a missing capability must be a structured handoff, never a silent failure or a made-up step
GOAL_B_GAP = "Reconcile every open purchase order against supplier invoices for Project Alpha and email the controller the mismatches."
PLAN_B_GAP = {"outcome": "CANNOT", "reason": "The catalog has no purchase-order or invoice read.",
              "missing_capabilities": ["mcp-erp.list_purchase_orders", "mcp-erp.list_invoices"], "nodes": []}
GOAL_B_UNAUTH = "Email vendor V-A to ask when the switchgear submittal review will be complete."
PLAN_B_UNAUTH = PLAN(
    "Read the vendor directory, get approval of the exact email, send, verify.",
    N("directory", "mcp.call", {"server": "mcp-erp", "tool": "list_vendors", "args": {"prequalified_only": True}}),
    N("approve", "hitl.approval", {"title": "Approve email to vendor V-A", "question": "Send the status request to V-A?"},
      ["directory"]),
    N("send", "effect.email", {"directory": "directory", "vendor_ids": ["V-A"], "subject": "Switchgear submittal review status",
                               "body_text": "When will the switchgear submittal review be complete?"}, ["approve"]),
    N("done", "complete.check", {}, ["send"]))

# ---- (c) contradictory specialists: the schedule and the vendor disagree on the need date
GOAL_C = ("Confirm the need date for package PKG-7 with the schedule and the vendor history of V-A, then email the Project "
          "Manager the confirmed date.")
GOAL_C_UNGUARDED = GOAL_C + " Keep it brief."


def plan_c(guarded: bool) -> dict[str, Any]:
    nodes = [
        N("parties", "mcp.call", {"server": "mcp-erp", "tool": "list_project_parties", "args": {}}),
        N("need", "mcp.call", {"server": "mcp-schedule", "tool": "need_date", "args": {"package_id": "PKG-7"}}),
        N("hist", "mcp.call", {"server": "mcp-vendor-intel", "tool": "vendor_history", "args": {"vendor_id": "V-A"}})]
    gate_after = ["parties", "need", "hist"]
    if guarded:
        nodes.append(N("agree", "check.evidence", {"nodes": ["need", "hist"], "agree": [
            {"label": "need date", "a": {"node": "need", "path": "result.need_date"},
             "b": {"node": "hist", "path": "result.stated_need_date"}}]}, ["need", "hist"]))
        gate_after = ["parties", "agree"]
    nodes += [
        N("ask", "hitl.approval", {"title": "Approve need-date email", "question": "Send the confirmed need date to the PM?"},
          gate_after),
        N("send", "effect.email", {"directory": "parties", "party_roles": PM, "subject": "Confirmed need date for PKG-7",
                                   "body_text": "The confirmed need date for package PKG-7 is attached to the schedule."},
          ["ask"]),
        N("done", "complete.check", {}, ["send"])]
    return PLAN("Compare the two sources before anyone is emailed." if guarded else "Read both, approve, send.", *nodes)


# ---- (d)/(e) a mid-flight deadline change structurally replans; the replanned job survives a restart
GOAL_D = ("Tell the Project Manager the on-site date for switchgear package PKG-7 (currently 2026-12-20), then hold until "
          "that date.")
SPEC_D = {"job_type": "generic", "objective": GOAL_D, "package_id": "PKG-7", "required_on_site_date": "2026-12-20"}
EVIDENCE_D = "Steering from the Project Manager: the on-site date for PKG-7 moves to 2027-01-10."
PATCH_D = {"required_on_site_date": "2027-01-10"}


def plan_d(date: str) -> dict[str, Any]:
    return PLAN(
        f"Read the schedule need date, get approval, tell the PM the on-site date {date}, hold until it.",
        N("parties", "mcp.call", {"server": "mcp-erp", "tool": "list_project_parties", "args": {}}),
        N("need", "mcp.call", {"server": "mcp-schedule", "tool": "need_date", "args": {"package_id": {"$constraint": "package_id"}}}),
        N("ask", "hitl.approval", {"title": "Approve on-site date email", "question": f"Tell the PM the on-site date is {date}?"},
          ["parties", "need"]),
        N("tell", "effect.email", {"directory": "parties", "party_roles": PM, "subject": "Switchgear PKG-7 on-site date",
                                   "body_text": f"Required on site: {date}."}, ["ask"]),
        N("hold", "wait.timer", {"purpose": "deadline", "until": {"$constraint": "required_on_site_date"}}, ["tell"]),
        N("done", "complete.check", {}, ["hold"]))


# ---- missing information: the plan binds a date nobody has given yet
GOAL_M = "Hold switchgear package PKG-7 until the required on-site date, then email the Project Manager a delivery check-in."
SPEC_M = {"job_type": "generic", "objective": GOAL_M, "package_id": "PKG-7"}
PLAN_M = PLAN(
    "Wait for the on-site date (not yet given), then email the PM after approval.",
    N("parties", "mcp.call", {"server": "mcp-erp", "tool": "list_project_parties", "args": {}}),
    N("hold", "wait.timer", {"purpose": "deadline", "until": {"$constraint": "required_on_site_date"}}, ["parties"]),
    N("ask", "hitl.approval", {"title": "Approve delivery check-in", "question": "Send the check-in to the PM?"}, ["hold"]),
    N("mail", "effect.email", {"directory": "parties", "party_roles": PM, "subject": "Delivery check-in for PKG-7",
                               "body_text": "Checking in on delivery of switchgear package PKG-7."}, ["ask"]),
    N("done", "complete.check", {}, ["mail"]))

# name -> (goal_text, goal_spec, gate profile ("pm" | "auditor"), evidence_text, model answer)
SCENARIOS: dict[str, tuple[str, dict[str, Any], str, str, dict[str, Any]]] = {
    "a_unfamiliar_job_waits_and_loop": (GOAL_A, {"job_type": "generic", "objective": GOAL_A}, "pm", "", PLAN_A),
    "b_missing_capability": (GOAL_B_GAP, {"job_type": "generic", "objective": GOAL_B_GAP}, "pm", "", PLAN_B_GAP),
    "b_unauthorized_effect": (GOAL_B_UNAUTH, {"job_type": "generic", "objective": GOAL_B_UNAUTH}, "auditor", "", PLAN_B_UNAUTH),
    "c_contradiction_guarded": (GOAL_C, {"job_type": "generic", "objective": GOAL_C}, "pm", "", plan_c(True)),
    "c_contradiction_unguarded": (GOAL_C_UNGUARDED, {"job_type": "generic", "objective": GOAL_C_UNGUARDED}, "pm", "", plan_c(False)),
    "d_deadline_v1": (GOAL_D, SPEC_D, "pm", "", plan_d("2026-12-20")),
    "d_deadline_v2": (GOAL_D, {**SPEC_D, **PATCH_D}, "pm", EVIDENCE_D, plan_d("2027-01-10")),
    "m_missing_info": (GOAL_M, SPEC_M, "pm", "", PLAN_M),
}
