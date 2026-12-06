"""Wave 4: the Mission Control read API + SSE over a REAL engine, store, blob store and uvicorn app.

One in-process world: real ``HarnessStore`` + ``Engine`` + ``SandboxMail`` (a real ledgered side effect), the real
inbound ``amber-computer`` MCP server and the real ``BearerAuth`` wrapper, served by uvicorn on an ephemeral port.
Writes (approve) must travel through the registered MCP tool, so a stale nonce is refused by the engine itself.
The fixture PDFs are test inputs only; nothing in the runtime reads ``fixtures/``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import sqlite3
import sys
from pathlib import Path

import httpx2
import pytest
import uvicorn
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amberd.auth import BearerAuth
from amberd.rest import build_api, mount_api, percentile, summarize
from amberd.server import build_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_effects, email_effect  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RENDERED = ROOT / "fixtures/rendered"
TOKEN = "mission-control-test-token"
pytestmark = pytest.mark.anyio


class Evidence:
    """A node that reads a quote PDF and returns an envelope-shaped output citing a span on page 1."""

    node_type, version, side_effecting = "test.evidence", "0", False

    async def run(self, ctx, params):
        a = await ctx.read_artifact("quote:V-A")
        async with ctx.engine.spans.span(ctx.job_id, "LLM", "anthropic.messages", node_id=ctx.node_id,
                                         parent_span_id=ctx.span.span_id) as sp:
            sp.add_llm_usage(ctx.engine.pricing, "claude-sonnet-5-5", input_tokens=1000, output_tokens=500)
        return {"revision": a.revision, "citations": [{
            "citation_id": "cit_" + "0123456789abcdef", "artifact_id": a.artifact_id, "anchor_type": "PDF_SPAN",
            "page": 1, "bbox": [72.0, 100.0, 260.0, 118.0], "quoted_text": "Lead time", "verified": True,
            "verifier": "exact"}]}


def pdf(name: str) -> dict:
    import base64
    return {"logical_name": "quote:V-A", "kind": "SOURCE_PDF", "mime_type": "application/pdf",
            "content_b64": base64.b64encode((RENDERED / name).read_bytes()).decode(),
            "revision": "B" if "revB" in name else "A"}


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.db = tmp / "harness.db"

    def sql(self, q: str, *a):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(q, a).fetchall()
        finally:
            c.close()

    async def api(self, method: str, path: str, **kw) -> httpx2.Response:
        return await self.http.request(method, self.base + path, **kw)

    async def job_state(self):
        return await self.engine.job_state(self.job)


@pytest.fixture
async def world(tmp_path):
    w = World(tmp_path)
    mail = SandboxMail(tmp_path / "mail.db")
    handlers = {**BUILTIN_HANDLERS, "test.evidence": Evidence()}
    w.engine = Engine(HarnessStore(w.db), handlers=handlers, connectors={"email": mail},
                      pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)
    await w.engine.start()
    w.job, _ = await w.engine.create_job(goal_text="mission control test job", client_request_id="mc-req-0001",
                                         goal_spec={"job_type": "generic", "objective": "t"})
    await w.engine.submit_external_event(job_id=w.job, event_kind="document_uploaded", dedupe_key="a1",
                                         payload={"kind": "doc"}, artifacts=[pdf("quote_VA_northline.pdf")])
    await w.engine.submit_plan(w.job, {
        "nodes": [{"id": "evidence", "type": "test.evidence"},
                  {"id": "notice", "type": "email.send", "params": {"to_addrs": ["v@x.example"], "subject": "RFQ"}},
                  {"id": "gate", "type": "hitl.approval", "params": {"title": "Approve award"}},
                  {"id": "final", "type": "derive"}],
        "edges": [["evidence", "notice"], ["notice", "gate"], ["gate", "final"]]})
    await approve_effects(w.engine, w.job, [email_effect(["v@x.example"], "RFQ", "")], for_node="notice")  # R-28: the send is pre-approved
    await w.engine.run_until_quiescent()
    server = build_server(w.engine, templates={}, servers_cfg=[])
    app = BearerAuth(mount_api(server.streamable_http_app(host="127.0.0.1"),
                               build_api(w.engine, server, economics_dir=tmp_path / "economics")), TOKEN)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                          timeout_graceful_shutdown=2))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    w.base = f"http://127.0.0.1:{port}"
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20) as http:
        w.http = http
        yield w
    srv.should_exit = True
    await task
    await w.engine.close()
    mail.close()


async def test_auth_is_required_on_every_api_route_and_the_sse_stream(world):
    async with httpx2.AsyncClient(timeout=10) as anon:
        for path in ("/api/jobs", f"/api/jobs/{world.job}/dag", f"/api/jobs/{world.job}/stream",
                     "/api/economics/report", f"/api/jobs/{world.job}/stream?token={TOKEN}"):
            r = await anon.get(world.base + path)
            assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer", path
        r = await anon.post(world.base + "/api/hitl/x/resolve", json={})
        assert r.status_code == 401
        assert (await anon.get(world.base + "/api/jobs", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await world.api("GET", "/api/jobs")).status_code == 200


async def test_reads_match_the_database(world):
    jobs = (await world.api("GET", "/api/jobs")).json()["jobs"]
    [(status, spent, calls, seq)] = world.sql("SELECT status,spent_usd,llm_calls,last_event_seq FROM jobs")
    assert [(j["job_id"], j["status"], j["spent_usd"], j["llm_calls"], j["last_event_seq"]) for j in jobs] == [
        (world.job, status, spent, calls, seq)]
    assert status == "WAITING_HUMAN" and jobs[0]["open_hitl"] == 1 and jobs[0]["job_type"] == "generic"

    dag = (await world.api("GET", f"/api/jobs/{world.job}/dag")).json()
    assert {(n["node_id"], n["node_type"], n["status"]) for n in dag["nodes"]} == set(
        world.sql("SELECT node_id,node_type,status FROM dag_nodes"))
    assert {(e["from"], e["to"]) for e in dag["edges"]} == set(world.sql("SELECT from_node,to_node FROM dag_edges"))

    events = (await world.api("GET", f"/api/jobs/{world.job}/events", params={"limit": 3})).json()
    db_events = world.sql("SELECT seq,event_type,node_id,actor FROM event_log ORDER BY seq")
    assert [(e["seq"], e["event_type"], e["node_id"], e["actor"]) for e in events["events"]] == db_events[:3]
    assert events["next_seq"] == db_events[2][0] and events["last_seq"] == db_events[-1][0]
    for small in (0, -5):  # audit: a limit below 1 used to index an empty page (500); it is clamped to 1
        one = await world.api("GET", f"/api/jobs/{world.job}/events", params={"limit": small})
        assert one.status_code == 200 and [e["seq"] for e in one.json()["events"]] == [db_events[0][0]]
    rest = (await world.api("GET", f"/api/jobs/{world.job}/events", params={"after_seq": events["next_seq"], "limit": 1000})).json()
    assert [e["seq"] for e in events["events"] + rest["events"]] == [r[0] for r in db_events] and rest["next_seq"] is None

    ledger = (await world.api("GET", f"/api/jobs/{world.job}/ledger")).json()["entries"]
    assert [(e["idem_key"], e["action"], e["status"], e["external_ref"]) for e in ledger] == world.sql(
        "SELECT idem_key,action,status,external_ref FROM idempotency_ledger")
    assert ledger[0]["status"] == "COMMITTED" and ledger[0]["external_ref"]

    tickets = (await world.api("GET", f"/api/jobs/{world.job}/hitl")).json()
    assert [(t["hitl_id"], t["status"], t["decision_nonce"]) for t in tickets["tickets"]] == world.sql(
        "SELECT hitl_id,status,decision_nonce FROM hitl_requests ORDER BY created_at,hitl_id")

    [(aid,)] = world.sql("SELECT artifact_id FROM artifacts WHERE logical_name='quote:V-A'")
    cits = (await world.api("GET", f"/api/jobs/{world.job}/citations")).json()["citations"]
    assert len(cits) == 1
    c = cits[0]
    assert (c["artifact_id"], c["page"], c["bbox"], c["node_ids"]) == (aid, 1, [72.0, 100.0, 260.0, 118.0], ["evidence"])
    assert c["coordinate_space"] == "pdf_points_top_left" and c["blob_url"] == f"/api/artifacts/{aid}/blob"
    assert c["artifact"]["mime_type"] == "application/pdf" and c["artifact"]["revision"] == "A"

    node = (await world.api("GET", f"/api/jobs/{world.job}/nodes/evidence")).json()
    assert node["output"]["revision"] == "A" and [x["citation_id"] for x in node["citations"]] == [c["citation_id"]]
    assert {s["span_kind"] for s in node["spans"]} == {"NODE", "LLM"}
    assert (await world.api("GET", f"/api/jobs/{world.job}/nodes/nope")).status_code == 404
    assert (await world.api("GET", "/api/jobs/job_missing/dag")).status_code == 404

    tel = (await world.api("GET", f"/api/jobs/{world.job}/telemetry")).json()
    db_cost = world.sql("SELECT SUM(cost_usd) FROM telemetry_spans WHERE span_kind='LLM'")[0][0]
    assert tel["economics"]["cost_per_run"]["total_usd"] == pytest.approx(db_cost)
    assert tel["economics"]["tokens_by_model"]["claude-sonnet-5-5"]["input_tokens"] == 1000
    assert tel["economics"]["latency_ms_by_node_type"]["test.evidence"]["n"] == 1
    assert len(tel["spans"]) == world.sql("SELECT COUNT(*) FROM telemetry_spans")[0][0]
    assert (await world.api("GET", "/api/economics/report")).json() == {"present": False}


def test_percentiles_are_deterministic_python():
    assert percentile([1, 2, 3, 4, 5], 50) == 3 and percentile([1, 2, 3, 4, 5], 95) == pytest.approx(4.8)
    assert percentile([10.0], 95) == 10.0 and percentile([], 50) is None
    assert summarize([100, 200, 300, 400])["p50"] == 250.0


async def test_economics_report_endpoint_serves_the_latest_report(world):
    for name, verdict in (("run_a", "INCONCLUSIVE"), ("run_b", "MEASURED")):
        d = world.tmp / "economics" / name
        d.mkdir(parents=True)
        (d / "report.json").write_text(json.dumps({"verdict": verdict}))
        await asyncio.sleep(0.02)
    got = (await world.api("GET", "/api/economics/report")).json()
    assert got["present"] and got["report"]["verdict"] == "MEASURED" and got["run_dir"] == "run_b"


async def test_blob_download_is_hash_verified_and_never_serves_corruption(world):
    [(aid, size)] = world.sql("SELECT artifact_id, byte_size FROM artifacts WHERE logical_name='quote:V-A'")
    r = await world.api("GET", f"/api/artifacts/{aid}/blob")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert "sha256:" + hashlib.sha256(r.content).hexdigest() == aid == "sha256:" + r.headers["x-content-sha256"]
    assert len(r.content) == size and r.content == (RENDERED / "quote_VA_northline.pdf").read_bytes()
    assert (await world.api("GET", "/api/artifacts/sha256:" + "0" * 64 + "/blob")).status_code == 404
    assert (await world.api("GET", "/api/artifacts/not-a-hash/blob")).status_code == 400
    assert (await world.api("GET", f"/api/artifacts/{aid}%0A/blob")).status_code in (400, 404)  # trailing newline: rejected
    path = world.engine.store.blobs.path_for(aid)
    path.write_bytes(path.read_bytes() + b"tamper")
    bad = await world.api("GET", f"/api/artifacts/{aid}/blob")
    assert bad.status_code == 500 and "hash" in bad.json()["error"]["message"]


async def test_stale_approve_through_rest_is_refused_and_sse_streams_the_revision(world):
    old = (await world.job_state())["open_hitl"][0]
    last_seq = world.sql("SELECT MAX(seq) FROM event_log")[0][0]
    seen: list[tuple[str, dict]] = []

    async def listen():
        async with world.http.stream("GET", f"{world.base}/api/jobs/{world.job}/stream") as r:
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
            event = None
            async for line in r.aiter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    seen.append((event, json.loads(line[6:])))
                    if event == "node_status" and seen[-1][1]["changed"].get("evidence") not in (None, "SUCCEEDED"):
                        return

    listener = asyncio.create_task(listen())
    while not seen:
        await asyncio.sleep(0.05)
    assert seen[0][0] == "hello" and seen[0][1]["cursor"] == last_seq
    assert seen[0][1]["nodes"]["gate"] == "WAITING"

    r = await world.api("POST", f"/api/jobs/{world.job}/external-events", json={
        "event_kind": "document_uploaded", "dedupe_key": "b1",
        "payload": {"kind": "doc", "artifacts": [pdf("quote_VB_revB.pdf")]}})
    assert r.status_code == 200 and "evidence" in r.json()["result"]["invalidated_nodes"]
    await asyncio.wait_for(listener, 10)
    kinds = [k for k, _ in seen]
    assert "event_log" in kinds and any(d["event_type"] == "NODE_INVALIDATED" for k, d in seen if k == "event_log")
    assert [d["seq"] for k, d in seen if k == "event_log"] == sorted(d["seq"] for k, d in seen if k == "event_log")
    assert all(d["seq"] > last_seq for k, d in seen if k == "event_log")

    await world.engine.run_until_quiescent()
    tickets = (await world.api("GET", f"/api/jobs/{world.job}/hitl")).json()
    by_id = {t["hitl_id"]: t for t in tickets["tickets"]}
    assert by_id[old["hitl_id"]]["status"] == "SUPERSEDED" and by_id[old["hitl_id"]]["superseded"]
    assert not by_id[old["hitl_id"]]["actionable"] and tickets["open"] >= 1

    before = world.sql("SELECT hitl_id,status,resolved_by FROM hitl_requests ORDER BY hitl_id")
    stale = await world.api("POST", f"/api/hitl/{old['hitl_id']}/resolve", json={
        "decision_nonce": old["decision_nonce"], "decision": "approve", "resolved_by": "alpha-reviewer"})
    assert stale.status_code == 409
    assert stale.json()["status"] == "ERROR" and stale.json()["error"]["code"] == "STALE_NONCE"
    assert world.sql("SELECT hitl_id,status,resolved_by FROM hitl_requests ORDER BY hitl_id") == before

    # invalid payloads are refused by the same contract validation the MCP tool applies
    bad = await world.api("POST", f"/api/hitl/{old['hitl_id']}/resolve", json={"decision": "approve"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_INPUT"

    fresh = next(t for t in tickets["tickets"] if t["actionable"] and t["node_id"] == "gate")
    assert fresh["decision_nonce"] != old["decision_nonce"]
    ok = await world.api("POST", f"/api/hitl/{fresh['hitl_id']}/resolve", json={
        "decision_nonce": fresh["decision_nonce"], "decision": "approve", "resolved_by": "alpha-reviewer"})
    assert ok.status_code == 200 and ok.json()["result"]["status"] == "APPROVED"
    assert world.sql("SELECT status,resolved_by FROM hitl_requests WHERE hitl_id=?", fresh["hitl_id"]) == [
        ("APPROVED", "alpha-reviewer")]


def test_table_cell_bbox_comes_from_the_parsed_document_row():
    from amberd.rest import _table_cell_bbox

    doc = {"tables": [{"table_id": "t1", "rows": [
        {"row_index": 6, "page": 3, "bbox": [54.0, 138.0, 541.28, 166.0],
         "cell_bboxes": {"Description": [96.0, 138.0, 426.0, 166.0]}}]}]}
    cit = {"table_id": "t1", "row_index": 6, "page": 3, "col_key": "Description"}
    assert _table_cell_bbox(doc, cit) == [96.0, 138.0, 426.0, 166.0]
    assert _table_cell_bbox(doc, {**cit, "col_key": "Other"}) == [54.0, 138.0, 541.28, 166.0]  # falls back to the row
    assert _table_cell_bbox(doc, {**cit, "row_index": 9}) is None and _table_cell_bbox(None, cit) is None
