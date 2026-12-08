"""The plain-English Activity story (``amberd.activity_story``): phase mapping, outcomes, and the one-sentence headline.

The fixture is a payload recorded from the real demo (``GET /api/activity`` of ``scripts/demo.py``): a procurement job parked on
the award decision and a finished submittal chase. The mapping is checked against the node ids the real templates define
(``config/templates/*.yaml``), so a template change that adds a node without a phase fails here.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
import yaml
from amberd.activity_story import DONE_SUMMARY, PHASE_PLANS, build_story

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = json.loads((ROOT / "evals/fixtures/activity_demo_payload.json").read_text())["jobs"]
VENDORS = {"V-A": "Northline Electrical Supply (SYNTHETIC)", "V-B": "Tarnhollow Power Systems (SYNTHETIC)",
           "V-C": "Cobalt Switchgear Co. (SYNTHETIC)", "V-D": "Ridgeway Electric Mfg. (SYNTHETIC)"}
FACTS = {"vendors": VENDORS, "need_date": "Dec 1, 2027", "scope_items": 5,
         "recommended": {"vendor_id": "V-C", "total_usd": 1329000}, "verdicts": {}}
NOISE = re.compile(r"\bms\b|mcp|tool call|step id|\bnode\b|\bV-[A-Z]\b|sha256|span", re.I)


def job(job_type: str) -> dict:
    return copy.deepcopy(next(j for j in PAYLOAD if j["job_type"] == job_type))


def test_every_template_node_has_a_phase_and_every_phase_is_used():
    for path in (ROOT / "config/templates").glob("*.yaml"):
        t = yaml.safe_load(path.read_text())
        keys = {str(n["id"]).split(":")[0] for n in t["nodes"]}
        plan = PHASE_PLANS[t["job_type"]]
        mapped = {k for p in plan for k in p.keys}
        assert keys <= mapped, f"{t['job_type']}: nodes with no phase: {sorted(keys - mapped)}"
        assert mapped <= keys, f"{t['job_type']}: phases name nodes the template lacks: {sorted(mapped - keys)}"
        assert 3 <= len(plan) <= 7 and t["job_type"] in DONE_SUMMARY


def test_procurement_waiting_on_the_award_reads_as_five_of_six_phases():
    story = build_story(job("procure_package"), FACTS)
    assert [(p["label"], p["status"]) for p in story["phases"]] == [
        ("Gather project info", "done"), ("Find vendors & send RFQs", "done"), ("Collect quotes", "done"),
        ("Compare & check specs", "done"), ("Your approval", "current"), ("Draft the PO", "upcoming")]
    assert [p["id"] for p in story["phases"] if p["focus"]] == ["approval"]
    assert story["phases"][4]["needs_you"] is True
    head = story["headline"]
    assert head["kind"] == "needs_you" and head["text"] == "Waiting on you: approve the award to Cobalt Switchgear Co. (SYNTHETIC)."
    assert story["needs_you"]["hitl_id"].startswith("hitl_")


def test_outcomes_are_sentences_with_real_counts_and_names_and_no_engineering_words():
    story = build_story(job("procure_package"), FACTS)
    said = {p["id"]: [o["text"] for o in p["outcomes"]] for p in story["phases"]}
    assert "Found 4 qualified vendors" in said["vendors"] and "Sent quote requests to all 4 vendors" in said["vendors"]
    assert "Received quotes from all 4 vendors" in said["quotes"]
    assert any(t.startswith("Read 4 quotes") for t in said["compare"]) and "Recommended Cobalt Switchgear Co. (SYNTHETIC) at $1,329,000" in said["compare"]
    assert "Confirmed the delivery deadline: Dec 1, 2027" in said["gather"]
    assert said["approval"] == [] and said["po"] == []  # nothing yet: the page shows the headline, not a made-up line
    for p in story["phases"]:
        for o in p["outcomes"]:
            assert not NOISE.search(o["text"] + " " + (o["detail"] or "")), o
    assert "Northline Electrical Supply" in next(o["detail"] for o in story["phases"][1]["outcomes"] if o["text"].startswith("Found"))


def test_a_finished_submittal_chase_gets_seven_done_phases_and_a_done_headline():
    done = job("chase_late_submittals")
    story = build_story(done, {"vendors": {}, "need_date": None, "scope_items": None, "recommended": None, "verdicts": {}})
    assert len(story["phases"]) == 7 and {p["status"] for p in story["phases"]} == {"done"}
    assert story["headline"]["kind"] == "done" and story["headline"]["text"] == "Done: follow-ups sent and the log updated."
    assert story["summary"] == "follow-ups sent" and not any(p["focus"] for p in story["phases"][:0])
    sent = [o["text"] for p in story["phases"] if p["id"] == "chase" for o in p["outcomes"]]
    assert sent and sent[0].startswith("Sent ") and "follow-up" in sent[0]


def test_stopped_by_you_keeps_what_was_done_and_marks_where_it_stopped():
    j = job("procure_package")
    j["status"], j["killable"], j["ended_at"] = "CANCELLED", False, "2026-12-06T17:16:00.000Z"
    j["cancellation"] = {"killed_by": "user", "reason": "Wrong supplier list", "at": "2026-12-06T17:16:00.000Z", "interrupted": []}
    for s in j["steps"]:
        if s["status"] in ("waiting", "pending"):
            s["status"] = "cancelled"
    story = build_story(j, FACTS)
    assert story["headline"] == {"kind": "stopped", "text": "Stopped by you", "at": "2026-12-06T17:16:00.000Z", "reason": "Wrong supplier list"}
    assert story["needs_you"] is None
    assert [p["status"] for p in story["phases"]] == ["done", "done", "done", "done", "stopped", "upcoming"]  # the award was open when it was stopped


def test_running_step_reads_as_a_sentence_about_that_step():
    j = job("procure_package")
    j["status"] = "RUNNING"
    for s in j["steps"]:
        if s["id"] == "node:hitl_award":
            s["status"], s["children"] = "pending", []
        if s["id"] == "node:spec":
            s["status"], s["started_at"], s["ended_at"] = "running", "2026-12-06T17:15:42.000Z", None
    j["current"] = {"step_id": "node:spec", "kind": "node", "label": "Read specification", "status": "running", "started_at": None,
                    "detail": None, "path": [], "running": 1, "waiting": 0}
    story = build_story(j, FACTS)
    assert story["headline"] == {"kind": "running", "text": "Tern is reading the specification.", "at": None}
    assert story["phases"][0]["status"] == "current" and story["phases"][0]["focus"] is True


def test_unknown_job_type_is_split_at_approvals():
    def node(nid, status, node_type="derive"):
        return {"id": f"node:{nid}", "kind": "node", "label": nid.title(), "status": status, "started_at": None, "ended_at": None,
                "duration_ms": None, "detail": None, "children": [], "meta": {"node_id": nid, "node_type": node_type}}
    j = {"job_type": "brand_new", "status": "RUNNING", "title": "t", "steps": [
        node("fetch", "done"), node("sort", "done"), node("gate", "waiting", "hitl.approval"), node("final", "pending")],
        "cancellation": None, "current": None}
    story = build_story(j, {"vendors": {}, "need_date": None, "scope_items": None, "recommended": None, "verdicts": {}})
    assert [(p["label"], p["status"]) for p in story["phases"]] == [
        ("Get started", "done"), ("Your approval", "current"), ("Wrap up", "upcoming")]
    assert story["headline"]["kind"] == "waiting" and story["summary"] == "finished"


def test_a_template_node_the_plan_does_not_name_joins_the_step_before_it():
    j = job("procure_package")
    extra = copy.deepcopy(next(s for s in j["steps"] if s["id"] == "node:level_bids"))
    extra["id"], extra["meta"]["node_id"] = "node:new_check", "new_check"
    j["steps"].insert(j["steps"].index(next(s for s in j["steps"] if s["id"] == "node:level_bids")) + 1, extra)
    story = build_story(j, FACTS)
    compare = next(p for p in story["phases"] if p["id"] == "compare")
    assert compare["total"] == 1 + 4 + 4 + 1 + 1  # quote x4, schedule_risk x4, level_bids, recommend, and the new node
    assert any(o["text"].startswith("Completed: ") for o in compare["outcomes"])


@pytest.mark.parametrize("status,kind", [("FAILED", "failed"), ("BUDGET_EXCEEDED", "paused")])
def test_failed_and_paused_jobs_say_so(status, kind):
    j = job("procure_package")
    j["status"] = status
    assert build_story(j, FACTS)["headline"]["kind"] == kind
