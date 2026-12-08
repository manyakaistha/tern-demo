#!/usr/bin/env python
"""Run a connected, synthetic, simulated-days procurement resilience demonstration.

This driver uses the same development-world launcher and scripted approvals as seed_alpha.
It kills the daemon twice: once inside an in-flight send (provider accepted, ledger not yet committed)
and once while work is parked. It also replays a duplicate vendor email and a superseded approval.
The primary award approver then stays absent past the configured decision deadline, so the award is delegated to
the backup approver; and the vendor re-prices after that approval but before the PO draft (the ERP is down), so
the approval is re-opened with the price diff and the PO is drafted only at the freshly approved price.
It sends no real messages. Output is retained in a new directory; no API/model key is used.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlparse

import yaml
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill
from amber_harness.clock import advance_clock_file
from amber_harness.events import fold, projection_snapshot, state_hash
from amber_harness.proof_export import build_proof, write_proof

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "evals"))
sys.path.insert(0, str(ROOT / "fixtures"))
import generate_docs as fixtures  # noqa: E402  (the deterministic Alpha fixture renderer)
from demo import amberd_client  # noqa: E402
from seed_alpha import FixedPortServerProc, SeedWorld, approve, receive, start_job, submit_context, ticket, until_state  # noqa: E402
from test_wave2_procurement_e2e import AMBERD, artifact, call  # noqa: E402


REMINDER_NODE = "remind:V-B"
PRIMARY, BACKUP = "script:primary-approver", "script:backup-approver"
APPROVAL_TIMEOUT_HOURS = 48  # > the 1 simulated day an earlier award ticket stays open, < the 3 days the primary is away
REV_C_SURCHARGE = 6500  # V-B stays the recommendation: its leveled total stays below V-C's (margin USD 10,650)
POLICY = {"approval_delegation": {"enabled": True, "timeout_hours": APPROVAL_TIMEOUT_HOURS, "backup_approver": BACKUP,
                                  "trigger_types": ["IRREVERSIBLE_ACTION"]}}


def vb_rev_c() -> tuple[bytes, int]:
    """V-B Revision C: Rev B re-priced by a copper surcharge on line 1, every other term restated (self-contained, so
    nothing is carried forward from an earlier revision). Rendered with the fixture generator's primitives."""
    v = fixtures.VENDORS["V-B"]
    rb, items = v["rev_b"], v["quote"]["line_items"]
    total = sum(i["amount"] for i in items) + rb["line_1_adder"] + REV_C_SURCHARGE
    d = fixtures.Doc("quote_VB_revC.pdf", total_pages=2, header=f"{v['name']} - Quotation Rev C")
    d.heading(v["name"], size=18, after=4)
    d.para("QUOTATION REVISION C  |  Date 16 December 2026", size=11, font=fixtures.BOLD, after=12)
    d.para(f"This revision re-prices line 1: a copper surcharge of {fixtures.money(REV_C_SURCHARGE)} is included.", after=8)
    d.para("Item #26-04: 100 kAIC frames per specification clause 2.2.B.", after=12)
    d.para("PRICING", size=13, font=fixtures.BOLD, after=8, kind="heading")
    d.grid(fixtures.QCOLS, d.y, fixtures.QHDR,
           fixtures.quote_rows(items, bump={1: rb["line_1_adder"] + REV_C_SURCHARGE}), row_h=28)
    d.gap(6)
    d.para(f"Total {fixtures.money(total)}", size=11, font=fixtures.BOLD, after=12)
    d.new_page()
    d.heading("TERMS", size=13, after=9)
    d.para(rb["lead_time"]["raw"], size=11, font=fixtures.BOLD, after=10)
    for line in ("Interrupting rating: 100kAIC @ 480V frames", "Main bus: 5000A copper",
                 "Breakers: Drawout ANSI power circuit breaker, LSIG trip", "Arc-flash mitigation: Maintenance mode switch (ERMS)",
                 "Seismic: IBC certified, Sds=1.0", "Finish: ANSI 61 light gray", "Warranty: 24 months",
                 "Standard: UL 1558 / ANSI C37.20.1", "Factory witness test: owner witness test, 2 attendees"):
        d.para(line, after=6)
    d.para("Rigging and setting by electrical contractor. Validity: 60 days.", after=8)
    pdf = d.finish()
    subject = f"RFQ {fixtures.PROJ['package_id']} - 480V Main Switchgear (Spec {fixtures.PROJ['spec_section']})"
    mail = fixtures.eml(
        mid="<vb-quote-c-0001@meridian-power-systems.invalid>", frm=fixtures.vaddr("V-B"), to=fixtures.AMBER_ADDR,
        subject=f"RE: {subject}", date=fixtures.edate(15), in_reply_to=fixtures.CLARIFY_MID["V-B"],
        references=[fixtures.RFQ_MID["V-B"], fixtures.CLARIFY_MID["V-B"]], boundary="==amber-demo-boundary-VB-revC==",
        body="Please find attached our Revision C quotation: a copper surcharge now applies to line 1. "
             f"Total {fixtures.money(total)}. Lead time 30-34 weeks ARO approved submittals." + fixtures.SIG,
        attachments=[("quote_VB_revC.pdf", pdf, "application/pdf")])
    return mail, total


