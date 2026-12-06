"""#54: the amberd REST surfaces Mission Control needs (reconcile, project scope, attachments, owner, notifications,
completion counts), persisted and authorised SERVER-SIDE.

Everything drives the REAL ``build_api`` + ``build_server`` + ``Engine`` + real SQLite files through the ASGI app
(``httpx2.ASGITransport``, as ``test_e8_workspace_api`` does: Starlette's ``TestClient`` would run the app on its own event
loop, away from the Engine started on the test's loop). With ``IdentityAuth`` in front, the real principal / role / project
checks run. No provider is contacted: the only "provider" is an in-process connector that counts its sends.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import httpx2
import pytest
from amber_harness import ledger
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amberd import rest
from amberd.auth import IdentityAuth, engine_scope_resolver
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from mcp_notifications.notifier import NotificationLog

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_effects, email_effect  # noqa: E402
from test_e1_enterprise_auth import Clock, build_ids, hdr  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.anyio
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"


def new_engine(tmp: Path, connectors: dict | None = None) -> Engine:
    return Engine(HarnessStore(tmp / "harness.db"), handlers=dict(BUILTIN_HANDLERS), connectors=connectors or {},
                  pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)


def sql(db: Path, q: str, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(q, a).fetchall()
    finally:
        c.close()


async def until(fn, timeout: float = 15.0):
    end = asyncio.get_running_loop().time() + timeout
    while True:
        v = fn()
        if v:
            return v
        assert asyncio.get_running_loop().time() < end, "condition not reached"
        await asyncio.sleep(0.05)


async def mk_job(eng: Engine, name: str) -> str:
    job, _ = await eng.create_job(goal_text=f"job {name}", client_request_id=f"req-{name}-0001",
                                  goal_spec={"job_type": "generic", "objective": name})
    return job


async def seed_ledger(eng: Engine, job: str, key: str, status: str, *, node: str = "n1", connector: str = "email",
                      action: str = "send_email", ref: str | None = None, response: str | None = None,
                      at: str = "2026-01-01T00:00:00Z") -> None:
    def _t(c):
        c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status,external_ref,"
                  "response_json,committed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (key, job, node, connector, action, "h" + key, status, ref, response,
                   at if status == "COMMITTED" else None))
    await eng.store.tx(_t)


# ============================================================================================ plain (no auth) world
class W:
    pass


@pytest.fixture
async def w(tmp_path):
    w = W()
    w.tmp, w.db = tmp_path, tmp_path / "harness.db"
    w.engine = new_engine(tmp_path)
    await w.engine.start()
    w.server = build_server(w.engine, templates={}, servers_cfg=[])
    w.notif_path = tmp_path / "notifications.db"
    w.nlog = NotificationLog(w.notif_path)
    w.app = mount_api(w.server.streamable_http_app(host="127.0.0.1"),
                      build_api(w.engine, w.server, notifications=w.notif_path))
    w.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=w.app), base_url="http://t", timeout=30)
    yield w
    await w.http.aclose()
    await w.engine.close()
    w.nlog.close()


async def test_project_scope_persists_on_create_and_is_filtered_in_sql(w):
    body = lambda n: {"goal_text": f"Get quotes for the Level {n} fire doors and recommend an award",  # noqa: E731
                      "client_request_id": f"proj-compose-000{n}"}
    a = (await w.http.post("/api/jobs", json=body(1), headers={"X-Amber-Project": "alpha"})).json()["result"]["job_id"]
    b = (await w.http.post("/api/jobs", json={**body(2), "project_ref": "beta"})).json()["result"]["job_id"]
    c = (await w.http.post("/api/jobs", json=body(3))).json()["result"]["job_id"]
    # the replayed create (same client_request_id) cannot re-home the job
    again = await w.http.post("/api/jobs", json=body(1), headers={"X-Amber-Project": "beta"})
    assert again.json()["result"]["job_id"] == a
    assert sql(w.tmp / "amberd_workspace.db", "SELECT job_id, project_id FROM job_projects ORDER BY job_id") == sorted(
        [(a, "alpha"), (b, "beta"), (c, "default")])
    ids = lambda r: sorted(j["job_id"] for j in r.json()["jobs"])  # noqa: E731
    assert ids(await w.http.get("/api/jobs")) == sorted([a, b, c])
    assert ids(await w.http.get("/api/jobs", params={"project": "alpha"})) == [a]
    assert ids(await w.http.get("/api/jobs", params={"project": "beta"})) == [b]
    assert ids(await w.http.get("/api/jobs", params={"project": "default"})) == [c]
    assert ids(await w.http.get("/api/jobs", params={"project": "nope"})) == []
    assert (await w.http.get("/api/jobs", params={"project": "bad project!"})).status_code == 422
    assert {j["job_id"]: j["project_id"] for j in (await w.http.get("/api/jobs")).json()["jobs"]} == {a: "alpha", b: "beta", c: "default"}
    # next-actions and reconciliation take the same filter (each composed job opened a MISSING_INFO/plan ticket or none)
    await seed_ledger(w.engine, a, "k_a", "UNKNOWN_OUTCOME")
    await seed_ledger(w.engine, b, "k_b", "UNKNOWN_OUTCOME")
    rec = lambda p: w.http.get("/api/workspace/reconciliation", params={"project": p} if p else {})  # noqa: E731
    assert [i["idem_key"] for i in (await rec(None)).json()["items"]] == ["k_a", "k_b"]
    assert [i["idem_key"] for i in (await rec("alpha")).json()["items"]] == ["k_a"]
    assert [i["idem_key"] for i in (await rec("beta")).json()["items"]] == ["k_b"]
    assert (await rec("default")).json()["items"] == []
    na_all = (await w.http.get("/api/workspace/next-actions")).json()
    for p, job in (("alpha", a), ("beta", b), ("default", c)):
        na = (await w.http.get("/api/workspace/next-actions", params={"project": p})).json()
        assert {i["job_id"] for i in na["items"]} <= {job} and na["total"] == len([i for i in na_all["items"] if i["job_id"] == job])


async def test_shared_artifacts_are_visible_only_to_jobs_that_read_them(w):
    j1, j2 = await mk_job(w.engine, "one"), await mk_job(w.engine, "two")
    shared = "sha256:" + "ab" * 32

    def _t(c):
        c.execute("INSERT INTO artifacts(artifact_id,job_id,kind,logical_name,revision,mime_type,byte_size,uri) VALUES"
                  " (?,NULL,'SOURCE_SPEC','spec:26 23 00','A','text/plain',1,'file://x')", (shared,))
        c.execute("INSERT INTO dag_nodes(job_id,node_id,node_type,status,params,plan_version) VALUES (?,?,?,?,?,1)",
                  (j2, "reader", "derive", "SUCCEEDED", "{}"))
        c.execute("INSERT INTO node_reads(job_id,node_id,read_kind,read_key,version_ref) VALUES (?,?,?,?,?)",
                  (j2, "reader", "ARTIFACT", "spec:26 23 00", shared))
    await w.engine.store.tx(_t)
    one = (await w.http.get(f"/api/jobs/{j1}/artifacts")).json()["artifacts"]
    two = (await w.http.get(f"/api/jobs/{j2}/artifacts")).json()["artifacts"]
    assert one == [] and [a["artifact_id"] for a in two] == [shared]


# ---------------------------------------------------------------------------------------------------- attachments
def up(w, job, name, data, ctype=None):
    return w.http.post(f"/api/jobs/{job}/attachments", files={"file": (name, data, ctype or "application/octet-stream")})


async def test_attachment_upload_stores_one_artifact_and_blob_for_exactly_that_job(w):
    j1, j2 = await mk_job(w.engine, "one"), await mk_job(w.engine, "two")
    r = await up(w, j1, "Quote V-A.pdf", PDF, "application/pdf")
    sha = hashlib.sha256(PDF).hexdigest()
    assert r.status_code == 201, r.text
    assert r.json()["artifact_id"] == "sha256:" + sha and r.json()["sha256"] == sha
    assert (r.json()["filename"], r.json()["content_type"], r.json()["bytes"]) == ("Quote V-A.pdf", "application/pdf", len(PDF))
    rows = sql(w.db, "SELECT artifact_id, job_id, kind, logical_name, mime_type, byte_size FROM artifacts")
    assert rows == [("sha256:" + sha, j1, "SOURCE_PDF", "attachment:Quote V-A.pdf", "application/pdf", len(PDF))]
    assert w.engine.store.blobs.get("sha256:" + sha) == PDF  # content-addressed blob, hash re-verified on read
    assert [a["artifact_id"] for a in (await w.http.get(f"/api/jobs/{j1}/artifacts")).json()["artifacts"]] == ["sha256:" + sha]
    assert (await w.http.get(f"/api/jobs/{j2}/artifacts")).json()["artifacts"] == []
    blob = await w.http.get(f"/api/artifacts/sha256:{sha}/blob")
    assert blob.status_code == 200 and blob.content == PDF
    # the specialists' read path (ctx.read_artifact -> latest_artifact) sees it under its logical name
    from amber_harness import core
    seen = await w.engine.store.read(lambda c: core.latest_artifact(c, j1, "attachment:Quote V-A.pdf"))
    assert seen and seen["artifact_id"] == "sha256:" + sha
    assert sql(w.db, "SELECT COUNT(*) FROM event_log WHERE job_id=? AND event_type='ARTIFACT_INGESTED'", j1) == [(1,)]
    # same bytes again: no second artifact row
    assert (await up(w, j1, "Quote V-A.pdf", PDF, "application/pdf")).json()["duplicate"] is True
    assert sql(w.db, "SELECT COUNT(*) FROM artifacts") == [(1,)]
    # every allowlisted type is accepted with its canonical content type
    for name, data, ctype in (("sheet.xlsx", b"PK\x03\x04zzz", None), ("m.eml", b"Subject: hi\r\n\r\nbody", "message/rfc822"),
                              ("n.txt", b"notes", "text/plain"), ("p.png", b"\x89PNG\r\n\x1a\nzz", "image/png"),
                              ("p.jpg", b"\xff\xd8\xff\xe0zz", "image/jpeg")):
        ok = await up(w, j1, name, data, ctype)
        assert ok.status_code == 201, (name, ok.text)


async def test_attachment_upload_rejects_bad_type_mismatch_oversize_and_empty(w, monkeypatch):
    j = await mk_job(w.engine, "one")
    bad = await up(w, j, "payload.exe", b"MZ\x90\x00")
    assert bad.status_code == 415 and bad.json()["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
    assert (await up(w, j, "doc.pdf", PDF, "text/html")).status_code == 415  # declared type contradicts the extension
    assert (await up(w, j, "fake.pdf", b"<html>not a pdf</html>", "application/pdf")).status_code == 415  # magic bytes
    assert (await up(w, j, "fake.png", b"GIF89a", "image/png")).status_code == 415
    assert (await up(w, j, "bin.txt", b"\xff\xfe\x00\x01")).status_code == 415  # not UTF-8 text
    assert (await up(w, j, "empty.txt", b"")).status_code == 422
    assert (await w.http.post(f"/api/jobs/{j}/attachments", json={"a": 1})).status_code == 422  # not multipart
    assert (await up(w, "job_missing", "a.txt", b"x")).status_code == 404
    monkeypatch.setattr(rest, "MAX_ATTACHMENT_BYTES", 1000)
    big = await up(w, j, "big.pdf", b"%PDF-" + b"0" * 1000, "application/pdf")
    assert big.status_code == 413 and big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert sql(w.db, "SELECT COUNT(*) FROM artifacts WHERE job_id=?", j) == [(0,)]


# ---------------------------------------------------------------------------------------------------- owner
async def test_owner_assignment_persists_and_surfaces_in_job_detail_and_sources(w):
    j = await mk_job(w.engine, "one")
    assert (await w.http.get(f"/api/jobs/{j}/owner")).json()["owner_principal_id"] is None
    put = await w.http.put(f"/api/jobs/{j}/owner", json={"owner_principal_id": "user_123", "assigned_by": "lead"})
    assert put.status_code == 200 and put.json()["owner_principal_id"] == "user_123" and put.json()["assigned_by"] == "lead"
    assert sql(w.tmp / "amberd_workspace.db", "SELECT job_id, owner_principal_id FROM job_owners") == [(j, "user_123")]
    detail = (await w.http.get(f"/api/jobs/{j}")).json()
    assert detail["owner_principal_id"] == "user_123" and detail["owner"]["assigned_by"] == "lead"
    assert [x["owner_principal_id"] for x in (await w.http.get("/api/jobs")).json()["jobs"]] == ["user_123"]
    assert (await w.http.get("/api/workspace/sources")).json()["sources"]["assignments"] == "live"
    assert (await w.http.put(f"/api/jobs/{j}/owner", json={"owner_principal_id": 7})).status_code == 422
    assert (await w.http.put(f"/api/jobs/{j}/owner", json={"owner_principal_id": None})).json()["owner_principal_id"] is None
    assert sql(w.tmp / "amberd_workspace.db", "SELECT COUNT(*) FROM job_owners") == [(0,)]
    assert (await w.http.put("/api/jobs/job_missing/owner", json={"owner_principal_id": "u"})).status_code == 404


# ---------------------------------------------------------------------------------------------------- completion
async def test_completion_reports_real_accepted_and_delivered_counts_from_the_ledger(w):
    j = await mk_job(w.engine, "po")
    none = (await w.http.get(f"/api/jobs/{j}/completion")).json()["states"]
    assert none["delivered"]["count"] is None and none["delivered"]["source"] == "unavailable"  # no PO evidence at all
    rows = [("c1", "create_po_draft", "PO-1", {"po_number": "PO-1"}), ("i1", "issue_po", "PO-1", {"po_number": "PO-1", "version": 1}),
            ("a1", "record_supplier_ack", "PO-1", {"po_number": "PO-1", "status": "ACCEPTED"}),
            ("d1", "record_delivery", "PO-1", {"po_number": "PO-1", "state": "DELIVERED"}),
            ("c2", "create_po_draft", "PO-2", {"po_number": "PO-2"}), ("i2", "issue_po", "PO-2", {"po_number": "PO-2", "version": 1}),
            ("a2", "record_supplier_ack", "PO-2", {"po_number": "PO-2", "status": "ACCEPTED"}),
            ("c3", "create_po_draft", "PO-3", {"po_number": "PO-3"}), ("i3", "issue_po", "PO-3", {"po_number": "PO-3", "version": 1})]
    for n, (key, action, ref, resp) in enumerate(rows):  # commit order is the evidence order
        await seed_ledger(w.engine, j, key, "COMMITTED", node=f"n_{key}", connector="erp", action=action, ref=ref,
                          response=json.dumps(resp), at=f"2026-01-01T00:00:{n:02d}Z")
    comp = (await w.http.get(f"/api/jobs/{j}/completion")).json()
    assert comp["states"]["accepted"] == {"count": 2, "source": "ledger", "of": 3}  # PO-1 (delivered) and PO-2
    assert comp["states"]["delivered"] == {"count": 1, "source": "ledger", "of": 3}  # only PO-1
    assert {p["po_number"]: p["reached"] for p in comp["purchase_orders"]} == {"PO-1": "DELIVERED", "PO-2": "ACCEPTED", "PO-3": "ISSUED"}
    assert comp["states"]["issued"]["source"] == "ledger"


# ---------------------------------------------------------------------------------------------------- notifications
async def test_notifications_read_the_persisted_log_filtered_by_project_and_are_unavailable_without_one(w, tmp_path):
    a = (await w.http.post("/api/jobs", json={"goal_text": "Get quotes for the Level 1 fire doors and recommend an award",
                                              "client_request_id": "notif-compose-0001"}, headers={"X-Amber-Project": "alpha"})).json()["result"]["job_id"]
    b = await mk_job(w.engine, "other")
    for key, state in ((f"{a}:HITL_OPENED:h1", "SENT"), (f"{b}:HITL_OPENED:h2", "UNKNOWN"), (f"{a}:JOB_SUCCEEDED:-", "NOT_SENT")):
        assert w.nlog.claim(key, "slack")
        w.nlog.finish(key, state, ref="1700.1" if state == "SENT" else None, detail=None if state == "SENT" else "x")
    allr = (await w.http.get("/api/workspace/notifications")).json()
    assert allr["source"] == "live" and sorted(i["transition_key"] for i in allr["items"]) == sorted(
        [f"{a}:HITL_OPENED:h1", f"{b}:HITL_OPENED:h2", f"{a}:JOB_SUCCEEDED:-"])
    mine = (await w.http.get("/api/workspace/notifications", params={"project": "alpha"})).json()
    assert sorted(i["transition_key"] for i in mine["items"]) == sorted([f"{a}:HITL_OPENED:h1", f"{a}:JOB_SUCCEEDED:-"])
    sent = [i for i in mine["items"] if i["state"] == "SENT"][0]
    assert (sent["job_id"], sent["event"], sent["channel"], sent["ref"]) == (a, "HITL_OPENED", "slack", "1700.1")
    assert (await w.http.get("/api/workspace/notifications", params={"project": "default"})).json()["items"][0]["job_id"] == b
    bare = build_api(w.engine, w.server)  # nothing wired
    c2 = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=bare), base_url="http://t")
    try:
        r = (await c2.get("/workspace/notifications")).json()
        assert r["source"] == "unavailable" and r["items"] == []
        assert (await c2.get("/workspace/sources")).json()["sources"]["notifications"] == "unavailable"
    finally:
        await c2.aclose()


# ============================================================================================ reconcile (real engine loop)
class UnknownSend(Exception):
    outcome_unknown = True  # the request left, the answer was lost: ledger parks UNKNOWN_OUTCOME and never re-sends


class FlakyMail:
    """First send is lost in flight; nothing proves delivery or non-delivery. Counts every provider send."""

    name = "email"

    def __init__(self) -> None:
        self.acts, self.released, self.release_calls = 0, False, []

    async def act(self, action, args, *, idempotency_key, mode):
        self.acts += 1
        if self.acts == 1:
            raise UnknownSend("gateway timeout after the request left")
        return {"external_ref": "<resent@x>", "message_id": "<resent@x>"}

    async def lookup(self, action, *, idempotency_key):
        return None

    async def probe(self, action, *, idempotency_key):
        return {"state": "NEVER_SENT" if self.released else "UNKNOWN"}

    async def operator_release(self, action, *, idempotency_key, operator, note):
        self.released = True
        self.release_calls.append((operator, note))


@pytest.fixture
async def rw(tmp_path):
    r = W()
    r.tmp, r.db, r.mail = tmp_path, tmp_path / "harness.db", FlakyMail()
    r.engine = new_engine(tmp_path, {"email": r.mail})
    await r.engine.start()
    r.job = await mk_job(r.engine, "reconcile")
    await r.engine.submit_plan(r.job, {"nodes": [{"id": "notice", "type": "email.send",
                                                  "params": {"to_addrs": ["v@x.example"], "subject": "RFQ"}}], "edges": []})
    await approve_effects(r.engine, r.job, [email_effect(["v@x.example"], "RFQ", "")], for_node="notice")
    r.stop = asyncio.Event()
    r.loop = asyncio.create_task(r.engine.run_forever(r.stop))
    r.server = build_server(r.engine, templates={}, servers_cfg=[])
    app = mount_api(r.server.streamable_http_app(host="127.0.0.1"), build_api(r.engine, r.server))
    r.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", timeout=30)
    r.row = await until(lambda: sql(r.db, "SELECT idem_key, status FROM idempotency_ledger WHERE status='UNKNOWN_OUTCOME'")
                        and sql(r.db, "SELECT hitl_id FROM hitl_requests WHERE trigger_type='IRREVERSIBLE_ACTION' AND status='OPEN'"
                                " AND title LIKE 'Reconcile%'"))
    r.key = sql(r.db, "SELECT idem_key FROM idempotency_ledger")[0][0]
    yield r
    await r.http.aclose()
    r.stop.set()
    await r.loop
    await r.engine.close()


def ledger_row(r):
    return sql(r.db, "SELECT status, external_ref FROM idempotency_ledger WHERE idem_key=?", r.key)[0]


async def test_unknown_outcome_row_is_listed_with_its_ticket_and_no_invented_provider_evidence(rw):
    [item] = (await rw.http.get("/api/workspace/reconciliation")).json()["items"]
    assert item["idem_key"] == rw.key and item["status"] == "UNKNOWN_OUTCOME"
    assert item["provider_evidence"] is None  # the ledger holds no receipt for it
    assert item["interruption"]["reason"].startswith("UNKNOWN_OUTCOME") and item["reconcile"]["status"] == "OPEN"
    assert rw.mail.acts == 1


async def test_reconcile_delivered_resolves_the_ticket_commits_the_row_and_sends_nothing(rw):
    url = f"/api/jobs/{rw.job}/ledger/{rw.key}/reconcile"
    assert (await rw.http.post(url, json={"outcome": "maybe"})).status_code == 422
    assert (await rw.http.post(url, json={"outcome": "delivered"})).status_code == 422  # a verified provider ref is required
    assert (await rw.http.post(f"/api/jobs/{rw.job}/ledger/nope/reconcile", json={"outcome": "delivered", "external_ref": "x"})).status_code == 404
    assert ledger_row(rw) == ("UNKNOWN_OUTCOME", None) and rw.mail.acts == 1  # refused requests changed nothing
    r = await rw.http.post(url, json={"outcome": "delivered", "external_ref": "<seen-in-sent@x>", "comment": "found in Sent items",
                                      "resolved_by": "forged"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == "hitl" and body["settled"] is True and body["hitl"]["status"] == "APPROVED"
    assert body["row"]["status"] == "COMMITTED" and body["row"]["external_ref"] == "<seen-in-sent@x>"
    assert body["row"]["provider_evidence"]["external_ref"] == "<seen-in-sent@x>"
    assert ledger_row(rw) == ("COMMITTED", "<seen-in-sent@x>")
    assert sql(rw.db, "SELECT status FROM hitl_requests WHERE title LIKE 'Reconcile%'") == [("APPROVED",)]
    await until(lambda: sql(rw.db, "SELECT status FROM jobs") == [("SUCCEEDED",)])  # the woken node finished on the COMMITTED row
    assert rw.mail.acts == 1 and rw.mail.release_calls == []  # NEVER re-sent, no provider call of any kind
    assert sql(rw.tmp / "amberd_workspace.db", "SELECT outcome, external_ref, comment, path FROM reconcile_notes") == [
        ("delivered", "<seen-in-sent@x>", "found in Sent items", "hitl")]
    again = await rw.http.post(url, json={"outcome": "delivered", "external_ref": "<x>"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "CONFLICT"  # not UNKNOWN_OUTCOME any more


async def test_reconcile_not_delivered_releases_the_row_and_the_engine_resends_exactly_once(rw):
    r = await rw.http.post(f"/api/jobs/{rw.job}/ledger/{rw.key}/reconcile", json={"outcome": "not_delivered", "comment": "Sent is empty"})
    assert r.status_code == 200, r.text
    assert r.json()["hitl"]["status"] == "APPROVED" and r.json()["path"] == "hitl"
    await until(lambda: ledger_row(rw)[0] == "COMMITTED")
    assert ledger_row(rw)[1] == "<resent@x>" and rw.mail.acts == 2  # the single re-dispatch is the engine's, under the same key
    assert len(rw.mail.release_calls) == 1
    await until(lambda: sql(rw.db, "SELECT status FROM jobs") == [("SUCCEEDED",)])


async def test_reconcile_without_an_open_ticket_applies_ledger_resolve_unknown_directly(rw):
    other = await mk_job(rw.engine, "no-ticket")
    await seed_ledger(rw.engine, other, "k_direct", "UNKNOWN_OUTCOME", node="nx")
    sends = rw.mail.acts
    r = await rw.http.post(f"/api/jobs/{other}/ledger/k_direct/reconcile", json={"outcome": "delivered", "external_ref": "<m@x>"})
    assert r.status_code == 200 and r.json()["path"] == "ledger" and r.json()["hitl"] is None
    assert sql(rw.db, "SELECT status, external_ref FROM idempotency_ledger WHERE idem_key='k_direct'") == [("COMMITTED", "<m@x>")]
    assert rw.mail.acts == sends
    # a key that belongs to another job cannot be reconciled through this job's URL
    cross = await rw.http.post(f"/api/jobs/{other}/ledger/{rw.key}/reconcile", json={"outcome": "delivered", "external_ref": "<m@x>"})
    assert cross.status_code == 404 and ledger_row(rw) == ("UNKNOWN_OUTCOME", None)


# ============================================================================================ IdentityAuth world
class Iso:
    pass


@pytest.fixture
async def iso(tmp_path):
    st = Iso()
    st.tmp, st.db = tmp_path, tmp_path / "harness.db"
    st.ids = ids = build_ids(Clock())
    st.engine = new_engine(tmp_path)
    await st.engine.start()
    st.jobs = {}
    for name, (tenant, project) in {"A1": ("tA", "pA1"), "A2": ("tA", "pA2"), "B1": ("tB", "pB1")}.items():
        st.jobs[name] = await mk_job(st.engine, name)
        ids.store.register_resource("job", st.jobs[name], tenant, project)
        await seed_ledger(st.engine, st.jobs[name], f"k_{name}", "UNKNOWN_OUTCOME", node=f"n_{name}")
    st.shared = "sha256:" + "cd" * 32

    def _t(c):  # a shared (job_id NULL) artifact only A1 has read, plus one artifact private to each job
        c.execute("INSERT INTO artifacts(artifact_id,job_id,kind,logical_name,revision,mime_type,byte_size,uri) VALUES"
                  " (?,NULL,'SOURCE_SPEC','spec:shared','A','text/plain',1,'file://x')", (st.shared,))
        c.execute("INSERT INTO dag_nodes(job_id,node_id,node_type,status,params,plan_version) VALUES (?,?,?,?,?,1)",
                  (st.jobs["A1"], "reader", "derive", "SUCCEEDED", "{}"))
        c.execute("INSERT INTO node_reads(job_id,node_id,read_kind,read_key,version_ref) VALUES (?,?,?,?,?)",
                  (st.jobs["A1"], "reader", "ARTIFACT", "spec:shared", st.shared))
    await st.engine.store.tx(_t)
    st.nlog = NotificationLog(tmp_path / "notifications.db")
    for name in ("A1", "A2", "B1"):
        key = f"{st.jobs[name]}:HITL_OPENED:h"
        st.nlog.claim(key, "slack")
        st.nlog.finish(key, "SENT", ref="1")
    server = build_server(st.engine, templates={}, servers_cfg=[])
    inner = mount_api(server.streamable_http_app(host="127.0.0.1"),
                      build_api(st.engine, server, identity_store=ids.store, notifications=tmp_path / "notifications.db"))
    app = IdentityAuth(inner, store=ids.store, authorizer=ids.az, scope_resolver=engine_scope_resolver(ids.store, st.engine))
    st.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", timeout=60)
    yield st
    await st.http.aclose()
    await st.engine.close()
    st.nlog.close()


async def test_two_projects_never_leak_through_jobs_reconciliation_notifications_or_artifacts(iso):
    i, jobs = iso.ids, iso.jobs
    get = lambda who, path, **kw: iso.http.get(path, headers=hdr(who[1]), **kw)  # noqa: E731
    jids = lambda r: sorted(j["job_id"] for j in r.json()["jobs"])  # noqa: E731
    # un-filtered lists are scoped to the principal's projects
    assert jids(await get(i.alice, "/api/jobs")) == [jobs["A1"]] and jids(await get(i.bob, "/api/jobs")) == [jobs["B1"]]
    assert jids(await get(i.root_a, "/api/jobs")) == sorted([jobs["A1"], jobs["A2"]])
    # ?project= is authorised by the principal's read right on THAT project: other tenant's / no-role projects are 403
    assert jids(await get(i.alice, "/api/jobs", params={"project": "pA1"})) == [jobs["A1"]]
    for path in ("/api/jobs", "/api/workspace/reconciliation", "/api/workspace/next-actions", "/api/workspace/notifications"):
        for who, proj in ((i.alice, "pA2"), (i.alice, "pB1"), (i.bob, "pA1"), (i.alice, "default"), (i.audrey, "pA2")):
            r = await get(who, path, params={"project": proj})
            assert r.status_code == 403 and "items" not in r.json() and "jobs" not in r.json(), (path, proj)
        assert (await iso.http.get(path, params={"project": "pA1"})).status_code == 401
    assert jids(await get(i.root_a, "/api/jobs", params={"project": "pA2"})) == [jobs["A2"]]  # tenant-wide admin may pick either
    # reconciliation: rows of the other project/tenant never appear, filtered or not
    rec = lambda who, **kw: get(who, "/api/workspace/reconciliation", **kw)  # noqa: E731
    assert [x["job_id"] for x in (await rec(i.alice)).json()["items"]] == [jobs["A1"]]
    assert [x["job_id"] for x in (await rec(i.bob)).json()["items"]] == [jobs["B1"]]
    assert [x["job_id"] for x in (await rec(i.root_a, params={"project": "pA2"})).json()["items"]] == [jobs["A2"]]
    assert sorted(x["job_id"] for x in (await rec(i.root_a)).json()["items"]) == sorted([jobs["A1"], jobs["A2"]])
    assert [x["project_id"] for x in (await rec(i.alice)).json()["items"]] == ["pA1"]
    # notifications
    nt = lambda who, **kw: get(who, "/api/workspace/notifications", **kw)  # noqa: E731
    assert [x["job_id"] for x in (await nt(i.alice)).json()["items"]] == [jobs["A1"]]
    assert [x["job_id"] for x in (await nt(i.bob)).json()["items"]] == [jobs["B1"]]
    assert [x["job_id"] for x in (await nt(i.root_a, params={"project": "pA2"})).json()["items"]] == [jobs["A2"]]
    # artifacts: a shared (job_id NULL) row is visible only to the job that read it; the direct job reads stay tenant-scoped
    assert [a["artifact_id"] for a in (await get(i.alice, f"/api/jobs/{jobs['A1']}/artifacts")).json()["artifacts"]] == [iso.shared]
    assert (await get(i.root_a, f"/api/jobs/{jobs['A2']}/artifacts")).json()["artifacts"] == []
    assert (await get(i.bob, f"/api/jobs/{jobs['A1']}/artifacts")).status_code == 404
    assert (await get(i.alice, f"/api/jobs/{jobs['B1']}/artifacts")).status_code == 404


async def test_reconcile_owner_and_upload_are_authorised_per_role_and_project_and_attributed_to_the_credential(iso):
    i, jobs = iso.ids, iso.jobs
    rec = lambda who, name, body=None: iso.http.post(  # noqa: E731
        f"/api/jobs/{jobs[name]}/ledger/k_{name}/reconcile", json=body or {"outcome": "delivered", "external_ref": "<m@x>"}, headers=hdr(who[1]))
    assert (await rec(i.audrey, "A1")).status_code == 403  # read-only auditor
    assert (await rec(i.alice, "A1")).status_code == 403  # operator: no approve right
    assert (await rec(i.amy, "A2")).status_code == 403  # approver of pA1 only
    assert (await rec(i.bob, "A1")).status_code == 404  # other tenant: uniform not-found
    assert sql(iso.db, "SELECT status FROM idempotency_ledger WHERE idem_key='k_A1'") == [("UNKNOWN_OUTCOME",)]
    ok = await rec(i.amy, "A1", {"outcome": "delivered", "external_ref": "<m@x>", "resolved_by": "forged-admin"})
    assert ok.status_code == 200 and ok.json()["row"]["status"] == "COMMITTED", ok.text
    assert ok.json()["resolved_by"] == f"user:{i.amy[0]}"  # the credential, not the body, names the operator
    # owner: approve-level, validated against the job's tenant
    owner = lambda who, name, body: iso.http.put(f"/api/jobs/{jobs[name]}/owner", json=body, headers=hdr(who[1]))  # noqa: E731
    assert (await owner(i.alice, "A1", {"owner_principal_id": i.alice[0]})).status_code == 403
    assert (await owner(i.audrey, "A1", {"owner_principal_id": i.alice[0]})).status_code == 403
    assert (await owner(i.amy, "A1", {"owner_principal_id": i.bob[0]})).status_code == 422  # a principal of another tenant
    assert (await owner(i.amy, "A1", {"owner_principal_id": "user_nobody"})).status_code == 422
    set_ = await owner(i.amy, "A1", {"owner_principal_id": i.alice[0], "assigned_by": "forged"})
    assert set_.status_code == 200 and set_.json()["owner_principal_id"] == i.alice[0] and set_.json()["assigned_by"] == f"user:{i.amy[0]}"
    seen = await iso.http.get(f"/api/jobs/{jobs['A1']}", headers=hdr(i.audrey[1]))
    assert seen.json()["owner_principal_id"] == i.alice[0] and seen.json()["project_id"] == "pA1"
    assert (await iso.http.get(f"/api/jobs/{jobs['A1']}/owner", headers=hdr(i.bob[1]))).status_code == 404
    # upload: operator may write in their project only; the artifact belongs to exactly that job
    upl = lambda who, name, data=PDF: iso.http.post(  # noqa: E731
        f"/api/jobs/{jobs[name]}/attachments", files={"file": ("q.pdf", data, "application/pdf")}, headers=hdr(who[1]))
    assert (await upl(i.audrey, "A1")).status_code == 403
    assert (await upl(i.alice, "A2")).status_code == 403
    assert (await upl(i.bob, "A1")).status_code == 404
    r = await upl(i.alice, "A1")
    assert r.status_code == 201, r.text
    assert sql(iso.db, "SELECT job_id, kind FROM artifacts WHERE artifact_id=?", r.json()["artifact_id"]) == [(jobs["A1"], "SOURCE_PDF")]
    # the route-specific body cap (per-file cap + overhead) still bounds the upload
    huge = await upl(i.alice, "A1", b"%PDF-" + b"0" * 8_500_000)
    assert huge.status_code == 413 and huge.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    # an ordinary JSON route still has the 1 MB cap
    big = await iso.http.post(f"/api/jobs/{jobs['A1']}/steer", content=b"{" + b" " * 1_100_000 + b"}", headers=hdr(i.alice[1]))
    assert big.status_code == 413


async def test_quarantine_actions_resolve_a_project_once_the_gmail_lookup_is_passed(iso):
    from amberd.auth import identity_auth_from_env
    seen = {}

    def qproject(qid: str):
        seen["qid"] = qid
        return "pA1"

    app = identity_auth_from_env(lambda *a: None, {"AMBER_IDENTITY_DB": ":memory:"}, iso.engine, store=iso.ids.store, quarantine_project=qproject)
    assert await app.scope_resolver("quarantine", "7") == ("tA", "pA1") and seen == {"qid": "7"}
