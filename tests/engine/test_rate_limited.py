"""#29: a provider usage limit (LlmRateLimited, via the specialist's retryable envelope) PARKS the node until reset_at
without consuming an attempt and never ends FAILED; past a bound it opens a HITL ticket instead."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

import pytest
from amber_harness.clock import SimClock, iso
from amber_harness.context import ConnectorRateLimited
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import _ok, specialist_usage
from amber_harness.store import HarnessStore
from amber_specialist_common.llm import LlmRateLimited, Pricing

pytestmark = pytest.mark.anyio


def rate_limit_envelope(reset_at) -> dict:
    """What a specialist returns for LlmRateLimited (see amber_connectors_sdk.tools: UPSTREAM_ERROR, retryable)."""
    e = LlmRateLimited("You've hit your 5-hour limit", reset_at)
    return {"status": "ERROR", "error": {"code": "UPSTREAM_ERROR", "message": e.message, "retryable": True}}


class Limited:
    """A specialist call that is rate limited ``times`` times (reset_at = clock.now + 1h), then succeeds."""

    node_type, version, side_effecting = "test.limited", "0", False

    def __init__(self, clock: SimClock, times: int, with_reset: bool = True) -> None:
        self.clock, self.times, self.with_reset, self.calls = clock, times, with_reset, 0

    async def run(self, ctx, params):
        self.calls += 1
        if self.calls <= self.times:
            reset = self.clock.now() + timedelta(hours=1) if self.with_reset else None
            _ok("mcp-bid-leveler", "extract_quote", rate_limit_envelope(reset))
        return {"ok": True}


async def make(tmp_path, handler, clock):
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, "test.limited": handler},
                 connectors={}, clock=clock, retry_base_seconds=0.01)
    await eng.start()
    job_id, _ = await eng.create_job(goal_text="rate limit test", client_request_id="req-rate-limit-0001",
                                     goal_spec={"job_type": "generic", "objective": "t"})
    await eng.submit_plan(job_id, {"nodes": [{"id": "n", "type": "test.limited", "params": {}, "max_attempts": 1}]})
    return eng, job_id


def events(tmp_path, kind):
    return [json.loads(p) for (p,) in sqlite3.connect(tmp_path / "harness.db").execute(
        "SELECT payload FROM event_log WHERE event_type=?", (kind,))]


def test_envelope_maps_to_connector_rate_limited_with_reset_at():
    clock = SimClock()
    reset = clock.now() + timedelta(hours=2)
    with pytest.raises(ConnectorRateLimited) as ei:
        _ok("s", "t", rate_limit_envelope(reset))
    assert ei.value.reset_at == reset
    with pytest.raises(ConnectorRateLimited) as ei:  # no parseable time: reset_at None
        _ok("s", "t", rate_limit_envelope(None))
    assert ei.value.reset_at is None


async def test_parks_until_reset_at_twice_then_succeeds_without_consuming_attempts(tmp_path):
    clock = SimClock()
    handler = Limited(clock, times=2)
    eng, job_id = await make(tmp_path, handler, clock)
    try:
        await eng.run_until_quiescent()
        assert handler.calls == 1 and (await eng.job_state(job_id))["status"] != "FAILED"
        first = events(tmp_path, "NODE_RETRY_SCHEDULED")[-1]
        assert first["rate_limited"] is True and first["retry_at"] == iso(clock.now() + timedelta(hours=1))
        await eng.run_until_quiescent()
        assert handler.calls == 1  # not due yet: nothing runs before reset_at
        clock.advance(hours=1)
        await eng.run_until_quiescent()
        assert handler.calls == 2
        clock.advance(hours=1)
        await eng.run_until_quiescent()
        assert handler.calls == 3 and (await eng.job_state(job_id))["status"] == "SUCCEEDED"
        assert len(events(tmp_path, "NODE_RETRY_SCHEDULED")) == 2 and events(tmp_path, "NODE_FAILED") == []
        # max_attempts was 1 and the node was claimed 3 times: the attempts were refunded
        assert sqlite3.connect(tmp_path / "harness.db").execute(
            "SELECT attempt FROM dag_nodes WHERE node_id='n'").fetchone()[0] == 1
    finally:
        await eng.close()


async def test_unknown_reset_uses_default_backoff_and_still_never_fails(tmp_path):
    clock = SimClock()
    handler = Limited(clock, times=1, with_reset=False)
    eng, job_id = await make(tmp_path, handler, clock)
    try:
        await eng.run_until_quiescent()
        assert events(tmp_path, "NODE_RETRY_SCHEDULED")[-1]["rate_limited"] is True
        clock.advance(seconds=5)
        await eng.run_until_quiescent()
        assert (await eng.job_state(job_id))["status"] == "SUCCEEDED" and events(tmp_path, "NODE_FAILED") == []
    finally:
        await eng.close()


async def test_bounded_parks_open_a_ticket_instead_of_failing(tmp_path):
    clock = SimClock()
    handler = Limited(clock, times=10**6)
    eng, job_id = await make(tmp_path, handler, clock)
    eng.rate_limit_max_parks = 2
    try:
        for _ in range(6):
            await eng.run_until_quiescent()
            clock.advance(hours=1, seconds=1)
        st = await eng.job_state(job_id)
        assert st["status"] == "WAITING_HUMAN" and len(st["open_hitl"]) == 1
        assert events(tmp_path, "NODE_FAILED") == [] and len(events(tmp_path, "NODE_RETRY_SCHEDULED")) == 2
    finally:
        await eng.close()


async def test_reset_more_than_24h_away_opens_a_ticket_immediately(tmp_path):
    clock = SimClock()

    class Far(Limited):
        async def run(self, ctx, params):
            _ok("s", "t", rate_limit_envelope(self.clock.now() + timedelta(hours=30)))

    eng, job_id = await make(tmp_path, Far(clock, 1), clock)
    try:
        await eng.run_until_quiescent()
        st = await eng.job_state(job_id)
        assert st["status"] == "WAITING_HUMAN" and events(tmp_path, "NODE_FAILED") == []
    finally:
        await eng.close()


def test_specialist_usage_keeps_cost_basis_and_cost_unavailable():
    from amber_specialist_common.llm import LlmUsage
    u = LlmUsage(calls=1, input_tokens=5, output_tokens=2, models=["unpriced"], subscription=True)
    got = specialist_usage({"warnings": [{"code": "LLM_USAGE", "message": ", ".join(
        f"{k}={v}" for k, v in Pricing.default().telemetry(u).items())}]})
    assert got["cost_unavailable"] is True and got["cost_basis"] == "SUBSCRIPTION (imputed at list API price)"
    assert "cost_usd" not in got