class ResilienceWorld(SeedWorld):
    chaos: str | None = None  # AMBER_CHAOS_KILL for the next daemon start only

    def make_amberd(self):
        proc = super().make_amberd()
        if self.chaos:
            proc.env = {**proc.env, "AMBER_CHAOS_KILL": self.chaos}
        return proc

    def start(self, proc):
        if proc.module == "mcp_bid_leveler":
            self.leveler = proc
        if proc.module == "mcp_erp":
            self.erp_server = proc
        if proc.module == "amberd.cli":
            config = self.path / "config" / "servers.yaml"
            data = yaml.safe_load(config.read_text())
            for row in data["servers"]:
                if row["server"] in ("mcp-bid-leveler", "mcp-erp"):
                    row.update(failure_threshold=1, breaker_seconds=3)
            config.write_text(yaml.safe_dump(data))
            (self.path / "config" / "policy.yaml").write_text(yaml.safe_dump(POLICY))
        return super().start(proc)

    def restart_erp(self):
        """Bring the killed ERP back on the same port (amberd's endpoint URL is fixed)."""
        old = self.erp_server
        proc = FixedPortServerProc(old.module, old.tmp, old.args, old.env, port=old.port)
        self.erp_server = proc
        self.cleanup.callback(proc.stop)
        proc.start()


def rows(path, sql, *args):
    with sqlite3.connect(path, timeout=15) as conn:
        return conn.execute(sql, args).fetchall()


def record(steps, message):
    steps.append(message)
    print(message, flush=True)


def outbound(world):
    return rows(world.mail, "SELECT count(*) FROM mail_messages WHERE direction='OUTBOUND'")[0][0]


def check(value, message):
    if not value:
        raise RuntimeError(message)


def hitl(world, hitl_id):
    [row] = rows(world.harness, "SELECT status, resolved_by, resolution, proposed_diff, expires_at, question, title"
                                " FROM hitl_requests WHERE hitl_id=?", hitl_id)
    keys = ("status", "resolved_by", "resolution", "proposed_diff", "expires_at", "question", "title")
    out = dict(zip(keys, row))
    for k in ("resolution", "proposed_diff"):
        out[k] = json.loads(out[k]) if out[k] else None
    return out


def receipts_of(world, hitl_id):
    return rows(world.harness, "SELECT status, approver, request_hash, consumed_idem_key FROM dispatch_receipts"
                               " WHERE hitl_id=?", hitl_id)


def po_ledger(world, job):
    return rows(world.harness, "SELECT idem_key, status, request_hash FROM idempotency_ledger WHERE job_id=?"
                               " AND action='create_po_draft' AND idem_key NOT LIKE 'superseded:%'", job)


async def decide(client, t, resolved_by, error=None):
    return await call(client, AMBERD, "resolve_hitl_approval", {
        "hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"], "decision": "approve", "resolved_by": resolved_by,
    }, error=error)


