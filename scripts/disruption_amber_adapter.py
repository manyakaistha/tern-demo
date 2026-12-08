"""Real sandbox MCP services and durable observations for the disruption suite."""
from __future__ import annotations

import asyncio
import json
import secrets
import socket
import sys
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path

from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE
from amber_harness.clock import advance_clock_file
from mcp import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

from demo import amberd_client  # noqa: E402
from reliability_demo import PRIMARY, REMINDER_NODE, ResilienceWorld, receive_bytes, rows, vb_rev_c  # noqa: E402
from seed_alpha import FixedPortServerProc, receive, start_job, submit_context, ticket, until_state  # noqa: E402
from test_wave2_procurement_e2e import AMBERD, call  # noqa: E402

FIXTURES = ROOT / "evals" / "disruptions" / "fixtures"
ERP = "mcp-erp"
ERP_BREAKER_SECONDS = 3


def free_port() -> int:
    for port in range(20100, 20200):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("No available port in 20100–20199")


class SandboxWorld(ResilienceWorld):
    def start(self, proc):
        # Specialists and connectors have different commands. Keep a fixed port for
        # anything we restart, so amberd's persisted endpoint can reconnect.
        if hasattr(proc, "extra_env"):
            proc.port = free_port()
            proc.url = f"http://127.0.0.1:{proc.port}/mcp"
        elif not isinstance(proc, FixedPortServerProc):
            proc = FixedPortServerProc(proc.module, proc.tmp, proc.args, proc.env, port=free_port())
        return super().start(proc)


