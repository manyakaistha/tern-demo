"""The judge-readable job story, built from a REAL connected run (scripts/reliability_demo.py: two SIGKILLs, an in-flight
reminder reconciled after restart, a superseded award whose replay is refused, a redelivered email, a specialist outage
and a final DRAFT PO). Nothing is mocked: the story is read from the files the demo leaves behind."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest
from amber_harness.engine import Engine
from amber_harness.store import HarnessStore
from amber_harness.story import JOURNAL_NAME, build_story
from amberd.auth import BearerAuth
from amberd.rest import build_api, mount_api
from amberd.server import build_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    out = tmp_path_factory.mktemp("story") / "run"
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/reliability_demo.py"), "--dir", str(out)],
                          cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    scenario = json.loads((out / "scenario.json").read_text())
    assert scenario["status"] == "PASSED"
    assert (out / JOURNAL_NAME).exists(), "amberd did not write the story journal"
    return out, scenario["job_id"]


def _story(out: Path, job: str, **kw):
    return build_story(out / "harness.db", job, mail_db=out / "mail.db", erp_db=out / "erp.db", **kw)


def _index(entries, pred, what):
    hits = [i for i, e in enumerate(entries) if pred(e)]
    assert hits, f"no story entry for: {what}"
    return hits


def test_story_tells_the_recovery_sequence_in_order(demo):
    out, job = demo
    story = _story(out, job)
    es = story["entries"]
    assert story["sources"]["story_journal"] == "present"

    crashes = _index(es, lambda e: e["kind"] == "restart" and "crash" in e["badges"]
                     and e["evidence"].get("source") == "story_journal", "SIGKILL restarts")
    assert len(crashes) == 2, [es[i]["title"] for i in crashes]
    c1, c2 = crashes
    inflight = es[c1]["evidence"]["in_flight_effects"]
    assert [f["node_id"] for f in inflight] == ["remind:V-B"]
    assert inflight[0]["outcome"].startswith("committed via reconcile")
    assert es[c2]["evidence"]["in_flight_effects"] == []  # crash 2 hit a parked job: nothing in flight

    [prep] = _index(es, lambda e: e["kind"] == "effect" and "in_flight" in e["badges"], "prepared before crash 1")
    [recon] = _index(es, lambda e: e["kind"] == "effect" and "reconciled" in e["badges"], "reconciled reminder")
    r = es[recon]["evidence"]
    assert r["node_id"] == "remind:V-B" and r["via"] == "reconcile" and r["ledger_status"] == "COMMITTED"
    assert r["provider"]["count"] == 1, "the reconciled reminder must exist exactly once at the mail provider"
    assert r["idem_key"] == inflight[0]["idem_key"] and r["receipt"]["receipt_id"]

    [stale] = _index(es, lambda e: e["kind"] == "approval" and "stale_refused" in e["badges"], "stale approval refusal")
    [sup] = _index(es, lambda e: e["kind"] == "approval" and "superseded" in e["badges"]
                   and e["evidence"]["hitl_id"] == es[stale]["evidence"]["hitl_id"], "superseded award")
    assert es[stale]["evidence"]["code"] == "STALE_NONCE"
    assert es[stale]["evidence"]["ticket_status"] == "SUPERSEDED"
    assert es[stale]["evidence"]["hitl_id"] == es[sup]["evidence"]["hitl_id"]
    [dup] = _index(es, lambda e: e["kind"] == "inbound" and "duplicate" in e["badges"], "duplicate email")
    original = es[dup]["evidence"]["event_seq"]
    assert any(e["seq"] == original and e["kind"] == "inbound" for e in es)
    outage = _index(es, lambda e: e["kind"] == "outage" and e["title"].startswith("Specialist unavailable"), "outage")
    [po] = _index(es, lambda e: e["kind"] == "effect" and "draft" in e["badges"], "DRAFT PO")
    p = es[po]["evidence"]
    assert p["mode"] == "DRAFT" and p["ledger_status"] == "COMMITTED" and p["via"] == "act"
    assert [(row["vendor_id"], row["status"]) for row in p["provider"]["rows"]] == [("V-B", "DRAFT")]

    assert prep < c1 < recon < sup < stale < dup < c2 < po, (prep, c1, recon, sup, stale, dup, c2, po)
    assert outage[0] < c2

    # simulated days: RFQs day 0, the reminder day 3, Rev B day 6; the absent approver's deadline, Rev C and the PO day 9
    rfq = _index(es, lambda e: e["kind"] == "effect" and e["evidence"]["node_id"].startswith("rfq_send:"), "RFQs")
    assert len(rfq) == 4 and {es[i]["sim_day"] for i in rfq} == {0}
    assert es[recon]["sim_day"] == 3
    rev_b, rev_c = _index(es, lambda e: e["kind"] == "inbound" and "revision" in e["badges"], "Rev B and Rev C")
    assert es[rev_b]["sim_day"] == 6 and es[rev_c]["sim_day"] == 9 and es[po]["sim_day"] == 9
    assert [d["day"] for d in story["days"]] == [0, 3, 5, 6, 9]

    # absent approver: the primary request expires, the backup decides, a late or wrong-approver decision is refused
    [expired] = _index(es, lambda e: e["kind"] == "approval" and "expired" in e["badges"], "expired award")
    assert es[expired]["evidence"]["approver"] == "system:approval-delegation"
    [backup] = _index(es, lambda e: e["kind"] == "approval" and "delegated" in e["badges"]
                      and e["evidence"].get("approver") == "script:backup-approver", "backup approval")
    refused = _index(es, lambda e: e["kind"] == "approval" and "refused" in e["badges"], "refused late decision")
    assert expired < min(refused) and expired < backup < rev_c < po

    # every irreversible effect: idempotency key, ledger state, receipt; every approval bound to what it released
    for e in es:
        if e["kind"] == "effect" and "in_flight" not in e["badges"]:
            ev = e["evidence"]
            assert ev["idem_key"] and ev["ledger_status"] == "COMMITTED" and ev["receipt"]["receipt_id"], e["title"]
    # price changed after approval: the PO runs only on the fresh Rev C approval, never on the backup's stale one
    award = next(e for e in es if e["kind"] == "approval" and e["title"].endswith("Approve V-B Rev C"))
    assert award["evidence"]["approver"] == "script:primary-approver"
    assert award["evidence"]["bound_effects"][0]["request_hash"] and award["evidence"]["receipts"]
    # no model is used in this keyless run: the story says so instead of reporting $0.00
    assert story["cost"]["status"] == "UNAVAILABLE" and story["counts"].get("model", 0) == 0


def test_static_export_is_self_contained(demo, tmp_path):
    out, job = demo
    html_path = tmp_path / "story.html"
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/export_story.py"), "--job", job, "--state", str(out),
                           "--out", str(html_path)], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    page = html_path.read_text()
    for label in ("crash", "reconciled, not resent", "stale approval refused", "duplicate ignored", "DRAFT"):
        assert f">{label}</span>" in page, label
    for needle in ("http://", "https://", "<link", " src=", "@import"):
        assert needle not in page, f"static export references the network: {needle}"
    assert page.count("<section class='day'>") == 5


def test_story_route_is_authenticated_and_matches_the_builder(demo, tmp_path):
    out, job = demo
    state = tmp_path / "copy"
    shutil.copytree(out, state, ignore=shutil.ignore_patterns("*.lock", "*.log"))

    async def run():
        engine = Engine(HarnessStore(str(state / "harness.db"), blob_dir=state / "blobs"), handlers={})
        try:
            server = build_server(engine, templates={}, servers_cfg=[])
            app = BearerAuth(mount_api(server.streamable_http_app(host="127.0.0.1"), build_api(engine, server)), "tok")
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as http:
                anon = await http.get(f"/api/jobs/{job}/story")
                ok = await http.get(f"/api/jobs/{job}/story", headers={"Authorization": "Bearer tok"})
                missing = await http.get("/api/jobs/job_missing/story", headers={"Authorization": "Bearer tok"})
                page = await http.get(f"/api/jobs/{job}/story?format=html", headers={"Authorization": "Bearer tok"})
            return anon, ok, missing, page
        finally:
            await engine.close()

    anon, ok, missing, page = asyncio.run(run())
    assert anon.status_code == 401
    assert ok.status_code == 200 and missing.status_code == 404
    body = ok.json()
    direct = build_story(state / "harness.db", job)
    assert [(e["kind"], e["title"]) for e in body["entries"]] == [(e["kind"], e["title"]) for e in direct["entries"]]
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")


def test_story_degrades_without_the_journal(demo, tmp_path):
    out, job = demo
    state = tmp_path / "nojournal"
    shutil.copytree(out, state, ignore=shutil.ignore_patterns(JOURNAL_NAME, "*.lock", "*.log"))
    story = _story(state, job)
    es = story["entries"]
    assert story["sources"]["story_journal"] == "absent"
    assert any(e["kind"] == "effect" and "reconciled" in e["badges"] for e in es)
    assert any(e["kind"] == "restart" and e["evidence"].get("source") == "inferred" for e in es)
    assert not any("duplicate" in e["badges"] or "stale_refused" in e["badges"] for e in es)