async def receive_bytes(client, job, vendor, raw, message_id, rev):
    return (await call(client, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "vendor_email", "dedupe_key": f"email:{message_id}",
        "payload": {"vendor_id": vendor, "kind": "vendor_response", "message_id": message_id,
                    "artifacts": [artifact(f"quote:{vendor}", raw, "SOURCE_EMAIL", "message/rfc822", rev)]},
    }))["result"]


async def wait_title(client, world, job, prefix):
    state = await until_state(client, job, lambda s: any(t["title"].startswith(prefix) for t in s["open_hitl"]), world=world)
    return next(t for t in state["open_hitl"] if t["title"].startswith(prefix))


async def drive(world, token, steps):
    world.chaos = f"after_send@{REMINDER_NODE}"
    url = world.start_amberd()
    world.amberd_port = urlparse(url).port
    async with amberd_client(url, token) as client:
        job = await start_job(client, request_id="reliability-demo")
        await submit_context(client, job)
        await approve(client, await ticket(client, world, job, "Approve RFQs"))
        await until_state(client, job, lambda s: s["node_counts"].get("WAITING", 0) >= 4, world=world)
        check(rows(world.mail, "SELECT count(*) FROM mail_messages WHERE direction='OUTBOUND'") == [(4,)], "expected four RFQs")
        record(steps, "Day 0: four sandbox RFQs sent after scripted approval; quotes awaited.")
        for vendor, name in (("V-A", "email_VA_quote.eml"), ("V-C", "email_VC_quote.eml"), ("V-D", "email_VD_nobid.eml")):
            await receive(client, job, vendor, name, **({"disposition": "NO_BID"} if vendor == "V-D" else {}))
        advance_clock_file(world.clock_file, days=3)
        reminder = await wait_title(client, world, job, "Approve reminder to V-B")
        check(outbound(world) == 4, "reminder sent before approval")
        record(steps, "Day 3: vendor silence produced a reminder approval ticket; nothing was sent before approval.")
        try:
            await approve(client, reminder)
        except Exception:  # noqa: BLE001 - the daemon may die before it answers; the persisted rows decide
            pass
    daemon = world.amberd_proc.proc
    check(daemon.wait(30) == HARD_KILL_RETURNCODE, "daemon did not die inside the reminder send")
    check(outbound(world) == 5, "the provider did not record the in-flight reminder")
    check(rows(world.harness, "SELECT status FROM idempotency_ledger WHERE job_id=? AND node_id=?", job, REMINDER_NODE) == [("PREPARED",)],
          "ledger committed the reminder before the crash")
    record(steps, "Crash 1 (in flight): the daemon was SIGKILLed after the mail provider accepted the reminder and before the ledger commit.")
    world.chaos = None
    world.restart_amberd()
    async with amberd_client(url, token) as client:
        await until_state(client, job, lambda s: any(w[0] == "await_quote_2:V-B" and w[1] == "OPEN" for w in rows(world.harness, "SELECT node_id,status FROM waits WHERE job_id=?", job)), world=world)
        check(outbound(world) == 5, "reminder was resent after restart")
        via = [json.loads(p)["via"] for (p,) in rows(world.harness, "SELECT payload FROM event_log WHERE job_id=? AND node_id=? AND event_type='SIDE_EFFECT_COMMITTED'", job, REMINDER_NODE)]
        check(via == ["reconcile"], f"reminder was not adopted by reconciliation: {via}")
        check(rows(world.harness, "SELECT status FROM idempotency_ledger WHERE job_id=? AND node_id=?", job, REMINDER_NODE) == [("COMMITTED",)], "reminder ledger row not committed")
        record(steps, "Restart 1: reconciliation found the delivered reminder by its idempotency key and committed it; still exactly one reminder.")
        advance_clock_file(world.clock_file, days=2)
        escalation = await wait_title(client, world, job, "Vendor silent: V-B")
        check(outbound(world) == 5, "unexpected additional mail")
        record(steps, "Day 5: vendor silence opened an escalation; no extra email was sent.")
        await call(client, AMBERD, "resolve_hitl_approval", {"hitl_id": escalation["hitl_id"], "decision_nonce": escalation["decision_nonce"], "decision": "approve", "option_id": "keep_waiting", "resolved_by": "script:reliability-demo"})
        await receive(client, job, "V-B", "email_VB_quote.eml")
        old = await ticket(client, world, job, "Approve V-C Rev A")
        advance_clock_file(world.clock_file, days=1)
        hard_kill(world.leveler.proc.pid)
        check(world.leveler.proc.wait(10) == HARD_KILL_RETURNCODE, "specialist hard kill failed")
        world.leveler.log.close()
        await receive(client, job, "V-B", "email_VB_revB.eml", rev="B")
        await wait_title(client, world, job, "Specialist unavailable: mcp-bid-leveler")
        check(rows(world.harness, "SELECT status FROM hitl_requests WHERE hitl_id=?", old["hitl_id"]) == [("SUPERSEDED",)], "old award was not superseded")
        check(rows(world.erp, "SELECT count(*) FROM purchase_orders") == [(0,)], "PO created during outage")
        record(steps, "Day 6: revision superseded the prior award; the stopped bid-leveler opened an outage ticket and parked work.")
        await call(client, AMBERD, "resolve_hitl_approval", {"hitl_id": old["hitl_id"], "decision_nonce": old["decision_nonce"], "decision": "approve", "resolved_by": "script:reliability-demo"}, error="STALE_NONCE")
        check(rows(world.harness, "SELECT status FROM hitl_requests WHERE hitl_id=?", old["hitl_id"]) == [("SUPERSEDED",)], "stale approval changed the ticket")
        check(rows(world.erp, "SELECT count(*) FROM purchase_orders") == [(0,)], "stale approval created a PO")
        record(steps, "Replaying the superseded Rev A approval was refused (STALE_NONCE); no PO was created.")
        events = rows(world.harness, "SELECT count(*) FROM event_log WHERE job_id=?", job)
        duplicate = await receive(client, job, "V-B", "email_VB_quote.eml")
        check(duplicate.get("duplicate") is True, f"redelivered email was not recognised as a duplicate: {duplicate}")
        check(rows(world.harness, "SELECT count(*) FROM event_log WHERE job_id=?", job) == events, "duplicate email changed the event log")
        record(steps, "A late redelivery of the original V-B quote email was absorbed as a duplicate; the event log did not change.")
    daemon = world.amberd_proc.proc
    hard_kill(daemon.pid)
    check(daemon.wait(10) == HARD_KILL_RETURNCODE, "daemon hard kill failed")
    record(steps, "Daemon killed at the parked outage boundary; persisted files retained.")
    world.leveler.start()
    world.restart_amberd()
    await asyncio.sleep(3.2)
    async with amberd_client(url, token) as client:
        state = await until_state(client, job, lambda s: any(t["title"].startswith("Specialist unavailable: mcp-bid-leveler") for t in s["open_hitl"]), world=world)
        for blocker in state["open_hitl"]:
            if blocker["title"].startswith("Specialist unavailable: mcp-bid-leveler"):
                await approve(client, blocker)
        current = await ticket(client, world, job, "Approve V-B Rev B")
        primary = hitl(world, current["hitl_id"])
        check(primary["status"] == "OPEN" and primary["expires_at"], f"award ticket has no decision deadline: {primary}")
        record(steps, "After restart, scripted acknowledgement of the recovered specialist led to a fresh Rev B award ticket "
                      f"with a {APPROVAL_TIMEOUT_HOURS} h decision deadline (expires_at {primary['expires_at']}).")
        await delegated_award(client, world, job, current, steps)
    result = rows(world.erp, "SELECT vendor_id,amount_usd,status FROM purchase_orders")
    check(result == [("V-B", 1294350 + REV_C_SURCHARGE, "DRAFT")], f"unexpected purchase orders: {result}")
    proof = build_proof(world.harness, job, mail_db=world.mail, erp_db=world.erp)
    for name in ("repeated_logical_sends", "committed_effects_without_consumed_receipt", "committed_effects_without_provider_row", "provider_rows_without_ledger_row"):
        check(proof["checks"][name] == 0, f"proof check failed: {name}")
    write_proof(proof, world.path / "proof")
    record(steps, f"Fresh approval of Rev C produced exactly one V-B draft PO at USD {result[0][1]:,}; its ledger row consumed "
                  "the fresh receipt (same request hash), the backup's Rev B receipt was never consumed, and proof checks show "
                  "no duplicate logical sends or receipt/provider mismatches.")
    return job


