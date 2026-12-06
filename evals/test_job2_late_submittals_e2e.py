"""Job Type #2 ("chase every submittal more than a week late") through amberd and real MCP subprocesses.

Real HTTP everywhere: amberd, mcp-erp (seeded submittal log), mcp-schedule and mcp-email are separate processes.
The expected selection is stated here from the seeded log's own rule (open, due before as-of minus 7 days) and is
never read by runtime code. Replay safety is proven with a real SIGKILL between the send and the ledger commit.
"""
from __future__ import annotations

import json
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
import yaml
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, link_or_copy, ServerProc, call, rows  # noqa: E402
from test_wave2_procurement_e2e import AMBERD, World, approve, artifact, ticket, until_state  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]

AS_OF = "2027-03-01"
GOAL = {"job_type": "chase_late_submittals", "objective": "Chase every submittal more than a week late",
        "package_id": "SWG-480V-DC02", "spec_section": "26 23 00"}
# Seeded log: 40 rows; 9 open and >7 days late across 5 next-action parties (boundary decoys excluded).
EXPECTED_COUNTS = {"ARCHITECT": 2, "ENGINEER": 1, "GC": 2, "OWNER": 1, "V-A": 3}
EXPECTED_PARTIES = sorted(EXPECTED_COUNTS)  # T-15: exactly 5 emails, one per party with something overdue
SUBMITTAL_DDL_FIELDS = "submittal_id,due_date,status,ball_in_court,responsible_vendor_id,title"


class Job2World(World):
    def start_servers(self):
        for server, args in (("mcp-erp", ["--blob-dir", str(self.blobs), "--db", str(self.erp)]),
                             ("mcp-schedule", ["--blob-dir", str(self.blobs), "--db", str(self.path / "schedule.db")]),
                             ("mcp-email", ["--blob-dir", str(self.blobs), "--db", str(self.mail),
                                            "--erp-db", str(self.erp)])):
            self.urls[server] = self.start(ServerProc(server.replace("-", "_"), self.path, args))

    def start_amberd(self, env=None):
        config = self.path / "config"
        if not config.exists():
            config.mkdir()
            link_or_copy(config / "templates", ROOT / "config/templates")
            link_or_copy(config / "pricing.yaml", ROOT / "config/pricing.yaml")
            servers = yaml.safe_load((ROOT / "config/servers.yaml").read_text())
            for row in servers["servers"]:
                if row["server"] in self.urls:
                    row.update(url=self.urls[row["server"]], enabled=True)
            (config / "servers.yaml").write_text(yaml.safe_dump(servers))
        self.amberd = ServerProc("amberd.cli", self.path, [
            "--db", str(self.harness), "--blob-dir", str(self.blobs), "--config", str(config),
            "--retry-base-seconds", "0.02"], env=env)
        return self.start(self.amberd)


async def start_job(c, *, request_id, overrides=GOAL):
    return (await call(c, AMBERD, "create_procurement_job", {
        "goal_text": "Chase every submittal more than a week late", "client_request_id": request_id,
        "goal_overrides": overrides}))["result"]


async def submit_window(c, job, *, as_of=AS_OF, days=7):
    body = json.dumps({"as_of_date": as_of, "overdue_days": days}).encode()
    return (await call(c, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "document_uploaded", "dedupe_key": f"window:{as_of}:{days}",
        "payload": {"kind": "submittal_context",
                    "artifacts": [artifact("submittal_context", body, "SOURCE_EMAIL", "application/json")]}}))["result"]


def mail_rows(world):
    return rows(world.mail, "SELECT direction,to_addrs,subject,body_text,idempotency_key FROM mail_messages ORDER BY rowid")


def log_snapshot(world):
    return rows(world.erp, f"SELECT {SUBMITTAL_DDL_FIELDS},last_activity_at FROM submittals ORDER BY submittal_id")


