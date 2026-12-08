"""Slice 3 e2e: a REAL MCP client over Streamable HTTP against an `amberd` subprocess (real engine,
real harness.db + mail.db). The server is SIGKILLed and restarted between duplicate creates.

Asserts:
  * discovery: exactly the 9 registry tools; inputSchema/outputSchema == the frozen contract defs
  * idempotent create across a crash/restart (same job_id, created=false) and under concurrency
  * HITL over MCP: wrong nonce -> STALE_NONCE envelope; approve -> RFQs go out exactly once
  * events over MCP: dedupe, quorum wake, revision -> only the dependent node invalidated
  * EVERY response (OK and ERROR) carries structuredContent that passes validate_boundary (AmberEnvelope
    + the tool's *_out) with zero unexpected nulls, and its text block is the same JSON
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill, kill_tree, terminate_tree
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

ROOT = Path(__file__).resolve().parents[1]
SERVER = "amber-computer"
pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


class Amberd:
    def __init__(self, tmp: Path):
        self.tmp, self.proc = tmp, None
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> None:
        self.log = open(self.tmp / "amberd.log", "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "amberd.cli", "serve", "--db", str(self.tmp / "harness.db"), "--mail-db",
             str(self.tmp / "mail.db"), "--config", str(ROOT / "config"), "--port", str(self.port),
             "--retry-base-seconds", "0.05", "--eval-fixtures"], stdout=self.log, stderr=self.log, env=dict(os.environ))
        deadline = time.time() + 20
        while time.time() < deadline:
            assert self.proc.poll() is None, (self.tmp / "amberd.log").read_text()[-3000:]
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise TimeoutError("amberd did not come up")

    def kill9(self) -> None:
        hard_kill(self.proc.pid)
        assert self.proc.wait(10) == HARD_KILL_RETURNCODE

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            terminate_tree(self.proc)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(self.proc)
        self.log.close()


SEEN: list[tuple[str, dict]] = []


async def call(c: Client, tool: str, args: dict, *, expect_error: str | None = None) -> dict:
    r = await c.call_tool(tool, args, read_timeout_seconds=30)
    sc = r.structured_content
    assert sc is not None, (tool, r.content)
    validate_boundary(SERVER, tool, sc)                      # AmberEnvelope + tools.schema.json *_out
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    assert json.loads(r.content[0].text) == sc
    assert r.is_error == (sc["status"] == "ERROR")
    if expect_error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == expect_error, sc
    else:
        assert sc["status"] != "ERROR", sc
    SEEN.append((tool, sc))
    return sc


async def wait_status(c: Client, job_id: str, want: str, timeout: float = 15) -> dict:
    deadline = time.time() + timeout
    while True:
        st = (await call(c, "get_job_state", {"job_id": job_id}))["result"]
        if st["status"] == want:
            return st
        assert time.time() < deadline, f"job stuck in {st['status']} (wanted {want}): {st['summary']}"
        await asyncio.sleep(0.1)


def quote_event(job_id: str, vendor: str, msg: str, rev: str = "A") -> dict:
    return {"job_id": job_id, "event_kind": "vendor_email", "dedupe_key": f"email:{msg}",
            "payload": {"vendor_id": vendor, "kind": "quote", "message_id": msg,
                        "artifacts": [{"logical_name": f"quote:{vendor}", "kind": "SOURCE_PDF", "revision": rev,
                                       "mime_type": "application/pdf",
                                       "content": f"SYNTHETIC quote {vendor} rev {rev}"}]}}


GOAL = {"goal_text": "Get RFQs out for the 480V main switchgear package SWG-480V-DC02",
        "goal_overrides": {"job_type": "rfq_round", "objective": "SWG-480V-DC02 480V main switchgear",
                           "vendor_pool": ["V-A", "V-B", "V-C"]}}


async def test_inbound_mcp_end_to_end(tmp_path):
    SEEN.clear()
    d = Amberd(tmp_path)
    d.start()
    try:
        async with Client(d.url) as c:
            # ---- discovery: the 9 registry tools with the exact contract schemas
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert set(tools) == set(registry()[SERVER]) and len(tools) == 9
            for name, t in tools.items():
                assert t.input_schema == contract_input_schema(SERVER, name), name
                assert t.output_schema == contract_output_schema(SERVER, name), name
                assert t.output_schema["properties"]["result"] == {"$ref": f"#/$defs/{name}_out"}
            caps = (await call(c, "list_capabilities", {}))["result"]
            assert [j["job_type"] for j in caps["job_templates"]] == ["amend_po", "chase_late_submittals", "rfq_round"] and len(caps["servers"]) == 10

            first = (await call(c, "create_procurement_job", {**GOAL, "client_request_id": "amber-req-alpha-0001"}))["result"]
            assert first["created"] is True and first["goal_spec"]["job_type"] == "rfq_round"
            job_id = first["job_id"]

        # ---- crash the server; the job handle must survive and create must stay idempotent
        d.kill9()
        d.start()
        async with Client(d.url) as c:
            again = (await call(c, "create_procurement_job", {**GOAL, "client_request_id": "amber-req-alpha-0001"}))["result"]
            assert again["created"] is False and again["job_id"] == job_id and again["goal_spec"] == first["goal_spec"]
            a, b = await asyncio.gather(*[call(c, "create_procurement_job", {**GOAL, "client_request_id": "amber-req-par-0002"})
                                          for _ in range(2)])
            assert a["result"]["job_id"] == b["result"]["job_id"]
            assert sorted([a["result"]["created"], b["result"]["created"]]) == [False, True]
            other_job = a["result"]["job_id"]

            st = await wait_status(c, job_id, "WAITING_HUMAN")
            (ticket,) = st["open_hitl"]
            assert ticket["hitl_id"] == first["plan_hitl_id"]
            env = await call(c, "get_job_state", {"job_id": job_id})
            assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["required"] is True

            await call(c, "resolve_hitl_approval", {"hitl_id": ticket["hitl_id"], "decision_nonce": "f" * 32,
                                                    "decision": "approve", "resolved_by": "pm@alpha"},
                       expect_error="STALE_NONCE")
            ok = (await call(c, "resolve_hitl_approval", {"hitl_id": ticket["hitl_id"],
                                                          "decision_nonce": ticket["decision_nonce"],
                                                          "decision": "approve", "resolved_by": "pm@alpha"}))["result"]
            assert ok["status"] == "APPROVED" and ok["resumed_nodes"] == ["hitl_plan"]
            await call(c, "resolve_hitl_approval", {"hitl_id": ticket["hitl_id"], "decision_nonce": ticket["decision_nonce"],
                                                    "decision": "approve", "resolved_by": "pm@alpha"},
                       expect_error="CONFLICT")
            st = await wait_status(c, job_id, "WAITING_EXTERNAL")
            assert st["waiting_on"] == [{"node_id": "await_quotes", "wait_kind": "QUORUM"}]

            # ---- vendor events: dedupe, quorum (2 of 3), then a revision invalidating only its reader
            r1 = (await call(c, "submit_external_event", quote_event(job_id, "V-A", "<qa@v-a>")))["result"]
            dup = (await call(c, "submit_external_event", quote_event(job_id, "V-A", "<qa@v-a>")))["result"]
            assert dup["duplicate"] is True and dup["event_seq"] == r1["event_seq"]
            r2 = (await call(c, "submit_external_event", quote_event(job_id, "V-B", "<qb@v-b>")))["result"]
            assert r2["woken_nodes"] == ["await_quotes"]
            await wait_status(c, job_id, "SUCCEEDED")
            rev = (await call(c, "submit_external_event", quote_event(job_id, "V-B", "<qb2@v-b>", rev="B")))["result"]
            assert rev["invalidated_nodes"] == ["collate_quotes"] and len(rev["superseded_artifacts"]) == 1
            await wait_status(c, job_id, "SUCCEEDED")

            # ---- audit trace paging (required-nullable next_seq) + time travel
            seq, pages, events = 0, 0, []
            while True:
                page = (await call(c, "replay_audit_trace", {"job_id": job_id, "from_seq": seq, "limit": 25}))["result"]
                events += page["events"]
                pages += 1
                if page["next_seq"] is None:
                    break
                seq = page["next_seq"]
            assert pages > 1 and [e["event_type"] for e in events].count("NODE_STARTED") >= 8
            past = (await call(c, "replay_audit_trace", {"job_id": job_id, "as_of_seq": r1["event_seq"], "limit": 1}))["result"]
            assert past["state_as_of"]["nodes"]["await_quotes"]["status"] == "WAITING" and len(past["state_hash"]) == 64

            # ---- honest Wave-1 gaps and error paths are typed envelopes too
            # a finished job is never re-opened by steering (preview or confirm); a live job previews normally
            for confirm in (False, True):
                await call(c, "steer_job", {"job_id": job_id, "instruction": "need date moves to 2027-11-15",
                                            "requested_by": "pm", "confirm": confirm}, expect_error="CONFLICT")
            preview = await call(c, "steer_job", {"job_id": other_job, "instruction": "need date moves to 2027-11-15",
                                                  "requested_by": "pm"})
            assert not preview["result"]["applied"]
            await call(c, "steer_job", {"job_id": other_job, "instruction": "need date moves to 2027-02-30",
                                        "requested_by": "pm", "confirm": True}, expect_error="INVALID_INPUT")
            await call(c, "get_verified_report", {"job_id": job_id, "report_kind": "bid_tab"}, expect_error="NOT_FOUND")
            await call(c, "get_job_state", {"job_id": "job_" + "0" * 26}, expect_error="NOT_FOUND")
            await call(c, "create_procurement_job", {**GOAL, "client_request_id": "short"}, expect_error="INVALID_INPUT")
            gen = (await call(c, "create_procurement_job", {"goal_text": "Chase every submittal more than a week late",
                                                             "client_request_id": "amber-req-generic-03"}))["result"]
            assert gen["status"] != "PLANNING" and gen["goal_spec"]["job_type"] == "chase_late_submittals"
            assert "unresolved_fields" not in gen["goal_spec"]  # R-03: project-wide chase, package/spec are optional

            cancelled = (await call(c, "cancel_job", {"job_id": other_job, "reason": "duplicate request",
                                                      "requested_by": "pm"}))["result"]
            assert cancelled["status"] == "CANCELLED"
            await wait_status(c, other_job, "CANCELLED")
            await call(c, "submit_external_event", quote_event(other_job, "V-C", "<qc@v-c>"), expect_error="CONFLICT")
    finally:
        d.stop()

    # ---- real side effects: one RFQ per vendor for the live job, none for the cancelled one
    m = sqlite3.connect(tmp_path / "mail.db")
    rows = m.execute("SELECT to_addrs, COUNT(*) FROM mail_messages GROUP BY to_addrs ORDER BY 1").fetchall()
    assert rows == [(json.dumps([f"rfq+{v}@vendors.sandbox.invalid"]), 1) for v in ["V-A", "V-B", "V-C"]], rows
    assert {t for t, _ in SEEN} == set(registry()[SERVER])  # every tool was exercised and validated
    assert sum(1 for _, sc in SEEN if sc["status"] == "ERROR") >= 7