async def delegated_award(client, world, job, current, steps):
    """Absent approver, then a post-approval price change, through the daemon's HITL API and the real ERP process."""
    # -- 1. absent primary approver -> backup
    hard_kill(world.erp_server.proc.pid)  # the ERP goes down now; it matters only once the award is approved
    check(world.erp_server.proc.wait(10) == HARD_KILL_RETURNCODE, "ERP hard kill failed")
    world.erp_server.log.close()
    advance_clock_file(world.clock_file, days=3)
    delegated = await wait_title(client, world, job, f"Approve V-B Rev B (delegated to {BACKUP})")
    p, d = hitl(world, current["hitl_id"]), hitl(world, delegated["hitl_id"])
    check(p["status"] == "EXPIRED" and p["resolved_by"] == "system:approval-delegation"
          and p["resolution"]["delegated_to"] == BACKUP and p["resolution"]["delegated_ticket"] == delegated["hitl_id"],
          f"primary ticket was not expired and delegated: {p}")
    check(d["status"] == "OPEN" and d["proposed_diff"]["approval_delegation"]["assigned_to"] == BACKUP
          and d["proposed_diff"]["approval_delegation"]["delegated_from"] == current["hitl_id"], f"bad delegated ticket: {d}")
    late = await decide(client, current, PRIMARY, error="CONFLICT")
    check("delegated to " + BACKUP in late["error"]["message"], f"late refusal does not name the delegation: {late}")
    wrong = await decide(client, delegated, PRIMARY, error="CONFLICT")
    check("was delegated to " + BACKUP in wrong["error"]["message"], f"non-assignee refusal unclear: {wrong}")
    check(hitl(world, current["hitl_id"])["status"] == "EXPIRED" and hitl(world, delegated["hitl_id"])["status"] == "OPEN",
          "a refused decision changed a ticket")
    check(receipts_of(world, current["hitl_id"]) == [] and receipts_of(world, delegated["hitl_id"]) == [],
          "a refused decision minted a receipt")
    check(outbound(world) == 5, "delegation sent mail")
    record(steps, f"Day 9: the primary approver did not act within {APPROVAL_TIMEOUT_HOURS} h; the award ticket became "
                            f"EXPIRED and was delegated to {BACKUP}. The primary's late approval and its attempt on the "
                            "delegated ticket were refused (CONFLICT); no receipt was minted.")
    # -- 2. backup approves; the ERP is down, so the PO draft parks before the ledger prepares anything
    await decide(client, delegated, BACKUP)
    outage = await wait_title(client, world, job, "Specialist unavailable: mcp-erp")
    [(r_status, r_approver, old_hash, r_key)] = receipts_of(world, delegated["hitl_id"])
    check((r_status, r_approver, r_key) == ("ACTIVE", BACKUP, None), f"backup receipt: {(r_status, r_approver, r_key)}")
    check(po_ledger(world, job) == [], "a PO ledger row was prepared during the ERP outage")
    check(rows(world.erp, "SELECT count(*) FROM purchase_orders") == [(0,)], "PO created during the ERP outage")
    check(outbound(world) == 5, "the parked PO draft sent mail")
    record(steps, "Only the backup's approval was accepted (receipt approver script:backup-approver). The ERP was "
                            "down, so the PO draft parked before preparing: no ledger row, receipt unconsumed, zero POs.")
    # -- 3. the vendor re-prices after the approval and before the irreversible ERP write
    world.restart_erp()
    raw, total = vb_rev_c()
    await receive_bytes(client, job, "V-B", raw, "<vb-quote-c-0001@meridian-power-systems.invalid>", "C")
    fresh = await ticket(client, world, job, "Approve V-B Rev C")
    f = hitl(world, fresh["hitl_id"])
    change = f["proposed_diff"]["changes_since_approval"]
    check(change["approval_hitl_id"] == delegated["hitl_id"] and change["approved_effect_dispatched"] is False
          and change["vendor_price_usd"] == {"approved": 1294350, "proposed": total, "delta": REV_C_SURCHARGE},
          f"re-opened approval does not show the price diff: {change}")
    check("PRICE CHANGED" in f["question"], "the price change is not in the approval question")
    check(hitl(world, delegated["hitl_id"])["status"] == "APPROVED" and hitl(world, outage["hitl_id"])["status"] == "SUPERSEDED",
          "stale approval or outage ticket changed unexpectedly")
    check(receipts_of(world, delegated["hitl_id"])[0][0] == "ACTIVE", "the stale approval receipt was consumed")
    check(po_ledger(world, job) == [] and rows(world.erp, "SELECT count(*) FROM purchase_orders") == [(0,)],
          "the stale approval released a PO")
    check(outbound(world) == 5, "the re-priced quote caused outbound mail")
    record(steps, f"Day 9: V-B sent Rev C (USD {total:,}, +{REV_C_SURCHARGE:,}) after the approval and before the PO "
                            "draft. The approval bound to USD 1,294,350 released nothing; a fresh award ticket shows the "
                            f"price diff USD 1,294,350 -> USD {total:,}.")
    await asyncio.sleep(3.2)  # the ERP breaker (3 s) closes; the ERP is back
    await decide(client, fresh, PRIMARY)
    await until_state(client, job, lambda s: s["status"] == "SUCCEEDED", world=world)
    [(key, status, committed_hash)] = po_ledger(world, job)
    [(n_status, n_approver, new_hash, n_key)] = receipts_of(world, fresh["hitl_id"])
    check((status, n_status, n_key, n_approver) == ("COMMITTED", "CONSUMED", key, PRIMARY) and committed_hash == new_hash != old_hash,
          f"PO was not released by the fresh approval: {(status, n_status, n_key, n_approver)}")
    check(receipts_of(world, delegated["hitl_id"])[0][0] == "ACTIVE", "the stale approval receipt was consumed")
    check(outbound(world) == 5, "the PO draft sent mail")
    with closing(sqlite3.connect(world.harness, timeout=15)) as conn:  # EXPIRED/delegated events replay to the stored projection
        conn.row_factory = sqlite3.Row
        events = [(r[0], r[1]) for r in conn.execute("SELECT seq, payload FROM event_log WHERE job_id=? ORDER BY seq", (job,))]
        check(state_hash(fold(events)) == state_hash(projection_snapshot(conn, job)), "event replay != stored projection")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", help="new or empty output directory; default creates a unique temporary directory")
    args = parser.parse_args()
    path = Path(args.dir).resolve() if args.dir else Path(tempfile.mkdtemp(prefix="amber-reliability-"))
    if path.exists() and any(path.iterdir()):
        parser.error(f"output directory is not empty: {path}")
    path.mkdir(parents=True, exist_ok=True)
    for key in list(os.environ):
        if key.startswith("AMBER_") or key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            os.environ.pop(key)
    token = secrets.token_urlsafe(24)
    steps = []
    result = {"status": "FAILED", "mode": "synthetic fixtures, sandbox services, deterministic replay, scripted approvals", "steps": steps}
    try:
        with ExitStack() as cleanup:
            world = ResilienceWorld(path, cleanup, token, economics_dir=path / "economics")
            world.clock_file = path / "clock.json"
            world.clock_file.write_text('{"offset_seconds": 0}')
            world.start_specialists()
            world.start_extra_servers()
            result["job_id"] = asyncio.run(drive(world, token, steps))
        result["status"] = "PASSED"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    (path / "scenario.json").write_text(json.dumps(result, indent=2) + "\n")
    (path / "scenario.md").write_text("# Reliability demonstration\n\n" + result["mode"] + "\n\n" + "\n".join(f"- {s}" for s in steps) + "\n\nStatus: " + result["status"] + ("\n\nError: " + result["error"] if "error" in result else "") + "\n")
    print(json.dumps({"output_dir": str(path), **result}, indent=2))
    return 0 if result["status"] == "PASSED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