async def test_chase_late_submittals_selects_groups_sends_once_and_replays_clean(tmp_path):
    with ExitStack() as cleanup:
        world = Job2World(tmp_path, cleanup)
        world.start_servers()
        amberd = world.start_amberd()
        async with Client(amberd) as c, Client(world.urls["mcp-erp"]) as erp:
            directory = (await call(erp, "mcp-erp", "list_project_parties", {}))["result"]["parties"]
            role_addr = {p["role"]: p["email"] for p in directory}
            caps = (await call(c, AMBERD, "list_capabilities", {}))["result"]
            assert any(t["job_type"] == "chase_late_submittals" for t in caps["job_templates"])
            vendors = (await call(erp, "mcp-erp", "list_vendors", {"prequalified_only": True}))["result"]["vendors"]
            va = next(v for v in vendors if v["vendor_id"] == "V-A")
            before = log_snapshot(world)
            assert len(before) == 40

            created = await start_job(c, request_id="job2-late-submittals")
            job = created["job_id"]
            assert created["created"] and not created.get("goal_spec", {}).get("unresolved_fields")
            assert not mail_rows(world)  # nothing is sent before approval, and no wall clock decides lateness
            await submit_window(c, job)
            t = await ticket(c, world, job, "Approve 5 submittal follow-up")
            assert "ARCHITECT" in t["question"] and "manual routing" not in t["question"]
            assert not mail_rows(world)

            [(diff,)] = rows(world.harness, "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", t["hitl_id"])
            drafted = {m["party"]: m for m in json.loads(diff)["messages"]}
            assert {p: len(m["submittal_ids"]) for p, m in drafted.items()} == EXPECTED_COUNTS
            await approve(c, t)
            await until_state(c, job, lambda s: s["status"] == "SUCCEEDED", world=world)

            late = world.node_output(job, "late")
            assert (late["as_of_date"], late["overdue_days"], late["cutoff"], late["late_count"]) == (AS_OF, 7, "2027-02-22", 9)
            assert {g["party"]: g["count"] for g in late["groups"]} == EXPECTED_COUNTS
            # independent oracle over the real ERP rows, written from the rule rather than the implementation
            oracle = {}
            for sid, due, status, ball, vendor, _title in rows(world.erp, f"SELECT {SUBMITTAL_DDL_FIELDS} FROM submittals"):
                if status not in ("APPROVED", "APPROVED_AS_NOTED") and due < "2027-02-22":
                    oracle.setdefault(vendor if ball == "VENDOR" else ball, []).append(sid)
            assert {g["party"]: g["submittal_ids"] for g in late["groups"]} == {p: sorted(v) for p, v in oracle.items()}
            assert not any(r["title"] == "Nameplate schedule" for g in late["groups"] for r in g["rows"])  # exactly 7 days

            chase = world.node_output(job, "chase")
            expected_addr = {**{r: [role_addr[r]] for r in EXPECTED_PARTIES if r != "V-A"}, "V-A": [va["rfq_email"]]}
            assert sorted(s["party"] for s in chase["sent"]) == EXPECTED_PARTIES
            assert {s["party"]: s["to_addrs"] for s in chase["sent"]} == expected_addr  # every address is an ERP record
            assert {s["status"] for s in chase["sent"]} == {"SENT"} and chase["manual_routing"] == []
            report = world.node_output(job, "report")
            assert report["late_count"] == 9 and report["parties"] == EXPECTED_PARTIES
            assert report["emails"] == 5 and report["needs_manual_routing"] == []

            mail = mail_rows(world)
            assert len(mail) == 5 and len({key for *_, key in mail}) == 5
            by_to = {json.loads(to)[0]: (direction, subject, body) for direction, to, subject, body, _key in mail}
            assert set(by_to) == {a for [a] in expected_addr.values()}  # 0 emails to parties with nothing overdue
            direction, subject, body = by_to[va["rfq_email"]]
            assert direction == "OUTBOUND" and subject == "Overdue submittals (3) awaiting V-A as of 2027-03-01"
            assert all(sid in body for sid in oracle["V-A"]) and not any(sid in body for sid in oracle["GC"])
            assert "2027-12-01" in body  # the schedule need date for the gated package, from mcp-schedule
            assert all("Nameplate schedule" not in b for _d, _s, b in by_to.values())
            assert all(all(sid in by_to[role_addr[r]][2] for sid in oracle[r]) for r in EXPECTED_PARTIES if r != "V-A")
            assert rows(world.harness, "SELECT action,status,COUNT(*) FROM idempotency_ledger GROUP BY 1,2") == [
                ("send_email", "COMMITTED", 5)]
            assert log_snapshot(world) == before  # chasing never edits the submittal log
            # R-28 / T-15: ONE approval, ONE consumed receipt per send, covering every recipient class (vendor + roles)
            packet = json.loads(diff)["effects"]
            assert sorted(e["to_addrs"][0] for e in packet) == sorted(a for [a] in expected_addr.values())
            assert rows(world.harness, "SELECT COUNT(DISTINCT hitl_id), COUNT(*), SUM(status='CONSUMED'),"
                                       " COUNT(DISTINCT consumed_idem_key) FROM dispatch_receipts") == [(1, 5, 5, 5)]
            assert rows(world.harness, "SELECT COUNT(*) FROM dispatch_receipts r JOIN idempotency_ledger l"
                                       " ON l.idem_key=r.consumed_idem_key AND l.request_hash=r.request_hash"
                                       " AND l.status='COMMITTED' AND l.action='send_email'") == [(5,)]

            # ---- replay: same request id, same event, then a full amberd restart; no second message
            again = await start_job(c, request_id="job2-late-submittals")
            assert again["job_id"] == job and not again["created"]
            assert (await submit_window(c, job))["duplicate"]
            await until_state(c, job, lambda s: s["status"] == "SUCCEEDED", world=world)

            # ---- a stricter threshold selects less and sends nothing to parties with nothing overdue
            strict = (await start_job(c, request_id="job2-strict-window"))["job_id"]
            await submit_window(c, strict, days=30)
            await approve(c, await ticket(c, world, strict, "Approve 1 submittal follow-up"))  # only OWNER
            await until_state(c, strict, lambda s: s["status"] == "SUCCEEDED", world=world)
            late30 = world.node_output(strict, "late")
            assert late30["late_count"] == 1 and [g["party"] for g in late30["groups"]] == ["OWNER"]
            assert [s["party"] for s in world.node_output(strict, "chase")["sent"]] == ["OWNER"]
            assert len(mail_rows(world)) == 6  # one new message, only to the party with something 30 days late

        h = lambda sql, *a: rows(world.harness, sql, *a)  # noqa: E731
        assert h("SELECT COUNT(*) FROM event_log WHERE job_id=? AND event_type='SIDE_EFFECT_COMMITTED'", job) == [(5,)]
        assert len(mail_rows(world)) == 6


