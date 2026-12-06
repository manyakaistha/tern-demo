"""E3 (#37) amber.mcp.v1 interop compatibility suite: capability discovery, fail-closed scoped service tokens
(registry routing AND inbound ASGI middleware), specialist registry (schema validation, health probes, circuit
breaker) and trace_id propagation into structured logs. All in-process; no network, no live services.

Run: uv run --all-packages python -m pytest evals/test_e3_mcp_interop.py -m "not live" -p no:cacheprovider
"""
from __future__ import annotations

import json
import logging

import anyio
import pytest
from amber_connectors_sdk.protocols import (
    CAPABILITY_CATALOG, PERMISSION_BY_SIDE_EFFECT, PROTOCOL_HEADER, PROTOCOL_VERSION, SIDE_EFFECTS,
)
from amber_connectors_sdk.registry import (
    InteropError, ServiceTokenVerifier, SpecialistManifest, SpecialistRegistry, SpecialistTool, TraceContext,
    contract_capability_manifest, outbound_headers,
)
from amber_specialist_common.interop import ScopedServiceAuth, current_trace, outbound_trace_headers, traced
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

READ, DRAFT, SEND, COMMIT = (PERMISSION_BY_SIDE_EFFECT[k] for k in SIDE_EFFECTS)
TOK_ALL, TOK_READ, TOK_NONE = "tok-all-AAAA", "tok-read-BBBB", "tok-nothing-CCCC"


def verifier(clock=lambda: 1000.0) -> ServiceTokenVerifier:
    v = ServiceTokenVerifier(clock)
    v.add_token(TOK_ALL, name="orchestrator", scopes={READ, DRAFT, SEND, COMMIT, "amber.mcp.discover"})
    v.add_token(TOK_READ, name="reader", scopes={READ})
    v.add_token("tok-expired-DDDD", name="old", scopes={READ}, expires_at=999.0)
    v.add_token(TOK_NONE, name="nothing", scopes=set())
    return v


def bearer(tok: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", **extra}


OBJ = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"], "additionalProperties": False}
OUT = {"type": "object", "properties": {"y": {"type": "integer"}}, "required": ["y"]}


def manifest(name="spec-a", **tool_kw) -> SpecialistManifest:
    tools = (SpecialistTool("double", OBJ, OUT, **tool_kw),
             SpecialistTool("send_it", OBJ, OUT, side_effect="external_send", idempotency="key_required",
                            reconcile_tool="double"))
    return SpecialistManifest(name, "1.2.0", tools)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


async def good(tool, args, trace):
    return {"y": args["x"] * 2}


async def _wrap(coro):
    return await coro


def run(coro):
    return anyio.run(_wrap, coro)


# ------------------------------------------------------------------------------ discovery (feature 56)
def test_contract_manifest_covers_every_tool_with_versioned_metadata():
    m = contract_capability_manifest()
    assert m["protocol"] == PROTOCOL_VERSION == "amber.mcp.v1" and m["compatibility_rules"]
    assert m["undeclared"] == [], f"contract tools lacking a capability declaration: {m['undeclared']}"
    n = sum(len(v) for v in m["servers"].values())
    assert n == len(CAPABILITY_CATALOG) >= 40  # no catalog entry for a non-contract tool either
    for tools in m["servers"].values():
        for t in tools:
            assert t["side_effect"] in SIDE_EFFECTS and t["required_permission"] == PERMISSION_BY_SIDE_EFFECT[t["side_effect"]]
            assert t["idempotency"] in ("natural", "key_required", "none")
            assert t["supports_reconciliation"] == (t["reconcile_tool"] is not None)
            assert len(t["input_schema_sha256"]) == len(t["output_schema_sha256"]) == 64
            if t["side_effect"] != "read_only":
                assert t["idempotency"] == "key_required"
            if t["reconcile_tool"]:  # reconcile target exists on the same server and is read-only
                tgt = CAPABILITY_CATALOG[(t["server"], t["reconcile_tool"])]
                assert tgt.side_effect == "read_only"
    by = {(t["server"], t["tool"]): t for ts in m["servers"].values() for t in ts}
    assert by[("mcp-email", "send_email")]["side_effect"] == "external_send"
    assert by[("mcp-email", "send_email")]["reconcile_tool"] == "lookup_send"
    assert by[("mcp-erp", "void_po")]["side_effect"] == "commit"
    assert by[("mcp-bid-leveler", "level_bids")]["side_effect"] == "read_only"


def test_registry_discovery_lists_specialists_versions_health_and_requires_scope():
    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest(), good)
        d = reg.discover(bearer(TOK_ALL))
        assert d["protocol"] == "amber.mcp.v1"
        (s,) = d["specialists"]
        assert s["name"] == "spec-a" and s["version"] == "1.2.0" and s["health"]["routable"] is True
        assert {t["tool"]: t["required_permission"] for t in s["tools"]} == {"double": READ, "send_it": SEND}
        for hdr in (None, bearer("nope"), bearer(TOK_READ)):
            with pytest.raises(InteropError) as e:
                reg.discover(hdr)
            assert e.value.code in ("UNAUTHENTICATED", "INSUFFICIENT_SCOPE")
    run(go())


