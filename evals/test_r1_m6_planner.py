"""Issue #31 planner defects (items 6, 10, 11). No live LLM / CLI call: replay fixtures only, provider keys cleared.

  6  a recipient quoted in the goal but absent from the ERP directory is rejected at validation (V7) and opens the
     capability-gap / MISSING_DATA ticket, with 0 nodes and 0 ledger rows (real ERP subprocess, real engine);
  10 the deterministic classifier handles negation and ordinary purchase / submittal phrasings;
  11 a missing `claude` / `codex` binary is surfaced by default planning instead of being swallowed.

Fixtures for item 6 are HAND-AUTHORED in replay format (like fixtures/llm_replay/catalog_planner/*): regenerate with
`uv run --all-packages python evals/test_r1_m6_planner.py --write`.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
from amber_harness.llm import structured_llm_from_env
from amber_harness.mcp_pool import McpEndpoint
from amber_harness.planner.catalog_planner import compose_plan
from amber_harness.planner.goals import classify_job_type, parse_goal
from amber_harness.planner.plan_validator import validate_recipients_in_directory
from amber_specialist_common.llm import MODEL, LlmUnavailable, ReplayCache

sys.path.insert(0, str(Path(__file__).resolve().parent))
from r1_catalog_planner_fixtures import DIR, N, _vendors, key_for  # noqa: E402
from test_r1_catalog_planner import DEAD_ERP, World, db_rows, flag_on, replay_env  # noqa: E402,F401

pytestmark = pytest.mark.anyio

GOAL_UNKNOWN_VENDOR = "Email vendor V-Z to ask when the switchgear submittal review will be complete."
GOAL_UNKNOWN_ADDRESS = "Email vendor V-A at nobody@unknown-supplier.example to ask when the switchgear submittal review will be complete."


def _email_plan(vendor: str, why: str) -> dict:
    return {"outcome": "PLAN", "reason": why, "missing_capabilities": [], "nodes": [
        _vendors(),
        N("approve", "hitl.approval", {"title": f"Approve email to vendor {vendor}", "question": "Send the status request?"}, ["directory"]),
        N("send", "effect.email", {"directory": "directory", "vendor_ids": [vendor], "subject": "Switchgear submittal review status",
                                   "body_text": "When will the switchgear submittal review be complete?"}, ["approve"]),
        N("done", "complete.check", {}, ["send"])]}


SCENARIOS = {
    "unknown_vendor": (GOAL_UNKNOWN_VENDOR, _email_plan("V-Z", "A syntactically valid plan to a vendor the goal names.")),
    "unknown_address": (GOAL_UNKNOWN_ADDRESS, _email_plan("V-A", "A valid plan; the goal also quotes an address.")),
}


def write() -> None:
    cache = ReplayCache(DIR)
    for name, (goal, response) in SCENARIOS.items():
        k = key_for(goal)
        cache.put(k, {"key": k, "model": MODEL, "response": response, "scenario": name, "usage": {},
                      "source": "hand-authored in replay format; not a live model recording"})
        print(f"{name}: {k[:12]}")


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_item6_replay_fixtures_are_current(name):
    goal, response = SCENARIOS[name]
    path = DIR / f"{key_for(goal)}.json"
    assert path.is_file(), "run `uv run --all-packages python evals/test_r1_m6_planner.py --write`"
    assert json.loads(path.read_text())["response"] == response


# ------------------------------------------------------------------------------------------ item 6
@pytest.mark.e2e
@pytest.mark.parametrize("goal, needle", [(GOAL_UNKNOWN_VENDOR, "'V-Z' is not in the ERP vendor directory"),
                                          (GOAL_UNKNOWN_ADDRESS, "nobody@unknown-supplier.example")])
async def test_item6_recipient_absent_from_directory_opens_a_gap_ticket_and_writes_nothing(tmp_path, replay_env, goal, needle):
    from mcp import Client
    flag_on(replay_env)
    with ExitStack() as cleanup:
        w = World(tmp_path, cleanup)
        await w.rig.engine.start()
        async with Client(w.rig.server) as c:
            res = await w.rig.create(c, goal)
            st = await w.rig.state(c, res["job_id"])
        await w.rig.engine.close()
        assert w.rig.counts(res["job_id"]) == {"nodes": 0, "ledger": 0, "receipts": 0}  # 0 ledger rows, nothing planned
        assert db_rows(tmp_path / "mail.db", "SELECT COUNT(*) FROM mail_messages") == [(0,)]
        [t] = st["open_hitl"]
        assert t["title"].startswith("Capability gap") and "rejected" in t["question"] and "V7" in t["question"]
        assert needle in t["question"], t["question"]
        [(trigger,)] = db_rows(w.rig.db, "SELECT trigger_type FROM hitl_requests WHERE hitl_id=?", t["hitl_id"])
        assert trigger == "MISSING_DATA"


async def test_item6_unreadable_directory_fails_closed(replay_env):
    flag_on(replay_env)
    res = await compose_plan(GOAL_UNKNOWN_VENDOR, {"job_type": "generic"}, structured_llm_from_env(),
                             available_servers={"mcp-erp"}, endpoints=DEAD_ERP)
    assert res.plan is None and res.outcome == "rejected" and any(e.startswith("V7 the recipient directory") for e in res.errors)


def test_item6_directory_rules():
    plan = {"nodes": [{"id": "s", "type": "effect.email", "params": {"vendor_ids": ["V-A", "V-B"], "party_roles": ["Owner"]}}]}
    vendors = [{"vendor_id": "V-A", "prequalified": True, "status": "ACTIVE", "rfq_email": "a@v.example"},
               {"vendor_id": "V-B", "prequalified": False, "status": "ACTIVE", "rfq_email": "b@v.example"}]
    parties = [{"role": "Architect", "email": "arch@p.example"}]
    errs = validate_recipients_in_directory(plan, goal_text="mail V-A, V-B, the Owner and arch@p.example and x@y.example",
                                            goal_spec={}, vendors=vendors, parties=parties)
    assert any("'V-B' is not an ACTIVE prequalified" in e for e in errs)
    assert any("role 'Owner' has no address" in e for e in errs)
    assert any("'x@y.example'" in e for e in errs) and not any("arch@p.example" in e or "'V-A'" in e for e in errs)
    assert validate_recipients_in_directory({"nodes": []}, goal_text="x@y.example", goal_spec={}, vendors=[], parties=[]) == []


# ------------------------------------------------------------------------------------------ item 10
@pytest.mark.parametrize("text, want", [
    ("Do not procure this package", "generic"),
    ("Don't buy the generator package yet", "generic"),
    ("There is no need to order the chiller package within budget $400,000", "generic"),
    ("Please hold off on purchasing the lighting package", "generic"),
    ("Do not chase the late submittals", "generic"),
    ("Chase the overdue submittals; do not procure anything", "chase_late_submittals"),
    ("We need to buy the switchgear package by 2027-03-01", "procure_package"),
    ("Purchase the switchgear by 2027-03-01", "procure_package"),
    ("Send out RFQs for the roofing package", "procure_package"),
    ("Can you place an order for the cable tray package by 2027-04-01?", "procure_package"),
    ("Procure the elevator package, budget capped at $1,100,000", "procure_package"),
    ("Nudge the vendors on outstanding switchgear submittals", "chase_late_submittals"),
    ("Remind the vendor about the pending switchgear submittal", "chase_late_submittals"),
    ("Which submittals haven't been returned by the reviewers?", "chase_late_submittals"),
    ("What is the order of magnitude of the switchgear package cost?", "generic"),
    ("Summarise the purchase order history for the chiller vendor", "generic"),
    ("Write a haiku about submittals", "generic"),
])
def test_item10_classifier_phrasings(text, want):
    assert classify_job_type(text) == want, text


# ------------------------------------------------------------------------------------------ item 11
async def test_item11_missing_cli_binary_is_surfaced_not_swallowed(monkeypatch, tmp_path):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AMBER_LLM_RECORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_LLM_PROVIDERS", "claude_code")
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path / "empty"))  # no cached answer to short-circuit the lookup
    import amber_specialist_common.cli_providers as cp
    monkeypatch.setattr(cp.shutil, "which", lambda name: None)  # never spawns a CLI: the lookup finds nothing
    with pytest.raises(LlmUnavailable, match="'claude' CLI not found on PATH"):
        await parse_goal("Procure the switchgear package", {}, {}, structured_llm_from_env())
    # the catalog-planner path reports the same condition as a planner_unavailable outcome (the gap-ticket text)
    res = await compose_plan("anything", {"job_type": "generic"}, structured_llm_from_env())
    assert res.outcome == "planner_unavailable" and "CLI not found on PATH" in res.detail


async def test_item11_other_llm_unavailability_still_degrades_to_local_classification(monkeypatch, tmp_path):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AMBER_LLM_RECORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_LLM_PROVIDERS", "anthropic")
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path / "empty"))  # replay miss, no key
    goal, usage = await parse_goal("Procure the switchgear package", {}, {}, structured_llm_from_env())
    assert goal["job_type"] == "procure_package" and usage is None


if __name__ == "__main__":
    if "--write" in sys.argv:
        write()
    else:
        sys.exit(asyncio.run(asyncio.sleep(0)) or "usage: --write")