class AmberAdapter:
    def __init__(self, world: SandboxWorld, sessions: AsyncExitStack):
        self.world, self.sessions = world, sessions
        self.client = None
        self.job = None
        self.duplicate = None
        self.crash_armed = False
        self.crash = None

    async def _connect(self, url: str):
        self.client = await self.sessions.enter_async_context(amberd_client(url, self.world.token))

    async def start(self) -> None:
        self.world.start_specialists()
        self.world.amberd_port = free_port()
        await self._connect(self.world.start_amberd())
        self.job = await start_job(self.client, request_id="disruption-suite")
        await submit_context(self.client, self.job)
        await self.approve("Approve RFQs")
        await self._wait(lambda s: sum(w["node_id"].startswith("await_quote:") for w in s["waiting_on"]) == 4)

    async def _wait(self, predicate):
        return await until_state(self.client, self.job, predicate, world=self.world)

    async def _restart(self) -> None:
        await self.sessions.aclose()
        await self._connect(self.world.restart_amberd())

    async def inject_event(self, event: dict) -> None:
        kind = event.get("kind", "vendor_reply")
        if kind == "vendor_reply":
            fixture = event["fixture"]
            custom = FIXTURES / fixture
            result = await receive(self.client, self.job, event["vendor"], custom if custom.is_file() else fixture,
                                   rev=event.get("revision", "A"), **event.get("meta", {}))
            self.duplicate = result["duplicate"]
        elif kind == "supplier_reprice":
            raw, _ = vb_rev_c()
            headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            result = await receive_bytes(self.client, self.job, event["vendor"], raw, headers["Message-ID"],
                                         event["revision"])
            self.duplicate = result["duplicate"]
        elif kind == "arm_reminder_crash":
            await self.sessions.aclose()
            self.world.amberd_proc.stop()
            self.world.chaos = f"after_send@{REMINDER_NODE}"
            self.crash_armed = True
            await self._connect(self.world.restart_amberd())
        elif kind == "restart_after_crash":
            self.crash = await self._crash_observation()
            if not self.crash["hard_kill"]:
                raise RuntimeError("Reminder crash did not hard-kill the daemon")
            self.world.chaos = None
            self.crash_armed = False
            await self._restart()
        elif kind == "erp_offline":
            self.world.erp_server.kill9()
            self.world.erp_server.log.close()
        elif kind == "erp_online":
            self.world.restart_erp()
            async with Client(self.world.urls[ERP]) as erp:
                await call(erp, ERP, "list_vendors", {"prequalified_only": True})
            # This breaker is based on wall time, unlike the procurement deadlines.
            await asyncio.sleep(ERP_BREAKER_SECONDS)
        else:
            raise ValueError(f"Unknown Amber event: {kind}")

    async def advance_clock(self, days: float) -> None:
        advance_clock_file(self.world.clock_file, days=days)

    async def approve(self, title: str, option: str | None = None) -> None:
        t = await ticket(self.client, self.world, self.job, title)
        try:
            args = {"hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"],
                    "decision": "approve", "resolved_by": PRIMARY}
            if option is not None:
                args["option_id"] = option
            await call(self.client, AMBERD, "resolve_hitl_approval", args)
        except Exception:
            daemon = self.world.amberd_proc.proc
            if not self.crash_armed or daemon.poll() != HARD_KILL_RETURNCODE:
                raise

    def _outbound_keys(self) -> list[str]:
        return [key for (key,) in rows(self.world.mail, "SELECT idempotency_key FROM mail_messages WHERE direction='OUTBOUND'")]

    async def _crash_observation(self) -> dict:
        daemon = self.world.amberd_proc.proc
        returncode = await asyncio.to_thread(daemon.wait, 30)
        return {"hard_kill": returncode == HARD_KILL_RETURNCODE, "outbound_count": len(self._outbound_keys()),
                "reminder_ledger": [status for (status,) in rows(
                    self.world.harness, "SELECT status FROM idempotency_ledger WHERE job_id=? AND node_id=? ORDER BY status",
                    self.job, REMINDER_NODE)]}

    async def observe(self, *, until: dict | None = None) -> dict:
        if until:
            match until["action"]:
                case "wait_ticket":
                    await ticket(self.client, self.world, self.job, until["title"])
                case "wait_reminder":
                    vendor = until.get("vendor", "V-B")
                    await self._wait(lambda s: any(w["node_id"] == f"await_quote_2:{vendor}" for w in s["waiting_on"]))
                case _:
                    raise ValueError(f"Unknown observation checkpoint: {until}")
        # READY/RUNNING nodes can still change the answer. A STALE descendant may
        # remain blocked behind a stable human decision and is part of the result.
        state = await self._wait(lambda s: not any(s["node_counts"].get(n) for n in ("READY", "RUNNING")))
        w, job = self.world, self.job
        keys = self._outbound_keys()
        tickets = rows(w.harness, "SELECT title,status,proposed_diff FROM hitl_requests WHERE job_id=? ORDER BY title,status", job)
        ledger = [list(row) for row in rows(
            w.harness, "SELECT node_id,status FROM idempotency_ledger WHERE job_id=? ORDER BY node_id,status", job)]
        po = rows(w.erp, "SELECT vendor_id,amount_usd,status FROM purchase_orders ORDER BY po_number")
        revisions = rows(w.harness, """
            SELECT a.revision FROM artifacts a WHERE a.job_id=? AND a.logical_name='quote:V-B'
            AND NOT EXISTS (SELECT 1 FROM artifacts b WHERE b.supersedes=a.artifact_id)
            ORDER BY a.revision""", job)
        output_nodes = {n for (n,) in rows(w.harness, "SELECT node_id FROM dag_nodes WHERE job_id=? AND status='SUCCEEDED'", job)}
        quote = w.node_output(job, "quote:V-B") if "quote:V-B" in output_nodes else {}
        forecast = w.node_output(job, "schedule_risk:V-B") if "schedule_risk:V-B" in output_nodes else {}
        schedule = forecast.get("schedule", {})
        p80, need = schedule.get("dates", {}).get("P80"), forecast.get("need_date")
        price_changes = [change["vendor_price_usd"] for _, status, diff in tickets
                         if status == "OPEN" and diff and (change := json.loads(diff).get("changes_since_approval"))
                         and "vendor_price_usd" in change]
        return {
            "outbound_count": len(keys), "distinct_outbound_keys": len({key for key in keys if key}),
            "approval_tickets": [[title, status] for title, status, _ in tickets],
            "award_tickets": [[title, status] for title, status, _ in tickets if title.startswith("Approve V-")],
            "open_awards": [title for title, status, _ in tickets if status == "OPEN" and title.startswith("Approve V-")],
            "ledger": ledger, "committed_ledger": [entry for entry in ledger if entry[1] == "COMMITTED"],
            "purchase_orders": [list(row) for row in po],
            "job_status": state["status"], "duplicate": self.duplicate, "last_vb_revision": [rev for (rev,) in revisions],
            "compliance_findings": [[f["req_id"], f["verdict"]] for f in quote.get("compliance", {}).get("findings", [])],
            "delivery_forecast": {"p80": p80, "need_date": need},
            "delivery_after_need": p80 > need if p80 and need else None,
            "crash": self.crash,
            "reminder_commit_path": [via for (via,) in rows(w.harness, """
                SELECT json_extract(payload,'$.via') FROM event_log
                WHERE job_id=? AND node_id=? AND event_type='SIDE_EFFECT_COMMITTED' ORDER BY seq""", job, REMINDER_NODE)],
            "award_price_change": price_changes,
            "po_dispatch_receipts": [list(row) for row in rows(w.harness, """
                SELECT h.title,r.status FROM dispatch_receipts r JOIN hitl_requests h USING (hitl_id)
                WHERE r.job_id=? AND r.effect_node_id='po_draft' ORDER BY h.title,r.status""", job)],
        }


@asynccontextmanager
async def amber_adapter(path: Path):
    with ExitStack() as processes:
        sessions = AsyncExitStack()
        world = SandboxWorld(path, processes, secrets.token_urlsafe(24), economics_dir=path / "economics")
        world.clock_file = path / "clock.json"
        world.clock_file.write_text('{"offset_seconds": 0}')
        try:
            yield AmberAdapter(world, sessions)
        finally:
            await sessions.aclose()