# ------------------------------------------------------------------------------ auth fail-closed (feature 57)
@pytest.mark.parametrize("hdrs,code", [
    (None, "UNAUTHENTICATED"),
    ({}, "UNAUTHENTICATED"),
    ({"Authorization": "Bearer"}, "UNAUTHENTICATED"),
    ({"Authorization": "Basic abc"}, "UNAUTHENTICATED"),
    ({"Authorization": "Bearer wrong"}, "UNAUTHENTICATED"),
    (bearer("tok-expired-DDDD"), "UNAUTHENTICATED"),
    (bearer(TOK_NONE), "INSUFFICIENT_SCOPE"),
    (bearer(TOK_READ), None),  # read scope is enough for the read tool
])
def test_route_read_tool_negative_auth(hdrs, code):
    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest(), good)
        if code is None:
            assert (await reg.route("spec-a", "double", {"x": 2}, headers=hdrs)).result == {"y": 4}
            return
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 2}, headers=hdrs)
        assert e.value.code == code and e.value.to_dict()["trace_id"]
    run(go())


def test_under_scoped_token_cannot_call_side_effecting_tool_and_handler_never_runs():
    calls = []

    async def h(tool, args, trace):
        calls.append(tool)
        return {"y": 1}

    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest(), h)
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "send_it", {"x": 1}, headers=bearer(TOK_READ))
        assert e.value.code == "INSUFFICIENT_SCOPE" and calls == []
        await reg.route("spec-a", "send_it", {"x": 1}, headers=bearer(TOK_ALL))
        assert calls == ["send_it"]
    run(go())


def test_no_verifier_means_nothing_is_routable_and_unknown_targets_need_auth_first():
    async def go():
        reg = SpecialistRegistry(None)
        await reg.register(manifest(), good)
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
        assert e.value.code == "UNAUTHENTICATED"
        reg2 = SpecialistRegistry(verifier())
        with pytest.raises(InteropError) as e:  # existence of a specialist is not revealed unauthenticated
            await reg2.route("ghost", "t", {}, headers=None)
        assert e.value.code == "UNAUTHENTICATED"
        with pytest.raises(InteropError) as e:
            await reg2.route("ghost", "t", {}, headers=bearer(TOK_READ))
        assert e.value.code == "UNKNOWN_SPECIALIST"
    run(go())


def test_protocol_version_mismatch_is_refused_and_audience_enforced():
    async def go():
        v = ServiceTokenVerifier()
        v.add_token("aud-tok", name="x", scopes={READ}, audience="other-service")
        reg = SpecialistRegistry(v, audience="spec-a")
        await reg.register(manifest(), good)
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer("aud-tok"))
        assert e.value.code == "UNAUTHENTICATED"
        reg2 = SpecialistRegistry(verifier())
        await reg2.register(manifest(), good)
        with pytest.raises(InteropError) as e:
            await reg2.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL, **{PROTOCOL_HEADER: "amber.mcp.v9"}))
        assert e.value.code == "UNSUPPORTED_PROTOCOL"
        ok = await reg2.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL, **{PROTOCOL_HEADER: PROTOCOL_VERSION}))
        assert ok.result == {"y": 2}
    run(go())


def test_outbound_headers_fail_closed_when_under_scoped_or_tokenless():
    t = TraceContext.new()
    h = outbound_headers("secret", {READ}, READ, t)
    assert h["Authorization"] == "Bearer secret" and h[PROTOCOL_HEADER] == PROTOCOL_VERSION and h["x-amber-trace-id"] == t.trace_id
    with pytest.raises(InteropError) as e:
        outbound_headers("secret", {READ}, SEND, t)
    assert e.value.code == "INSUFFICIENT_SCOPE"
    with pytest.raises(InteropError) as e:
        outbound_headers("", {READ}, READ, t)
    assert e.value.code == "UNAUTHENTICATED"


def test_bad_scope_names_rejected_at_token_registration():
    with pytest.raises(ValueError):
        ServiceTokenVerifier().add_token("t", name="n", scopes={"amber.mcp.superuser"})
    with pytest.raises(ValueError):
        ServiceTokenVerifier().add_token(" t", name="n", scopes={READ})


