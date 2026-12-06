"""E8 (#42): operator-workspace REST endpoints over the same REAL engine/store/uvicorn world as the W4 tests.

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
import os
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
from amberd.identity.store import IdentityStore
from amberd.identity.vault import Keyring, Vault
from mcp_gmail.store import GmailStore
from mcp_gmail.sync import MailboxIngestor
from mcp_gmail.server import build_server as build_gmail_server
from amberd.rest import build_api, mount_api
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
    w.ids = IdentityStore(":memory:")
    t = w.ids.create_tenant("Acme Builders")
    w.tenant, w.pid = t, w.ids.create_project(t, "Alpha DC-02")
    w.vault = Vault(w.ids, Keyring({"k1": os.urandom(32)}, "k1"))
    w.gstore = GmailStore(tmp_path / "gmail.db")
    w.gserver = build_gmail_server(MailboxIngestor(w.gstore, None, None))  # type: ignore[arg-type]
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
                               build_api(w.engine, server, economics_dir=tmp_path / "economics", identity_store=w.ids, vault=w.vault,
                                         gmail_server=w.gserver)), TOKEN)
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
    w.ids.close()
    w.gstore.close()


async def get(world, path, **kw):
    r = await world.api("GET", "/api" + path, **kw)
    assert r.status_code == 200, (path, r.status_code, r.text)
    return r


async def test_sources_label_what_is_live_and_what_is_not(world):
    s = (await get(world, "/workspace/sources")).json()["sources"]
    assert s["next_actions"] == "live" and s["projects"] == "identity_store"
    assert s["quarantine"] == "live" and s["mcp_connections"] == "vault" and s["connection_health"] == "unavailable"


async def test_next_actions_queue_lists_the_open_decision(world):
    q = (await get(world, "/workspace/next-actions")).json()
    [(hid,)] = world.sql("SELECT hitl_id FROM hitl_requests WHERE status='OPEN'")
    assert q["total"] == 1 and q["items"][0]["ref"] == hid and q["items"][0]["job_id"] == world.job
    assert q["counts"] == {q["items"][0]["kind"]: 1}


async def test_projects_roles_capabilities_and_health(world):
    p = (await get(world, "/workspace/projects")).json()
    assert p["source"] == "identity_store" and [x["name"] for x in p["projects"]] == ["Alpha DC-02"]
    assert p["roles"]["auditor"] == ["read"] and "approve_action" in p["roles"]["approver"]
    cap = (await get(world, "/workspace/capabilities")).json()
    assert cap["undeclared"] == [] and "amber-computer" in cap["servers"]
    h = (await get(world, "/workspace/connections/health")).json()
    assert h["source"] == "unavailable" and h["specialists"] == {}


async def test_reconciliation_is_ledger_derived_and_quarantine_is_honestly_unavailable(world):
    assert (await get(world, "/workspace/reconciliation")).json()["items"] == []  # the only effect is COMMITTED
    q = (await get(world, "/workspace/quarantine")).json()
    assert q["source"] == "live" and q["items"] == []  # a Gmail store is configured but holds nothing quarantined


def seed_quarantine(w, project: str, n: int = 1, job_id: str | None = None) -> list[int]:
    """Insert quarantined messages straight into the durable Gmail store (what the sync worker would have written)."""
    c = w.gstore.c
    mbx = f"mbx_{project}"
    c.execute("INSERT OR IGNORE INTO connections(mailbox_id, tenant_id, project_id, mailbox_address, status, created_at, updated_at)"
              " VALUES (?,?,?,?,?,?,?)", (mbx, w.tenant, project, f"ops-{project}@acme.example", "CONNECTED", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    c.execute("INSERT OR IGNORE INTO blobs VALUES ('abc', x'00')")
    if job_id:
        c.execute("INSERT OR IGNORE INTO outbound(message_id, job_id, project_id, to_json) VALUES (?,?,?,?)",
                  (f"<out-{job_id}@x>", job_id, project, "[]"))
    ids = []
    for i in range(n):
        pid = f"p{project}{i}"
        c.execute("INSERT INTO messages VALUES (?,?,?,NULL,'INBOUND',?,NULL,'[]',?,'[]',?,?,0,'abc',1,'x','plain','v1','QUARANTINED',NULL,'UNMATCHED',?)",
                  (mbx, pid, project, f"<m{pid}@x>", "rando@elsewhere.example", f"Re: quote {i}", "2026-01-02T00:00:00Z", i + 1))
        cur = c.execute("INSERT INTO quarantine(mailbox_id, provider_message_id, project_id, reason, reasons_json, candidates_json,"
                        " evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (mbx, pid, project, "UNMATCHED_THREAD", '["UNMATCHED_THREAD"]', "[]", "{}", "2026-01-02T00:00:00Z"))
        ids.append(cur.lastrowid)
    return ids


async def test_quarantine_lists_assigns_and_dismisses_through_the_gmail_tools(world):
    q1, q2 = seed_quarantine(world, world.pid, 2, job_id=world.job)
    items = (await get(world, "/workspace/quarantine")).json()
    assert items["source"] == "live" and [i["quarantine_id"] for i in items["items"]] == [q1, q2]
    assert items["items"][0]["from"] == "rando@elsewhere.example" and items["items"][0]["reason"] == "UNMATCHED_THREAD"
    r = await world.api("POST", f"/api/workspace/quarantine/{q1}/assign", json={"job_id": world.job, "reviewer": "ops-lead"})
    assert r.status_code == 200 and r.json()["result"]["status"] == "ASSIGNED", r.text
    d = await world.api("POST", f"/api/workspace/quarantine/{q2}/dismiss", json={"reviewer": "ops-lead"})
    assert d.status_code == 200 and d.json()["result"]["status"] == "DISMISSED"
    assert (await get(world, "/workspace/quarantine")).json()["items"] == []  # only OPEN items are listed
    again = await world.api("POST", f"/api/workspace/quarantine/{q1}/dismiss", json={})
    assert again.status_code >= 400 and again.json()["status"] == "ERROR"  # already resolved: refused, not repeated
    assert world.gstore.c.execute("SELECT status, assigned_job_id, resolved_by FROM quarantine WHERE quarantine_id=?", (q1,)).fetchone()[:] == ("ASSIGNED", world.job, "ops-lead")
    assert (await world.api("POST", "/api/workspace/quarantine/abc/assign", json={})).status_code == 422
    unknown = await world.api("POST", f"/api/workspace/quarantine/9999/assign", json={"job_id": world.job})
    assert unknown.status_code == 404


async def test_remote_mcp_connect_seals_the_credential_and_check_discovers_tools_from_a_mock_server(world):
    from test_e3_remote_mcp import GOOD, MockMCP  # in-process mock Streamable-HTTP MCP; no real endpoint is contacted
    presets = (await get(world, "/workspace/mcp/presets")).json()
    assert {"gmail", "jira", "custom"} <= {p["preset_id"] for p in presets["presets"]}
    secret = GOOD
    h = {"X-Amber-Project": world.pid}
    for bad in ("http://insecure.example/mcp", "https://user:pw@host.example/mcp", "https://169.254.169.254/latest",
                "https://10.0.0.5/mcp"):
        r = await world.api("POST", "/api/workspace/mcp/connections", json={"url": bad, "credential": secret}, headers=h)
        assert r.status_code == 422 and secret not in r.text, bad
    # a credential without a project/vault is refused rather than held in plaintext
    nov = await world.api("POST", "/api/workspace/mcp/connections", json={"url": "https://x.example/mcp", "credential": secret})
    assert nov.status_code == 503 and secret not in nov.text

    mock = MockMCP().start()
    try:
        r = await world.api("POST", "/api/workspace/mcp/connections", json={"url": mock.url, "credential": secret}, headers=h)
        assert r.status_code == 201 and secret not in r.text
        conn = r.json()
        assert conn["credential_present"] is True and conn["stub"] is False and conn["health"]["state"] == "DISCONNECTED"
        # sealed in the identity store: only ciphertext at rest, and the vault returns it only to the owning project
        [(sid,)] = world.ids.conn.execute("SELECT secret_id FROM workspace_mcp_connections").fetchall()
        raw = world.ids.conn.execute("SELECT ciphertext FROM vault_secrets WHERE secret_id=?", (sid,)).fetchone()[0]
        assert secret.encode() not in bytes(raw) and world.vault.get(world.tenant, world.pid, sid) == secret.encode()
        assert secret not in json.dumps([dict(x) for x in world.ids.conn.execute("SELECT * FROM workspace_mcp_connections")], default=str)

        chk = await world.api("POST", f"/api/workspace/mcp/connections/{conn['connection_id']}/check")
        assert chk.status_code == 200 and secret not in chk.text, chk.text
        body = chk.json()
        assert body["health"]["state"] == "CONNECTED" and {"delete_it", "echo"} <= set(body["toolsets"][0]["tools"])  # mock tool set grows with E3 tests
        assert any(h.get("authorization") == f"Bearer {secret}" for h in mock.seen)  # the vault credential reached the mock
        listed = (await get(world, "/workspace/mcp/connections")).json()["connections"]
        assert [c["health"]["state"] for c in listed] == ["CONNECTED"] and secret not in json.dumps(listed)

        mock.valid_tokens.clear()  # the remote now rejects the credential
        bad = (await world.api("POST", f"/api/workspace/mcp/connections/{conn['connection_id']}/check")).json()
        assert bad["health"]["state"] == "AUTH_EXPIRED" and bad["toolsets"] == []
        # revoking the sealed secret is reported as an error state, not a 500 and not a leak
        world.vault.revoke(world.tenant, world.pid, sid)
        rev = await world.api("POST", f"/api/workspace/mcp/connections/{conn['connection_id']}/check")
        assert rev.status_code == 200 and rev.json()["health"]["state"] in ("ERROR", "AUTH_EXPIRED")
        assert (await world.api("POST", "/api/workspace/mcp/connections/mcp_nope/check")).status_code == 404
    finally:
        mock.stop()


async def test_plan_review_packets_timeline_evidence_completion_and_audit_export(world):
    pr = (await get(world, f"/jobs/{world.job}/plan-review")).json()
    assert {s["node_id"] for s in pr["steps"]} == {"evidence", "notice", "gate", "final"}
    assert {g["node_id"] for g in pr["approval_gates"]} == {"notice", "gate"} and pr["ready_to_execute"] is True

    pk = (await get(world, f"/jobs/{world.job}/approval-packets")).json()["packets"]
    [(hid, nonce)] = world.sql("SELECT hitl_id, decision_nonce FROM hitl_requests WHERE status='OPEN'")
    open_pk = [p for p in pk if p["status"] == "OPEN"]
    assert [p["hitl_id"] for p in open_pk] == [hid] and open_pk[0]["decision_nonce"] == nonce

    tl = (await get(world, f"/jobs/{world.job}/timeline")).json()["entries"]
    assert tl[0]["text"] == "Job created" and any(e["category"] == "decision" for e in tl)
    assert [e["seq"] for e in tl] == sorted(e["seq"] for e in tl) and all("_" not in e["text"].split(":")[0] for e in tl)

    ev = (await get(world, f"/jobs/{world.job}/evidence/search", params={"q": "lead"})).json()
    assert ev["total"] == 1 and ev["hits"][0]["page"] == 1 and ev["hits"][0]["bbox"] == [72.0, 100.0, 260.0, 118.0]
    assert (await get(world, f"/jobs/{world.job}/evidence/search", params={"q": "zzz-nope"})).json()["hits"] == []

    comp = (await get(world, f"/jobs/{world.job}/completion")).json()
    assert comp["states"]["issued"] == {"count": 1, "source": "ledger"} and comp["states"]["drafted"]["count"] == 0
    assert comp["states"]["delivered"]["count"] is None and comp["states"]["accepted"]["source"] == "unavailable"

    exp = await get(world, f"/jobs/{world.job}/audit-export")
    assert exp.json()["job_id"] == world.job and "attachment" in exp.headers["content-disposition"]
    md = await get(world, f"/jobs/{world.job}/audit-export", params={"format": "markdown"})
    assert md.text.startswith(f"# Proof export: {world.job}")
    assert (await world.api("GET", f"/api/jobs/{world.job}/audit-export", params={"format": "pdf"})).status_code == 422
    assert (await world.api("GET", "/api/jobs/job_missing/timeline")).status_code == 404


async def test_composer_creates_a_job_through_the_registered_tool_and_plan_review_shows_missing_info(world):
    body = {"goal_text": "Procure a rooftop unit for the data center by next month", "client_request_id": "e8-compose-0001"}
    r = await world.api("POST", "/api/jobs", json=body)
    assert r.status_code == 200, r.text
    job = r.json()["result"]["job_id"]
    again = await world.api("POST", "/api/jobs", json=body)
    assert again.json()["result"]["job_id"] == job and again.json()["result"]["created"] is False  # idempotent
    pr = (await get(world, f"/jobs/{job}/plan-review")).json()
    assert pr["goal_text"] == body["goal_text"] and pr["job_id"] == job
    assert (await world.api("POST", "/api/jobs", json={"goal_text": "x"})).status_code == 422


# =====================================================================================================================
# Tenant / project isolation of the workspace routes behind IdentityAuth (coordinator policy for #42)
# =====================================================================================================================
from amberd.auth import IdentityAuth, engine_scope_resolver  # noqa: E402
from test_e1_enterprise_auth import Clock, build_ids, hdr  # noqa: E402


class Iso:
    pass


@pytest.fixture
async def iso(tmp_path):
    st = Iso()
    st.ids = ids = build_ids(Clock())
    st.vault = Vault(ids.store, Keyring({"k1": os.urandom(32)}, "k1"))
    st.gstore = GmailStore(tmp_path / "gmail.db")
    st.gserver = build_gmail_server(MailboxIngestor(st.gstore, None, None))  # type: ignore[arg-type]
    st.engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers=dict(BUILTIN_HANDLERS), connectors={},
                       pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)
    await st.engine.start()
    st.jobs, st.q = {}, {}
    for name, (tenant, project) in {"A1": ("tA", "pA1"), "A2": ("tA", "pA2"), "B1": ("tB", "pB1")}.items():
        job, _ = await st.engine.create_job(goal_text=f"job {name}", client_request_id=f"req-{name}-0001",
                                            goal_spec={"job_type": "generic", "objective": name})
        await st.engine.submit_plan(job, {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {"title": f"Approve {name}"}}], "edges": []})
        ids.store.register_resource("job", job, tenant, project)
        st.jobs[name] = job
        st.tenant = tenant
        st.q[name] = seed_quarantine(st, project, 1, job_id=job)[0]
    await st.engine.run_until_quiescent()
    server = build_server(st.engine, templates={}, servers_cfg=[])
    inner = mount_api(server.streamable_http_app(host="127.0.0.1"),
                      build_api(st.engine, server, identity_store=ids.store, vault=st.vault, gmail_server=st.gserver))

    def qproject(qid: str) -> str | None:
        r = st.gstore.c.execute("SELECT project_id FROM quarantine WHERE quarantine_id=?", (int(qid) if qid.isdigit() else -1,)).fetchone()
        return r[0] if r else None

    app = IdentityAuth(inner, store=ids.store, authorizer=ids.az, scope_resolver=engine_scope_resolver(ids.store, st.engine, quarantine_project=qproject))
    st.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", timeout=20)
    yield st
    await st.http.aclose()
    await st.engine.close()
    st.gstore.close()


async def test_workspace_lists_are_filtered_to_the_principals_projects_and_counts_cannot_leak(iso):
    i, jobs = iso.ids, iso.jobs
    for who, mine in ((i.amy, "A1"), (i.bob, "B1")):
        na = (await iso.http.get("/api/workspace/next-actions", headers=hdr(who[1]))).json()
        assert [x["job_id"] for x in na["items"]] == [jobs[mine]] and na["total"] == 1, who
        assert sum(na["counts"].values()) == 1  # the aggregate must not reveal other tenants' items
    root = (await iso.http.get("/api/workspace/next-actions", headers=hdr(i.root_a[1]))).json()
    assert sorted(x["job_id"] for x in root["items"]) == sorted([jobs["A1"], jobs["A2"]]) and root["total"] == 2
    pr = (await iso.http.get("/api/workspace/projects", headers=hdr(i.amy[1]))).json()
    assert [x["project_id"] for x in pr["projects"]] == ["pA1"] and [t["tenant_id"] for t in pr["tenants"]] == ["tA"]
    pb = (await iso.http.get("/api/workspace/projects", headers=hdr(i.bob[1]))).json()
    assert [x["project_id"] for x in pb["projects"]] == ["pB1"] and [t["tenant_id"] for t in pb["tenants"]] == ["tB"]
    rec = (await iso.http.get("/api/workspace/reconciliation", headers=hdr(i.amy[1]))).json()
    assert rec["items"] == []
    for who, mine in ((i.alice, "pA1"), (i.bob, "pB1")):
        qs = (await iso.http.get("/api/workspace/quarantine", headers=hdr(who[1]))).json()
        assert [x["project_id"] for x in qs["items"]] == [mine], who
    assert (await iso.http.get("/api/workspace/sources", headers=hdr(i.audrey[1]))).status_code == 200
    assert (await iso.http.get("/api/workspace/capabilities", headers=hdr(i.audrey[1]))).status_code == 200
    for path in ("/api/workspace/next-actions", "/api/workspace/sources", "/api/workspace/quarantine"):
        assert (await iso.http.get(path)).status_code == 401  # no credential


async def test_connection_health_is_admin_only(iso):
    i = iso.ids
    for who in (i.alice, i.amy, i.audrey, i.pm):
        assert (await iso.http.get("/api/workspace/connections/health", headers=hdr(who[1]))).status_code == 403
    assert (await iso.http.get("/api/workspace/connections/health", headers=hdr(i.root_a[1]))).status_code == 200


async def test_quarantine_actions_need_operator_in_the_items_project_and_attribute_the_verified_actor(iso):
    i, q = iso.ids, iso.q
    post = lambda who, qid, action, body=None: iso.http.post(f"/api/workspace/quarantine/{qid}/{action}", json=body or {}, headers=hdr(who[1]))  # noqa: E731
    assert (await post(i.audrey, q["A1"], "dismiss")).status_code == 403  # read-only role
    assert (await post(i.alice, q["A2"], "dismiss")).status_code == 403  # same tenant, no role in pA2
    assert (await post(i.bob, q["A1"], "dismiss")).status_code == 404  # other tenant: uniform not-found
    assert (await post(i.alice, 99999, "dismiss")).status_code == 404
    r = await post(i.alice, q["A1"], "assign", {"job_id": iso.jobs["A1"], "reviewer": "forged-admin"})
    assert r.status_code == 200 and r.json()["result"]["status"] == "ASSIGNED", r.text
    who = iso.gstore.c.execute("SELECT resolved_by FROM quarantine WHERE quarantine_id=?", (q["A1"],)).fetchone()[0]
    assert who != "forged-admin" and who  # the credential, not the body, names the reviewer
    # an operator cannot route a message to a job of another project even in the same tenant
    cross = await post(i.root_a, q["A2"], "assign", {"job_id": iso.jobs["A1"]})
    assert cross.status_code >= 400 and iso.gstore.c.execute(
        "SELECT status FROM quarantine WHERE quarantine_id=?", (q["A2"],)).fetchone()[0] == "OPEN"


async def test_job_creation_is_scoped_to_the_header_project(iso):
    i = iso.ids
    body = {"goal_text": "Get quotes for the Level 2 fire doors and recommend an award", "client_request_id": "iso-compose-0001"}
    create = lambda who, project: iso.http.post("/api/jobs", json=body, headers={**hdr(who[1]), **({"X-Amber-Project": project} if project else {})})  # noqa: E731
    assert (await create(i.alice, "pA2")).status_code == 403  # same tenant, no role there
    assert (await create(i.alice, "pB1")).status_code == 404  # other tenant's project
    assert (await create(i.alice, None)).status_code == 404  # no project named
    assert (await create(i.audrey, "pA1")).status_code == 403  # auditor cannot operate
    assert (await create(i.bob, "pA1")).status_code == 404
    ok = await create(i.alice, "pA1")
    assert ok.status_code == 200, ok.text
    job = ok.json()["result"]["job_id"]
    assert [x["job_id"] for x in (await iso.http.get("/api/jobs", headers=hdr(i.alice[1]))).json()["jobs"] if x["job_id"] == job] == [job]
    assert job not in {x["job_id"] for x in (await iso.http.get("/api/jobs", headers=hdr(i.bob[1]))).json()["jobs"]}
    assert (await iso.http.get(f"/api/jobs/{job}/plan-review", headers=hdr(i.bob[1]))).status_code == 404


async def test_mcp_connections_are_admin_scoped_project_filtered_and_credentials_stay_sealed(iso):
    from test_e3_remote_mcp import GOOD, MockMCP
    i = iso.ids
    mock = MockMCP().start()
    try:
        body = {"url": mock.url, "credential": GOOD, "connected_by": "forged"}
        mk = lambda who, project: iso.http.post("/api/workspace/mcp/connections", json=body, headers={**hdr(who[1]), "X-Amber-Project": project})  # noqa: E731
        assert (await mk(i.alice, "pA1")).status_code == 403  # operator, not admin
        assert (await mk(i.pm, "pA1")).status_code == 403
        assert (await mk(i.bob, "pA1")).status_code == 404  # other tenant's project
        assert (await mk(i.root_a, "pB1")).status_code == 404
        r = await mk(i.root_a, "pA1")
        assert r.status_code == 201 and GOOD not in r.text
        cid = r.json()["connection_id"]
        owner = iso.ids.store.conn.execute("SELECT owner_user_id FROM vault_secrets").fetchone()[0]
        assert owner != "forged"  # attribution is the verified actor
        check = lambda who: iso.http.post(f"/api/workspace/mcp/connections/{cid}/check", headers=hdr(who[1]))  # noqa: E731
        assert (await check(i.alice)).status_code == 403
        assert (await check(i.bob)).status_code == 404
        ok = await check(i.root_a)
        assert ok.status_code == 200 and ok.json()["health"]["state"] == "CONNECTED" and GOOD not in ok.text
        assert [c["connection_id"] for c in (await iso.http.get("/api/workspace/mcp/connections", headers=hdr(i.alice[1]))).json()["connections"]] == [cid]
        assert (await iso.http.get("/api/workspace/mcp/connections", headers=hdr(i.bob[1]))).json()["connections"] == []
        audit = json.dumps([dict(x) for x in iso.ids.store.conn.execute("SELECT * FROM audit_actors")], default=str)
        assert GOOD not in audit
    finally:
        mock.stop()