async def test_sigkill_between_send_and_commit_resumes_without_a_second_message(tmp_path):
    with ExitStack() as cleanup:
        world = Job2World(tmp_path, cleanup)
        world.start_servers()
        world.start_amberd(env={"AMBER_CHAOS_KILL": "after_send@chase"})
        async with Client(world.amberd.url) as c:
            job = (await start_job(c, request_id="job2-chaos"))["job_id"]
            await submit_window(c, job)
            t = await ticket(c, world, job, "Approve 5 submittal follow-up")
            try:
                await approve(c, t)
            except Exception:
                pass  # amberd may die while answering; the effect is what matters
        assert world.amberd.proc.wait(30) == HARD_KILL_RETURNCODE
        sent_before_kill = len(mail_rows(world))
        assert sent_before_kill >= 1  # the provider recorded a message...
        assert ("PREPARED",) in rows(world.harness, "SELECT status FROM idempotency_ledger")  # ...the ledger did not

        world.start_amberd()
        async with Client(world.amberd.url) as c:
            await until_state(c, job, lambda s: s["status"] == "SUCCEEDED", world=world)
        mail = mail_rows(world)
        assert len(mail) == 5 and len({key for *_, key in mail}) == 5  # no duplicate message after the crash
        assert rows(world.harness, "SELECT status, COUNT(*) FROM idempotency_ledger GROUP BY 1") == [("COMMITTED", 5)]
        via = [json.loads(p)["via"] for (p,) in rows(
            world.harness, "SELECT payload FROM event_log WHERE event_type='SIDE_EFFECT_COMMITTED' AND job_id=?", job)]
        assert len(via) == 5 and "reconcile" in via  # the in-flight send was adopted, not resent
        assert sorted(s["party"] for s in world.node_output(job, "chase")["sent"]) == EXPECTED_PARTIES

        world.amberd.stop()
        world.start_amberd()  # one more cold restart of a finished job changes nothing
        async with Client(world.amberd.url) as c:
            assert (await call(c, AMBERD, "get_job_state", {"job_id": job}))["result"]["status"] == "SUCCEEDED"
        assert len(mail_rows(world)) == 5