# ------------------------------------------------------------------------------ registry validation / health (feature 58)
def test_invalid_schema_or_manifest_rejected_with_event():
    async def go():
        reg = SpecialistRegistry(verifier())
        bad_out = SpecialistManifest("bad", "1", (SpecialistTool("t", OBJ, {"type": "no-such-type"}),))
        with pytest.raises(InteropError) as e:
            await reg.register(bad_out, good)
        assert e.value.code == "REGISTRATION_REJECTED" and "invalid JSON Schema" in e.value.message
        mutating_no_key = SpecialistManifest("bad2", "1", (SpecialistTool("t", OBJ, OUT, side_effect="commit"),))
        with pytest.raises(InteropError):
            await reg.register(mutating_no_key, good)
        wrong_proto = SpecialistManifest("bad3", "1", manifest().tools, protocol="amber.mcp.v0")
        with pytest.raises(InteropError):
            await reg.register(wrong_proto, good)
        assert [e.kind for e in reg.events] == ["registration_rejected"] * 3
        assert reg.discover(bearer(TOK_ALL))["specialists"] == []  # none were registered -> none routable
    run(go())


def test_failed_readiness_blocks_routing_until_recovery_and_emits_events():
    state = {"ready": False}

    async def ready():
        return state["ready"]

    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest(), good, readiness=ready)
        assert [e.kind for e in reg.events] == ["health_degraded"]
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
        assert e.value.code == "SPECIALIST_UNHEALTHY" and e.value.retryable
        await reg.check_health()
        assert [e.kind for e in reg.events] == ["health_degraded"]  # still degraded: no duplicate event
        state["ready"] = True
        h = await reg.check_health()
        assert h["spec-a"]["routable"] and reg.events[-1].kind == "health_recovered"
        assert (await reg.route("spec-a", "double", {"x": 3}, headers=bearer(TOK_ALL))).result == {"y": 6}
    run(go())


def test_liveness_failure_and_crashing_probe_are_unhealthy():
    async def dead():
        return False

    async def boom():
        raise RuntimeError("x")

    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest("a"), good, liveness=dead)
        await reg.register(manifest("b"), good, readiness=boom)
        h = reg.health()
        assert not h["a"]["routable"] and not h["b"]["routable"]
        assert h["a"]["last_error"] == "liveness probe failed" and "RuntimeError" in h["b"]["last_error"]
    run(go())


def test_invalid_input_rejected_before_handler_and_invalid_output_blocked():
    seen = []

    async def bad_out(tool, args, trace):
        seen.append(args)
        return {"y": "not-an-int"}

    async def go():
        reg = SpecialistRegistry(verifier())
        await reg.register(manifest(), bad_out)
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": "str"}, headers=bearer(TOK_ALL))
        assert e.value.code == "INVALID_INPUT" and seen == []
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 1, "extra": 1}, headers=bearer(TOK_ALL))
        assert e.value.code == "INVALID_INPUT"
        with pytest.raises(InteropError) as e:
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
        assert e.value.code == "OUTPUT_SCHEMA_VIOLATION" and seen == [{"x": 1}]  # output NOT returned to the caller
        assert [e.kind for e in reg.events] == ["output_schema_violation"]
    run(go())


def test_circuit_breaker_opens_then_half_opens_then_closes():
    clock, mode = Clock(), {"fail": True}

    async def flaky(tool, args, trace):
        if mode["fail"]:
            raise ConnectionError("down")
        return {"y": 1}

    async def go():
        reg = SpecialistRegistry(verifier(), clock=clock, failure_threshold=2, cooldown_s=10)
        await reg.register(manifest(), flaky)
        for _ in range(2):
            with pytest.raises(InteropError) as e:
                await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
            assert e.value.code == "SPECIALIST_ERROR"
        assert reg.health()["spec-a"]["breaker"] == "open" and [e.kind for e in reg.events] == ["breaker_open"]
        with pytest.raises(InteropError) as e:  # open: handler not even called
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
        assert e.value.code == "CIRCUIT_OPEN" and not reg.health()["spec-a"]["routable"]
        clock.t = 11
        assert reg.health()["spec-a"]["breaker"] == "half_open"
        with pytest.raises(InteropError):  # trial fails -> re-opens
            await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))
        assert reg.health()["spec-a"]["breaker"] == "open"
        clock.t, mode["fail"] = 30, False
        assert (await reg.route("spec-a", "double", {"x": 1}, headers=bearer(TOK_ALL))).result == {"y": 1}
        assert reg.health()["spec-a"]["breaker"] == "closed"
    run(go())


