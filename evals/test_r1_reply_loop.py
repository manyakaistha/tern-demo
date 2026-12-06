"""R1-Stretch (issue #27 part A): the submittal reply loop, end to end through amberd and real MCP subprocesses.

A scripted vendor reply to a chaser is correlated by In-Reply-To (no job id given), read deterministically with
citations, turned into ``update_submittal`` effects that need their own approval and single-use receipts, and applied
to the ERP ``submittals`` row through the ledger. Assertions are on the ERP rows, receipt rows, ledger rows and mail
rows, never on mocks. The pure reader is also tested on its own for the ways a reply can be unreadable or wrong.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import ExitStack
from datetime import date
from pathlib import Path

import pytest
from amber_harness.submittal_replies import correlate, extract_reply, outcome, plan_change
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ServerProc, call, rows  # noqa: E402
from test_job2_late_submittals_e2e import AMBERD, GOAL, Job2World, mail_rows, start_job  # noqa: E402
from test_wave2_procurement_e2e import approve, artifact, ticket, until_state  # noqa: E402

AS_OF = "2027-03-01"
COMMITTED = "2027-03-20"
RECEIVED = "2027-03-02T14:05:00Z"


# ------------------------------------------------------------------------------------------ the pure reader
IDS = ["26 23 00-001", "26 23 00-002", "26 23 00-003"]


def read(body: str) -> dict[str, dict]:
    return {f["submittal_id"]: f for f in extract_reply(body, submittal_ids=IDS, reply_message_id="<r1@v-a.example>")}


def test_reader_extracts_status_and_committed_date_with_exact_citation_spans():
    body = ("Hi team,\n26 23 00-001 has been submitted today.\n26 23 00-002 will be submitted by 2027-03-20.\n"
            "Thanks, V-A")
    got = read(body)
    assert (got[IDS[0]]["kind"], got[IDS[0]]["committed_date"]) == ("SUBMITTED", None)
    assert (got[IDS[1]]["kind"], got[IDS[1]]["committed_date"]) == ("COMMITTED_DATE", "2027-03-20")
    assert got[IDS[2]]["kind"] == "UNCLEAR" and got[IDS[2]]["citation"] is None  # never guessed
    for i in IDS[:2]:
        a, b = got[i]["citation"]["span"]
        assert body[a:b].strip() == got[i]["citation"]["quote"] and i in got[i]["citation"]["quote"]


@pytest.mark.parametrize("text,kind,cdate", [
    ("Everything is being done. We expect to submit 26 23 00-001 around Mar 5, 2027.", "COMMITTED_DATE", "2027-03-05"),
    ("26 23 00-001 has not been submitted yet.", "UNCLEAR", None),  # negated
    ("26 23 00-001 will be uploaded next week.", "UNCLEAR", None),  # no calendar date, not done
    ("We will submit 26 23 00-001 by 2027-02-30.", "UNCLEAR", None),  # impossible date is not a date
])
def test_reader_rejects_negated_undated_and_impossible_statements(text, kind, cdate):
    f = read(text)[IDS[0]]
    assert (f["kind"], f["committed_date"]) == (kind, cdate)


def test_reader_conflicting_statements_about_one_item_are_unclear_not_picked():
    f = read("26 23 00-001 has been submitted.\n26 23 00-001 will be submitted by 2027-03-20.")[IDS[0]]
    assert f["kind"] == "UNCLEAR"


def test_reader_only_ever_addresses_the_ids_the_chaser_listed():
    got = extract_reply("26 23 00-099 has been submitted.", submittal_ids=IDS, reply_message_id="<x>")
    assert [f["submittal_id"] for f in got] == IDS and {f["kind"] for f in got} == {"UNCLEAR"}


def test_correlation_needs_the_chaser_message_id_and_a_recipient_as_sender():
    chasers = {"<c1@amber>": {"to_addrs": ["Rfq@V-A.example"], "party": "V-A"}}
    ok, why = correlate({"in_reply_to": "<c1@amber>", "from_addr": "rfq@v-a.example"}, chasers)
    assert ok is chasers["<c1@amber>"] and why == "OK"
    assert correlate({"thread_id": "<c1@amber>", "from_addr": "rfq@v-a.example"}, chasers)[1] == "OK"
    assert correlate({"in_reply_to": "<other>", "from_addr": "rfq@v-a.example"}, chasers) == (None, "NO_CHASER_MATCH")
    assert correlate({"in_reply_to": "<c1@amber>", "from_addr": "mallory@evil.example"}, chasers) == (
        None, "SENDER_NOT_A_CHASER_RECIPIENT")


def test_correlation_follows_the_references_chain_to_a_chaser_id_sent_by_us():
    chasers = {"<c1@amber>": {"to_addrs": ["rfq@v-a.example"], "party": "V-A"}}
    frm = "rfq@v-a.example"
    first = {"in_reply_to": "<mid2@v>", "references": ["<c1@amber>", "<mid1@v>", "<mid2@v>"], "thread_id": "<root@v>", "from_addr": frm}
    middle = {"in_reply_to": "<mid2@v>", "references": ["<root@v>", "<c1@amber>", "<mid2@v>"], "from_addr": frm}
    header = {"in_reply_to": "<mid2@v>", "references": "<root@v> <c1@amber>\n <mid2@v>", "from_addr": frm}
    for r in (first, middle, header):
        assert correlate(r, chasers) == (chasers["<c1@amber>"], "OK")
    assert correlate({**first, "from_addr": "mallory@evil.example"}, chasers) == (None, "SENDER_NOT_A_CHASER_RECIPIENT")
    assert correlate({"in_reply_to": "<mid2@v>", "references": ["<root@v>", "<x@other>"], "from_addr": frm}, chasers) == (
        None, "NO_CHASER_MATCH")


def test_outcomes_and_changes_follow_the_exposure():
    base = {"submittal_id": "S", "kind": "COMMITTED_DATE", "committed_date": "2027-03-20", "citation": {"quote": "q"},
            "received_at": RECEIVED}
    assert outcome({**base, "exposure": {"status": "ABSORBED"}}, as_of=AS_OF) == "RECOVERED"
    assert outcome({**base, "exposure": {"status": "UNMAPPED"}}, as_of=AS_OF) == "RECOVERED"
    assert outcome({**base, "exposure": {"status": "EXPOSED"}}, as_of=AS_OF) == "ESCALATED"
    assert outcome({**base, "committed_date": "2027-02-01"}, as_of=AS_OF) == "STALE"
    assert plan_change({**base, "committed_date": "2027-02-01"}, as_of=AS_OF) is None  # a stale date never edits the log
    assert plan_change({**base, "kind": "UNCLEAR", "committed_date": None}, as_of=AS_OF) is None
    sub = plan_change({**base, "kind": "SUBMITTED", "committed_date": None}, as_of=AS_OF)
    assert sub["patch"] == {"status": "SUBMITTED", "last_activity_at": RECEIVED} and sub["outcome"] == "CLOSED"
    assert plan_change(base, as_of=AS_OF)["patch"] == {"last_activity_at": RECEIVED}


# --------------------------------------------------------------------------------------------- the end to end
class ReplyWorld(Job2World):
    def start_servers(self):
        super().start_servers()
        self.urls["mcp-schedule-risk"] = self.start(ServerProc("mcp_schedule_risk", self.path, ["--blob-dir", str(self.blobs)]))


async def node_done(world, job, node, *, timeout_s=40.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not rows(world.harness, "SELECT 1 FROM dag_nodes WHERE job_id=? AND node_id=? AND status='SUCCEEDED'", job, node):
        assert asyncio.get_running_loop().time() < deadline, rows(
            world.harness, "SELECT node_id,status,last_error FROM dag_nodes WHERE job_id=?", job)
        await asyncio.sleep(0.1)


async def submit_window(c, job, *, await_replies):
    body = json.dumps({"as_of_date": AS_OF, "overdue_days": 7, "await_replies": await_replies, "run": job}).encode()
    return (await call(c, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "document_uploaded", "dedupe_key": f"window:{job}:{await_replies}",
        "payload": {"kind": "submittal_context",
                    "artifacts": [artifact("submittal_context", body, "SOURCE_EMAIL", "application/json")]}}))["result"]


def erp_log(world):
    return rows(world.erp, "SELECT submittal_id,status,ball_in_court,last_activity_at FROM submittals ORDER BY submittal_id")


def erp_ledger(world):
    return rows(world.harness, "SELECT action,mode,status,external_ref FROM idempotency_ledger WHERE connector='erp'"
                               " ORDER BY external_ref")


@pytest.mark.e2e
@pytest.mark.anyio
async def test_a_vendor_reply_updates_the_erp_row_only_after_approval_closes_the_item_and_a_rerun_does_not_rechase(tmp_path):
    with ExitStack() as cleanup:
        world = ReplyWorld(tmp_path, cleanup)
        world.start_servers()
        amberd = world.start_amberd()
        async with Client(amberd) as c, Client(world.urls["mcp-erp"]) as erp, Client(world.urls["mcp-schedule"]) as sched, \
                Client(world.urls["mcp-schedule-risk"]) as risk:
            va = next(v for v in (await call(erp, "mcp-erp", "list_vendors", {"prequalified_only": True}))["result"]["vendors"]
                      if v["vendor_id"] == "V-A")
            job = (await start_job(c, request_id="r1-reply-loop-1", overrides={**GOAL}))["job_id"]
            await submit_window(c, job, await_replies=True)
            t = await ticket(c, world, job, "Approve 5 submittal follow-up")
            await approve(c, t)
            await node_done(world, job, "chase")

            chase = world.node_output(job, "chase")
            va_chaser = next(s for s in chase["sent"] if s["party"] == "V-A")
            assert len(va_chaser["submittal_ids"]) == 3
            a, b, silent = va_chaser["submittal_ids"]
            spec = {r[0]: r[1:] for r in rows(world.erp, "SELECT submittal_id,spec_section,due_date FROM submittals")}
            assert all(spec[i][0] == "26 23 00" for i in (a, b))  # gating spec section: schedule exposure is computable
            before = erp_log(world)
            chasers_before = len(mail_rows(world))
            assert chasers_before == 5 and erp_ledger(world) == []

            body = (f"Hello,\n{a} has been submitted today.\n{b} will be submitted by {COMMITTED}.\n"
                    f"No update on the rest yet.\nRegards, V-A")
            reply = {"kind": "submittal_reply", "in_reply_to": va_chaser["message_id"], "from_addr": va["rfq_email"], "message_id": "<reply-1@v-a.example>",
                     "received_at": RECEIVED, "body_text": body}
            # no job_id: the chaser's Message-ID routes the reply to this job
            routed = (await call(c, AMBERD, "submit_external_event", {
                "event_kind": "vendor_email", "dedupe_key": "reply:<reply-1@v-a.example>", "payload": reply}))["result"]
            assert routed["job_id"] == job and routed["accepted"]
            t2 = await ticket(c, world, job, "Approve 2 submittal log update")

            # ---- without approval: no ERP write, no ledger row, no receipt for the update effects
            assert erp_log(world) == before and erp_ledger(world) == []
            [(diff,)] = rows(world.harness, "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", t2["hitl_id"])
            packet = json.loads(diff)
            assert [(e["connector"], e["action"], e["mode"], e["args"]["submittal_id"]) for e in packet["effects"]] == [
                ("erp", "update_submittal", "COMMIT", a), ("erp", "update_submittal", "COMMIT", b)]
            by_id = {e["args"]["submittal_id"]: e for e in packet["effects"]}
            assert by_id[a]["args"]["patch"] == {"status": "SUBMITTED", "last_activity_at": RECEIVED}
            assert by_id[b]["args"]["patch"] == {"last_activity_at": RECEIVED} and by_id[b]["committed_date"] == COMMITTED
            findings = {f["submittal_id"]: f for f in packet["findings"]}
            assert findings[silent]["kind"] == "UNCLEAR" and findings[silent]["outcome"] == "ESCALATED"
            assert rows(world.harness, "SELECT COUNT(*) FROM dispatch_receipts WHERE effect_node_id='log_update'") == [(0,)]

            # ---- citations are exact spans of the reply text
            for f in (findings[a], findings[b]):
                lo, hi = f["citation"]["span"]
                assert body[lo:hi].strip() == f["citation"]["quote"] and f["citation"]["message_id"] == "<reply-1@v-a.example>"
            assert findings[a]["citation"]["quote"] == f"{a} has been submitted today"

            # ---- schedule exposure comes from critical_path / impact_on_successors, cross-checked with a direct call
            ex = findings[b]["exposure"]
            ref = (await call(sched, "mcp-schedule", "get_schedule", {}))["result"]["schedule_ref"]
            cp = (await call(risk, "mcp-schedule-risk", "critical_path", {"schedule_ref": ref}))["result"]
            task = next(x for x in cp["tasks"] if x["task_code"] == ex["task_code"])
            slip = (date.fromisoformat(COMMITTED) - date.fromisoformat(spec[b][1])).days
            assert ex["slip_days"] == slip and slip > 0 and ex["status"] in ("EXPOSED", "ABSORBED")
            new_finish = (date.fromisoformat(task["early_finish"]) + (date.fromisoformat(COMMITTED) - date.fromisoformat(spec[b][1]))).isoformat()
            imp = (await call(risk, "mcp-schedule-risk", "impact_on_successors", {
                "schedule_ref": ref, "task_code": ex["task_code"], "new_finish_date": new_finish}))["result"]
            assert ex["project_finish_delta_days"] == imp["project_finish_delta_days"] and ex["impacted"] == imp["impacted"]
            assert ex["critical_path"] == cp["critical_path"] and findings[a]["exposure"]["status"] == "NONE"

            # ---- approve: the ERP rows change, receipts are consumed, the ledger holds the effects
            await approve(c, t2)
            await until_state(c, job, lambda s: s["status"] == "SUCCEEDED", world=world)
            after = {r[0]: r for r in erp_log(world)}
            old = {r[0]: r for r in before}
            assert after[a][1] == "SUBMITTED" and after[a][3] == RECEIVED and after[a][2] == old[a][2]
            assert after[b][1] == old[b][1] and after[b][3] == RECEIVED  # a committed date stamps activity, status unchanged
            assert after[silent] == old[silent]  # the unreadable item is escalated, never written
            assert {k: v for k, v in after.items() if k not in (a, b)} == {k: v for k, v in old.items() if k not in (a, b)}
            assert erp_ledger(world) == [("update_submittal", "COMMIT", "COMMITTED", a),
                                         ("update_submittal", "COMMIT", "COMMITTED", b)]
            assert rows(world.harness, "SELECT r.status, l.status, l.action FROM dispatch_receipts r JOIN idempotency_ledger l"
                                       " ON l.idem_key=r.consumed_idem_key AND l.request_hash=r.request_hash"
                                       " WHERE r.effect_node_id='log_update' ORDER BY l.external_ref") == [
                ("CONSUMED", "COMMITTED", "update_submittal")] * 2
            report = world.node_output(job, "reply_report")
            items = {i["submittal_id"]: i for i in report["items"]}
            assert items[a]["outcome"] == "CLOSED" and items[a]["log_updated"]
            assert items[b]["outcome"] == ("ESCALATED" if ex["status"] == "EXPOSED" else "RECOVERED") and items[b]["log_updated"]
            assert items[silent]["outcome"] == "ESCALATED" and not items[silent]["log_updated"]
            assert report["needs_human"] == sorted({silent} | ({b} if ex["status"] == "EXPOSED" else set()))
            assert report["rejected_replies"] == []
            assert report["items"][0]["citation"]["quote"]
            assert len(mail_rows(world)) == chasers_before  # replies never trigger more mail

            # ---- rerun: a new job over the same log never chases the items the reply closed
            n_a = n_b = 0
            job2 = (await start_job(c, request_id="r1-reply-loop-2", overrides={**GOAL}))["job_id"]
            await submit_window(c, job2, await_replies=False)
            await approve(c, await ticket(c, world, job2, "Approve 5 submittal follow-up"))
            await until_state(c, job2, lambda s: s["status"] == "SUCCEEDED", world=world)
            late2 = world.node_output(job2, "late")
            assert late2["suppressed_closed"] == sorted([a, b]) and late2["late_count"] == 9 - 2
            bodies = [m[3] for m in mail_rows(world)]
            n_a, n_b = (sum(x in body for body in bodies) for x in (a, b))
            assert (n_a, n_b) == (1, 1)  # the logical chaser count for each closed item is unchanged (first chase only)
            assert sum(silent in body for body in bodies) == 2  # the escalated, unwritten item is still chased
            assert erp_ledger(world) == [("update_submittal", "COMMIT", "COMMITTED", a),
                                         ("update_submittal", "COMMIT", "COMMITTED", b)]  # the rerun wrote nothing
            reply_state = world.node_output(job2, "reply_report")
            assert reply_state["status"] == "NOT_REQUESTED" and reply_state["items"] == []


@pytest.mark.e2e
@pytest.mark.anyio
async def test_rejecting_the_log_update_leaves_the_erp_untouched_and_a_stranger_reply_is_not_believed(tmp_path):
    with ExitStack() as cleanup:
        world = ReplyWorld(tmp_path, cleanup)
        world.start_servers()
        amberd = world.start_amberd()
        async with Client(amberd) as c, Client(world.urls["mcp-erp"]) as erp:
            va = next(v for v in (await call(erp, "mcp-erp", "list_vendors", {"prequalified_only": True}))["result"]["vendors"]
                      if v["vendor_id"] == "V-A")
            job = (await start_job(c, request_id="r1-reply-loop-3", overrides={**GOAL}))["job_id"]
            await submit_window(c, job, await_replies=True)
            await approve(c, await ticket(c, world, job, "Approve 5 submittal follow-up"))
            await node_done(world, job, "chase")
            va_chaser = next(s for s in world.node_output(job, "chase")["sent"] if s["party"] == "V-A")
            before = erp_log(world)
            first = va_chaser["submittal_ids"][0]
            await call(c, AMBERD, "submit_external_event", {
                "event_kind": "vendor_email", "dedupe_key": "reply:evil", "payload": {"kind": "submittal_reply",
                    "in_reply_to": va_chaser["message_id"], "from_addr": "mallory@evil.example", "message_id": "<evil@x>",
                    "received_at": RECEIVED, "body_text": f"{first} has been submitted."}})
            await until_state(c, job, lambda s: s["status"] == "SUCCEEDED", world=world)
            assert world.node_output(job, "replies")["rejected"] == [
                {"message_id": "<evil@x>", "reason": "SENDER_NOT_A_CHASER_RECIPIENT"}]
            assert erp_log(world) == before and erp_ledger(world) == []
            assert not rows(world.harness, "SELECT 1 FROM hitl_requests WHERE title LIKE 'Approve % submittal log update%'")

            # a second job: a real reply, but the approver rejects the update -> 0 ERP writes
            job2 = (await start_job(c, request_id="r1-reply-loop-4", overrides={**GOAL}))["job_id"]
            await submit_window(c, job2, await_replies=True)
            await approve(c, await ticket(c, world, job2, "Approve 5 submittal follow-up"))
            await node_done(world, job2, "chase")
            chaser2 = next(s for s in world.node_output(job2, "chase")["sent"] if s["party"] == "V-A")
            await call(c, AMBERD, "submit_external_event", {
                "event_kind": "vendor_email", "dedupe_key": "reply:ok2", "payload": {"kind": "submittal_reply",
                    "in_reply_to": chaser2["message_id"], "from_addr": va["rfq_email"], "message_id": "<ok2@v-a.example>",
                    "received_at": RECEIVED, "body_text": f"{chaser2['submittal_ids'][0]} has been submitted today."}})
            t = await ticket(c, world, job2, "Approve 1 submittal log update")
            await call(c, AMBERD, "resolve_hitl_approval", {
                "hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"], "decision": "reject",
                "resolved_by": "script:alpha-reviewer"})
            await until_state(c, job2, lambda s: s["status"] == "FAILED", world=world)
            assert erp_log(world) == before and erp_ledger(world) == []
            assert rows(world.harness, "SELECT COUNT(*) FROM dispatch_receipts WHERE effect_node_id='log_update'") == [(0,)]
