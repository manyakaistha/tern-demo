"""R-35: every specialist call leaves a durable record, even when the process dies mid-call.

A real slow ``mcp-doc-parser`` (it holds ``parse_email`` while a flag file exists) is called by a real amberd. amberd is
SIGKILLed while that call is in flight, the specialist is released, and amberd restarts on the same database. Predicate:
the ``MCP_CALL_STARTED`` row exists; on boot it is marked INTERRUPTED (a span plus an ``MCP_CALL_INTERRUPTED`` event); the
retry is a separate completed span; the interrupted attempt carries no usage and no cost, so it is not counted as paid.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc  # noqa: E402
from test_connectors_harness import rows as _rows  # noqa: E402
from test_wave2_procurement_e2e import World, approve, receive, start_job, submit_context, ticket  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


def rows(db, sql, *a, attempts: int = 50):
    """``rows`` that rides out a just-killed writer: on Windows its WAL/-shm can stay locked for a moment and a read then
    fails with ``disk I/O error``. Bounded retry on that error only; the query and every assertion are unchanged."""
    for n in range(attempts):
        try:
            return _rows(db, sql, *a)
        except sqlite3.OperationalError:
            if n == attempts - 1:
                raise
            time.sleep(0.1)


async def poll(predicate, *, what: str, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (got := predicate()):
            return got
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


async def test_kill_mid_call_leaves_started_row_marked_interrupted_and_retry_is_separate(tmp_path):
    flag = tmp_path / "hold_parse_email"
    flag.write_text("hold")
    with ExitStack() as cleanup:
        world = World(tmp_path, cleanup)
        slow = ServerProc("test_r1_call_trace", tmp_path, ["--blob-dir", str(world.blobs)],
                          env={"PYTHONPATH": str(ROOT / "evals"), "R35_HOLD_FLAG": str(flag)})
        world.start_specialists(doc_parser=slow)
        endpoint = world.start_amberd()
        async with Client(endpoint) as c:
            job = await start_job(c, request_id="r35-kill")
            await submit_context(c, job)
            await approve(c, await ticket(c, world, job, "Approve RFQs"))
            await receive(c, job, "V-A", "email_VA_quote.eml")

        def in_flight():
            return rows(world.harness,
                        "SELECT json_extract(payload,'$.span_id'), node_id FROM event_log WHERE event_type='MCP_CALL_STARTED'"
                        " AND json_extract(payload,'$.tool')='parse_email'")
        [(killed_span, node)] = await poll(in_flight, what="the parse_email call to start")
        assert node == "quote:V-A"
        assert not rows(world.harness, "SELECT 1 FROM telemetry_spans WHERE span_id=?", killed_span), "no span while in flight"

        hard_kill(world.amberd_proc.proc.pid)
        assert world.amberd_proc.proc.wait(10) == HARD_KILL_RETURNCODE
        world.amberd_proc.log.close()
        # the crash left a STARTED row and no span, no completion
        assert not rows(world.harness, "SELECT 1 FROM telemetry_spans WHERE span_id=?", killed_span)
        assert not rows(world.harness, "SELECT 1 FROM event_log WHERE event_type='MCP_CALL_INTERRUPTED'")

        flag.unlink()  # the specialist answers fast from now on
        world.amberd_proc.start()  # same db, blobs and config: boot recovery runs

        done = await poll(lambda: rows(world.harness, "SELECT 1 FROM dag_nodes WHERE job_id=? AND node_id='quote:V-A'"
                                                      " AND status='SUCCEEDED'", job), what="quote:V-A to finish on the retry")
        assert done
        # the STARTED row is marked interrupted: an INTERRUPTED span under the same id and an event caused by the start
        [(status, cost, attrs, kind)] = rows(world.harness, "SELECT status,cost_usd,attrs,span_kind FROM telemetry_spans"
                                                            " WHERE span_id=?", killed_span)
        assert (status, cost, kind) == ("INTERRUPTED", 0, "MCP_CALL")
        assert json.loads(attrs)["interrupted"] is True and "specialist_usage" not in json.loads(attrs)
        [(seq_started,)] = rows(world.harness, "SELECT seq FROM event_log WHERE event_type='MCP_CALL_STARTED'"
                                               " AND json_extract(payload,'$.span_id')=?", killed_span)
        assert rows(world.harness, "SELECT causation_seq FROM event_log WHERE event_type='MCP_CALL_INTERRUPTED'"
                                   " AND json_extract(payload,'$.span_id')=?", killed_span) == [(seq_started,)]
        # the retry is a separate record: a new STARTED row and a completed span that carries its usage channel
        retried = rows(world.harness, "SELECT s.span_id, s.status, s.attrs FROM telemetry_spans s WHERE s.node_id='quote:V-A'"
                                      " AND s.name='mcp-doc-parser/parse_email' AND s.span_id<>?", killed_span)
        assert retried and all(r[1] == "OK" and "specialist_usage" in json.loads(r[2]) for r in retried)
        assert all(rows(world.harness, "SELECT 1 FROM event_log WHERE event_type='MCP_CALL_STARTED'"
                                       " AND json_extract(payload,'$.span_id')=?", r[0]) for r in retried)
        # every STARTED has exactly one span now (completed or interrupted); nothing is left dangling
        assert not rows(world.harness, "SELECT 1 FROM event_log e WHERE e.event_type='MCP_CALL_STARTED' AND NOT EXISTS"
                                       " (SELECT 1 FROM telemetry_spans s WHERE s.span_id=json_extract(e.payload,'$.span_id'))"
                                       " AND e.seq < (SELECT MAX(seq) FROM event_log WHERE event_type='MCP_CALL_INTERRUPTED')")
        # not counted as paid: the interrupted attempt adds no specialist usage and no span cost to the job
        from amberd.rest import economics_of
        spans = [{"trace_id": t, "span_kind": k, "name": n, "duration_ms": d, "model": None, "input_tokens": 0,
                  "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": cst,
                  "attrs": json.loads(a)}
                 for t, k, n, d, cst, a in rows(world.harness, "SELECT trace_id,span_kind,name,duration_ms,cost_usd,attrs"
                                                               " FROM telemetry_spans")]
        interrupted = [s for s in spans if s["attrs"].get("interrupted")]
        assert len(interrupted) == 1 and interrupted[0]["cost_usd"] == 0
        assert economics_of(spans)["cost_per_run"]["total_usd"] == economics_of(
            [s for s in spans if not s["attrs"].get("interrupted")])["cost_per_run"]["total_usd"]


if __name__ == "__main__":
    from mcp_doc_parser.service import Service
    from mcp_doc_parser.server import build_server
    import os

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve"])
    parser.add_argument("--blob-dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    hold = Path(os.environ["R35_HOLD_FLAG"])
    real_load = Service.load

    async def slow_load(self, artifact_id, kind, *rest):
        while kind == "eml" and hold.exists():  # a slow specialist: parse_email does not return until released
            await asyncio.sleep(0.05)
        return await real_load(self, artifact_id, kind, *rest)

    Service.load = slow_load
    asyncio.run(build_server(args.blob_dir).run_streamable_http_async(host="127.0.0.1", port=args.port))