# ------------------------------------------------------------------------------ trace propagation (feature 58)
def test_trace_id_propagates_inbound_to_specialist_to_logs_and_back(caplog):
    caplog.set_level(logging.INFO, logger="amber.interop")
    TID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    seen = {}

    @traced
    async def handler(tool, args, trace):
        seen["trace"], seen["ctx"], seen["out_hdrs"] = trace, current_trace(), outbound_trace_headers()
        return {"y": 1}

    reg = SpecialistRegistry(verifier())
    anyio.run(_wrap, reg.register(manifest(), handler))

    async def endpoint(request: Request):
        try:
            r = await reg.route("spec-a", "double", {"x": 1}, headers=dict(request.headers))
        except InteropError as e:
            return JSONResponse(e.to_dict(), status_code=400)
        return JSONResponse({"trace_id": r.trace.trace_id, "span": r.trace.span_id})

    app = Starlette(routes=[Route("/c", endpoint, methods=["POST"])])
    client = TestClient(app)
    resp = client.post("/c", headers=bearer(TOK_ALL, **{"x-amber-trace-id": TID, "x-amber-span-id": "caller01"}))
    assert resp.status_code == 200 and resp.json()["trace_id"] == TID
    assert seen["trace"].trace_id == TID and seen["ctx"] == seen["trace"]
    assert seen["trace"].parent_span_id is not None  # a child of the inbound span
    assert seen["out_hdrs"]["x-amber-trace-id"] == TID  # specialist's own outbound calls continue the trace
    logs = [json.loads(r.getMessage()) for r in caplog.records if r.name == "amber.interop"]
    assert {r["event"] for r in logs} >= {"interop.call_start", "interop.call_ok"}
    assert all(r["trace_id"] == TID for r in logs) and len({r["span_id"] for r in logs}) >= 1
    # failures carry the trace id too, and a request without one gets a fresh trace
    bad = client.post("/c", headers=bearer(TOK_NONE, **{"x-amber-trace-id": TID}))
    assert bad.json()["code"] == "INSUFFICIENT_SCOPE" and bad.json()["trace_id"] == TID
    fresh = client.post("/c", headers=bearer(TOK_ALL)).json()["trace_id"]
    assert fresh != TID and len(fresh) == 32


def test_malformed_trace_header_is_not_trusted():
    for bad in ("", "short", "bad id with spaces!!", "x" * 200):
        t = TraceContext.from_headers({"x-amber-trace-id": bad})
        assert t.trace_id != bad and len(t.trace_id) == 32


# ------------------------------------------------------------------------------ inbound middleware (feature 57)
def _jsonrpc(name):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}


def _mw_client(server="mcp-email"):
    seen = {}

    async def endpoint(request: Request):
        seen["body"] = await request.json()
        seen["trace"] = current_trace()
        return JSONResponse({"ok": True})

    app = ScopedServiceAuth(Starlette(routes=[Route("/mcp", endpoint, methods=["POST", "GET"])]), verifier(),
                            server_name=server)
    return TestClient(app), seen


def test_inbound_middleware_fails_closed_per_tool_scope():
    c, seen = _mw_client()
    r = c.post("/mcp", json=_jsonrpc("lookup_send"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED" and r.headers["www-authenticate"] == "Bearer"
    assert "body" not in seen  # app never reached
    assert c.post("/mcp", json=_jsonrpc("lookup_send"), headers=bearer("bad")).status_code == 401
    r = c.post("/mcp", json=_jsonrpc("send_email"), headers=bearer(TOK_READ))
    assert r.status_code == 403 and r.json()["error"]["code"] == "INSUFFICIENT_SCOPE" and "body" not in seen
    r = c.post("/mcp", json=_jsonrpc("not_a_declared_tool"), headers=bearer(TOK_ALL))
    assert r.status_code == 403 and "body" not in seen  # undeclared tool: denied even for the all-scope token
    r = c.post("/mcp", json=[_jsonrpc("lookup_send"), _jsonrpc("send_email")], headers=bearer(TOK_READ))
    assert r.status_code == 403  # a batch is only as permitted as its most privileged call
    r = c.post("/mcp", content=b"{not json", headers=bearer(TOK_ALL))
    assert r.status_code == 400 and "body" not in seen
    r = c.post("/mcp", json=_jsonrpc("lookup_send"), headers=bearer(TOK_ALL, **{PROTOCOL_HEADER: "amber.mcp.v2"}))
    assert r.status_code == 400 and r.json()["error"]["code"] == "UNSUPPORTED_PROTOCOL"


def test_inbound_middleware_allows_scoped_call_replays_body_and_binds_trace():
    c, seen = _mw_client()
    TID = "0123456789abcdef0123456789abcdef"
    r = c.post("/mcp", json=_jsonrpc("lookup_send"), headers=bearer(TOK_READ, **{"x-amber-trace-id": TID}))
    assert r.status_code == 200 and seen["body"]["params"]["name"] == "lookup_send"  # body replayed intact
    assert r.headers["x-amber-trace-id"] == TID and seen["trace"].trace_id == TID
    r = c.post("/mcp", json=_jsonrpc("send_email"), headers=bearer(TOK_ALL))
    assert r.status_code == 200
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=bearer(TOK_NONE))
    assert r.status_code == 200  # non-tool-call methods need authentication only
    assert current_trace() is None  # context var reset after the request
