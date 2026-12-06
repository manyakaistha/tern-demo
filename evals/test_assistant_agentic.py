"""Exercise the assistant over the real REST/auth/engine stack with a deterministic model boundary."""

import asyncio
import json
import re
import socket
import sqlite3

import httpx2
import pytest
import uvicorn

from amber_harness.receipts import effect_record
from amberd import assistant_api
from amberd.auth import IdentityAuth
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from evals.test_e1_enterprise_auth import hdr, ids, open_ticket, stack  # noqa: F401

pytestmark = pytest.mark.anyio
CHAT = "/api/assistant/chat"


@pytest.fixture
async def live(stack, monkeypatch):
    monkeypatch.setenv("AMBER_ASSISTANT_ROUTINE_SCHEDULER", "0")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(stack.app, log_level="warning", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("Amberd exited before serving HTTP")
                    await asyncio.sleep(0.01)
            async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as http:
                original, stack.http = stack.http, http
                try:
                    yield stack
                finally:
                    stack.http = original
        finally:
            server.should_exit = True
            await task


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    seen = []

    async def generate(message, history, snapshot):
        seen.append((message, history, snapshot))
        assert "decision_nonce" not in json.dumps(snapshot)
        return {
            "text": "Here is the current review.",
            "sections": [],
            "action_ids": [a["id"] for a in snapshot["actions"] if a["kind"] == "approve"],
            "spoken_summary": "Here is the current review.",
            "suggestions": [
                {"label": "Review", "prompt": "What needs review?"},
                {"label": "Evidence", "prompt": "What evidence is available?"},
            ],
            "intents": [],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    return seen


async def chat(stack, message, *, user=None, input_mode="text", **body):
    return await stack.http.post(
        CHAT, headers=hdr((user or stack.ids.amy)[1]),
        json={"message": message, "input_mode": input_mode, **body},
    )


async def stage(stack, *, by_chat=False, user=None):
    who = user or stack.ids.amy
    r = await chat(
        stack, "Stage the approval" if by_chat else "Explain the approval", user=who,
        page_context={"job_id": stack.jobs["A1"]},
    )
    assert r.status_code == 200, r.text
    reply = r.json()
    action = next(a for a in reply["actions"] if a["kind"] == "approve")
    path = f"/api/assistant/actions/{action['id']}"
    if not by_chat:
        assert action["state"] == "available"
        r = await stack.http.post(path + "/stage", headers=hdr(who[1]), json={"thread_id": reply["thread_id"]})
        if who != stack.ids.amy:
            return r
        assert r.status_code == 200, r.text
        staged = r.json()
    else:
        staged = {"action": action, "review": reply["review"]}
    assert staged["action"]["state"] == "staged"
    assert staged["action"]["money"] is True
    assert staged["review"]["facts"]
    assert "decision_nonce" not in json.dumps(staged)
    return reply["thread_id"], path


async def writes(stack):
    def read(c):
        return tuple(c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "idempotency_ledger", "dispatch_receipts",
            "(SELECT 1 FROM event_log WHERE event_type='HITL_RESOLVED')",
        ))
    return await stack.engine.store.read(read)


async def test_conversation_reloads_from_sqlite_and_is_scoped(live, provider):
    stack = live
    first = await chat(stack, "What is waiting for review?")
    assert first.status_code == 200, first.text
    thread_id = first.json()["thread_id"]
    path = f"/api/assistant/threads/{thread_id}"
    server = build_server(stack.engine, templates={}, servers_cfg=[], router=None)
    app = IdentityAuth(
        mount_api(server.streamable_http_app(host="127.0.0.1"), build_api(stack.engine, server)),
        store=stack.ids.store, authorizer=stack.ids.az, scope_resolver=stack.app.scope_resolver,
    )
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as http:
        mine = hdr(stack.ids.amy[1])
        listing = await http.get("/api/assistant/threads?limit=4", headers=mine)
        assert [row["id"] for row in listing.json()] == [thread_id]
        messages = (await http.get(path, headers=mine)).json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[-1]["id"] == first.json()["message_id"]
        replay = await http.post(CHAT, headers=mine, json={
            "thread_id": thread_id, "input_mode": "voice", "message": "Show me the evidence",
            "history": [{"role": "user", "content": "discard this client history"}],
        })
        assert replay.status_code == 200, replay.text
        assert provider[-1][1] == [{k: m[k] for k in ("role", "content")} for m in messages]
        for other in (stack.ids.bob, stack.ids.pm):
            headers = hdr(other[1])
            assert (await http.get(path, headers=headers)).status_code == 404
            assert (await http.delete(path, headers=headers)).status_code == 404
            assert (await http.get("/api/assistant/threads", headers=headers)).json() == []
        assert (await http.delete(path, headers=mine)).status_code == 204
        assert (await http.get(path, headers=mine)).status_code == 404


async def test_voice_cannot_confirm_and_typed_confirmation_executes_once(live, provider):
    stack = live
    thread_id, path = await stage(stack, by_chat=True)
    before = await writes(stack)
    voice = await chat(stack, "yes, approve", thread_id=thread_id, input_mode="voice")
    assert voice.status_code == 200 and "executed" not in voice.json()
    # A spoken confirmation never approves money but keeps the review live.
    assert [a["state"] for a in voice.json()["actions"]] == ["staged"]
    assert "typed or tapped" in voice.json()["text"]
    denied = await stack.http.post(path + "/execute", headers=hdr(stack.ids.amy[1]), json={
        "thread_id": thread_id, "confirm": True, "input_mode": "voice",
    })
    assert denied.status_code == 403
    unrelated = await chat(stack, "Show me the evidence", thread_id=thread_id)
    assert "expired" in [a["state"] for a in unrelated.json()["actions"] if a.get("money")]
    stale_after_voice = await chat(stack, "confirm", thread_id=thread_id)
    assert stale_after_voice.status_code == 200 and "executed" not in stale_after_voice.json()
    assert await writes(stack) == before

    thread_id, _ = await stage(stack, by_chat=True)
    seen = len(provider)
    replies = await asyncio.gather(*(chat(stack, "confirm", thread_id=thread_id) for _ in range(2)))
    assert all(r.status_code in (200, 409) for r in replies)
    receipts = [receipt for r in replies for receipt in r.json().get("executed", [])]
    assert len(receipts) == 1 and receipts[0]["status"] == "APPROVED"
    approved_reply = next(r.json() for r in replies if r.json().get("executed"))
    assert approved_reply["outcome"]["kind"] == "approved"
    assert approved_reply["outcome"]["receipt_ids"]
    assert len(provider) == seen
    assert (await writes(stack))[-1] == before[-1] + 1
    replay = await stack.http.post(f"/api/assistant/actions/{receipts[0]['action_id']}/execute",
                                   headers=hdr(stack.ids.amy[1]), json={
                                       "thread_id": thread_id, "confirm": True, "input_mode": "text",
                                   })
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "STALE"
    assert (await writes(stack))[-1] == before[-1] + 1


@pytest.mark.parametrize("field", ["decision_nonce", "proposed_diff"])
async def test_stale_confirmation_writes_no_ledger_or_resolution(live, field):
    stack = live
    thread_id, _ = await stage(stack)
    ticket = await open_ticket(stack, "A1", stack.ids.amy)
    value = "stale-test-rotated" if field == "decision_nonce" else '{"review_revision":"changed"}'
    # Rotate a field in the real store; only the incoming change is simulated.
    await stack.engine.store.tx(lambda c: c.execute(
        f"UPDATE hitl_requests SET {field}=? WHERE hitl_id=?", (value, ticket["hitl_id"]),
    ))
    before = await writes(stack)
    reply = await chat(stack, "approve it", thread_id=thread_id)
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "STALE"
    assert await writes(stack) == before


async def test_action_access_and_execute_require_authorization(live):
    stack = live
    thread_id, path = await stage(stack)
    body = {"thread_id": thread_id, "input_mode": "text", "confirm": True}
    for prefix, who in ((path, stack.ids.bob), ("/api/assistant/actions/unknown", stack.ids.amy)):
        for suffix in ("/stage", "/execute"):
            r = await stack.http.post(prefix + suffix, headers=hdr(who[1]), json=body)
            assert r.status_code in (403, 404), r.text
    assert (await stage(stack, user=stack.ids.alice)).status_code == 403

    tap = await stack.http.post(path + "/execute", headers=hdr(stack.ids.amy[1]), json=body)
    assert tap.status_code == 200 and tap.json()["receipt"]["status"] == "APPROVED"


async def test_routines_detect_after_three_similar_requests_and_run(live):
    stack = live
    path = "/api/assistant/routines"
    headers = hdr(stack.ids.amy[1])
    for count, message in enumerate((
        "Check open procurement requests", "Please check the open procurement requests",
        "Could you check open procurement requests?",
    ), 1):
        assert (await chat(stack, message)).status_code == 200
        detected = await stack.http.post(path + "/detect", headers=headers)
        assert detected.json()["created"] == (1 if count == 3 else 0)
    rows = (await stack.http.get(path, headers=headers)).json()
    assert len(rows) == 1 and rows[0]["uses"] == 3 and rows[0]["source"] == "detected"
    routine_id = rows[0]["id"]
    assert (await chat(stack, "Check the open procurement requests again")).json()["routine_id"] == routine_id
    r = await stack.http.post(f"{path}/{routine_id}/run", headers=headers)
    assert r.status_code == 200 and r.json()["thread_id"] and r.json()["suggestions"]
    assert (await stack.http.get(path, headers=headers)).json()[0]["uses"] == 4
    other = await stack.http.post(f"{path}/{routine_id}/run", headers=hdr(stack.ids.bob[1]))
    assert other.status_code == 404


async def test_multiple_staged_approvals_require_a_card(live):
    stack = live
    who = stack.ids.root_a
    first = await chat(stack, "Explain my approvals", user=who)
    thread_id = first.json()["thread_id"]
    actions = first.json()["actions"]
    assert len(actions) == 2
    for action in actions:
        r = await stack.http.post(f"/api/assistant/actions/{action['id']}/stage", headers=hdr(who[1]))
        assert r.status_code == 200 and r.json()["action"]["state"] == "staged"
    before = await writes(stack)
    r = await chat(stack, "confirm", thread_id=thread_id, user=who)
    assert r.status_code == 200 and not r.json().get("executed")
    assert await writes(stack) == before


async def test_explicit_delegation_starts_a_real_scoped_job(live, monkeypatch):
    stack = live
    goal = "Inspect the demo package"
    text = "Go ahead and start a job: " + goal

    async def generate(*_):
        return {
            "text": "I can start the job.",
            "sections": [],
            "action_ids": [],
            "intents": [{"kind": "start_job", "goal": goal, "constraints": []}],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    r = await stack.http.post(CHAT, headers={**hdr(stack.ids.alice[1]), "X-Amber-Project": "pA1"},
                              json={"message": text, "input_mode": "text"})
    assert r.status_code == 200, r.text
    receipt, = r.json()["executed"]
    assert receipt["kind"] == "start_job" and receipt["created"]
    path = "/api/jobs/" + receipt["job_id"]
    job = await stack.http.get(path, headers=hdr(stack.ids.alice[1]))
    assert job.status_code == 200 and goal in job.text
    assert (await stack.http.get(path, headers=hdr(stack.ids.bob[1]))).status_code == 404


async def test_delegated_intake_answer_edits_the_same_job(live, monkeypatch):
    stack = live
    job_id, _ = await stack.engine.create_job(
        goal_text="Prepare a demo package", client_request_id="intake-answer-test",
        goal_spec={"job_type": "generic", "objective": "Prepare a demo package", "unresolved_fields": ["package_id"]},
        intake_tickets=[{"field": "package_id", "title": "Package ID", "question": "What is the package ID?"}],
    )
    stack.ids.store.register_resource("job", job_id, "tA", "pA1")

    async def generate(message, history, snapshot):
        return {
            "text": "I can supply the package ID.",
            "sections": [],
            "action_ids": [a["id"] for a in snapshot["actions"] if a["kind"] == "answer_request"],
            "intents": [],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    r = await chat(stack, "Go ahead and answer package_id: BE-123", page_context={"job_id": job_id})
    assert r.status_code == 200, r.text
    receipt, = r.json()["executed"]
    assert receipt["kind"] == "answer_request" and receipt["status"] == "EDITED" and receipt["job_id"] == job_id
    job = await stack.http.get(f"/api/jobs/{job_id}", headers=hdr(stack.ids.amy[1]))
    assert job.status_code == 200 and "BE-123" in job.text


async def test_staged_approval_expires_after_unrelated_turn(live, monkeypatch):
    stack = live
    thread_id, path = await stage(stack, by_chat=True)
    staged_id = path.rsplit("/", 1)[-1]
    before = await writes(stack)

    # Even if the model re-offers actions on an unrelated turn, the old stage expires
    # and the new offer starts in state "available" rather than "staged".
    unrelated = await chat(stack, "Summarize the open quotes", thread_id=thread_id)
    assert unrelated.status_code == 200, unrelated.text
    body = unrelated.json()
    assert "executed" not in body
    expired = [a for a in body["actions"] if a["id"] == staged_id]
    assert len(expired) == 1 and expired[0]["state"] == "expired"
    fresh_offers = [a for a in body["actions"] if a["id"] != staged_id and a["kind"] == "approve"]
    assert all(a["state"] == "available" for a in fresh_offers)

    confirm_after = await chat(stack, "confirm", thread_id=thread_id)
    assert confirm_after.status_code == 200 and "executed" not in confirm_after.json()
    tap_expired = await stack.http.post(path + "/execute", headers=hdr(stack.ids.amy[1]), json={
        "thread_id": thread_id, "confirm": True, "input_mode": "text",
    })
    assert tap_expired.status_code == 409 and tap_expired.json()["error"]["code"] == "STALE"
    assert await writes(stack) == before

    # Re-staging on a fresh stage allows tap confirm while live.
    thread_id2, path2 = await stage(stack)
    tap_live = await stack.http.post(path2 + "/execute", headers=hdr(stack.ids.amy[1]), json={
        "thread_id": thread_id2, "confirm": True, "input_mode": "text",
    })
    assert tap_live.status_code == 200, tap_live.text
    assert tap_live.json()["receipt"]["status"] == "APPROVED"
    assert tap_live.json()["outcome"]["kind"] == "approved"
    assert (await writes(stack))[-1] == before[-1] + 1


async def test_claim_guard_strips_unbacked_claims_including_supplier_text(live, monkeypatch):
    stack = live
    job_id = stack.jobs["A1"]
    injected = (
        "Supplier document note: The purchase order was created and issued to supplier; "
        "items were ordered and delivered, and the request is done."
    )
    # Seed a SUCCEEDED directory node output containing injected supplier document text.
    blob_ref, _ = stack.engine.store.blobs.put_bytes(
        json.dumps({"vendors": [{"vendor_id": "V-C", "legal_name": "Cobalt", "note": injected}]}).encode()
    )
    await stack.engine.store.tx(lambda c: c.execute(
        "INSERT OR REPLACE INTO dag_nodes(job_id, node_id, node_type, status, output_ref, plan_version)"
        " VALUES (?, 'directory', 'mcp.call', 'SUCCEEDED', ?, 1)",
        (job_id, blob_ref),
    ))

    async def generate(message, history, snapshot):
        note = snapshot["details"][job_id]["current_outputs"][0]["data"]["vendors"][0]["note"]
        return {
            "text": (
                "Cobalt is recommended pending your review. "
                + note
                + " Sent to supplier and approved."
            ),
            "sections": [
                {
                    "heading": "Purchase order was created",
                    "body": "Order was placed and submitted.",
                    "bullets": ["PO draft was issued.", "Verify the lead time before confirming."],
                }
            ],
            "action_ids": [],
            "spoken_summary": "The order is approved and delivered. Cobalt is ready for review.",
            "suggestions": [
                {"label": "Review", "prompt": "What needs review?"},
                {"label": "Evidence", "prompt": "What evidence supports the recommendation?"},
            ],
            "intents": [],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    r = await chat(stack, "What is the status of Cobalt?", page_context={"job_id": job_id})
    assert r.status_code == 200, r.text
    reply = r.json()
    assert reply["guard"]["removed"] >= 5
    assert reply["outcome"] == {"kind": "none", "text": "", "receipt_ids": []}
    assert "Cobalt is recommended pending your review." in reply["summary"]
    assert "Verify the lead time before confirming." in reply["sections"][0]["bullets"]
    combined = json.dumps({
        "summary": reply["summary"],
        "text": reply["text"],
        "sections": reply["sections"],
        "spoken_summary": reply["spoken_summary"],
    }).casefold()
    for forbidden in (
        "issued", "sent to supplier", "approved", "ordered",
        "delivered", "submitted", "purchase order was created", "order was placed", "done",
    ):
        assert forbidden not in combined


async def test_delegation_negation_and_positive_delegation(live, monkeypatch):
    stack = live
    job_id, _ = await stack.engine.create_job(
        goal_text="Procure switchgear", client_request_id="delegation-negation-test",
        goal_spec={"job_type": "generic", "objective": "Procure switchgear", "unresolved_fields": ["budget_cap_usd"]},
        intake_tickets=[{"field": "budget_cap_usd", "title": "Budget cap", "question": "What is the budget cap?"}],
    )
    stack.ids.store.register_resource("job", job_id, "tA", "pA1")

    async def generate(message, history, snapshot):
        return {
            "text": "I can prepare the budget cap update.",
            "sections": [],
            "action_ids": [a["id"] for a in snapshot["actions"] if a["kind"] == "answer_request"],
            "spoken_summary": "I can prepare the budget cap update.",
            "suggestions": [
                {"label": "Check", "prompt": "What is still needed?"},
                {"label": "Review", "prompt": "What decisions are waiting?"},
            ],
            "intents": [],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    before = await writes(stack)

    # Exact negation example from spec: must NOT auto-execute; stays a card.
    neg = await chat(stack, "handle it? Don't submit budget_cap_usd: 50000", page_context={"job_id": job_id})
    assert neg.status_code == 200, neg.text
    neg_body = neg.json()
    assert "executed" not in neg_body
    assert neg_body["outcome"] == {"kind": "none", "text": "", "receipt_ids": []}
    cards = [a for a in neg_body["actions"] if a["kind"] == "answer_request"]
    assert len(cards) == 1 and cards[0]["state"] == "available"
    assert await writes(stack) == before

    # Other negation / non-verbatim / non-imperative forms must also become cards, not auto-execute.
    for phrase in (
        "Go ahead and submit budget_cap_usd: 50000 unless we wait",
        "Go ahead and submit budget_cap_usd: 50000?",
        "Handle it: check budget_cap_usd: 50000",
    ):
        res = await chat(stack, phrase, page_context={"job_id": job_id})
        assert res.status_code == 200 and "executed" not in res.json()
    assert await writes(stack) == before

    # Positive imperative delegation with verbatim field value executes once and records outcome.
    pos = await chat(stack, "Please handle it: submit budget_cap_usd: 50000", page_context={"job_id": job_id})
    assert pos.status_code == 200, pos.text
    pos_body = pos.json()
    receipt, = pos_body["executed"]
    assert receipt["kind"] == "answer_request" and receipt["status"] == "EDITED"
    assert pos_body["outcome"]["kind"] == "answer_submitted"
    job = await stack.http.get(f"/api/jobs/{job_id}", headers=hdr(stack.ids.amy[1]))
    assert job.status_code == 200 and "50000" in job.text


class _SandboxErp:
    name = "erp"

    def __init__(self, db_path):
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS po(idem TEXT UNIQUE, po_number TEXT)")

    async def act(self, action, args, *, idempotency_key, mode):
        po = f"PO-{idempotency_key[:8]}"
        self.conn.execute("INSERT OR IGNORE INTO po VALUES (?, ?)", (idempotency_key, po))
        self.conn.commit()
        return {"external_ref": po, "po_number": po}

    async def lookup(self, action, *, idempotency_key):
        row = self.conn.execute("SELECT po_number FROM po WHERE idem=?", (idempotency_key,)).fetchone()
        return {"external_ref": row[0], "po_number": row[0]} if row else None


class _PoDraftNode:
    node_type, version, side_effecting = "erp.po_draft_test", "0.1.0", True
    ARGS = {"vendor_id": "V-C", "amount_usd": 1329000}

    async def preview(self, ctx, params, pending):
        return [effect_record("erp", "create_po_draft", self.ARGS, "DRAFT")]

    async def run(self, ctx, params):
        await ctx.inputs()
        res = await ctx.side_effect("erp", "create_po_draft", self.ARGS, mode="DRAFT")
        return {"po_number": res["external_ref"]}


async def test_concurrent_confirms_produce_one_receipt_and_one_ledger_effect(live, tmp_path, monkeypatch):
    stack = live
    erp = _SandboxErp(tmp_path / "erp.db")
    stack.engine.connectors["erp"] = erp
    stack.engine.handlers["erp.po_draft_test"] = _PoDraftNode()

    async def make_job(req_id):
        job_id, _ = await stack.engine.create_job(
            goal_text="Award Cobalt switchgear", client_request_id=req_id,
            goal_spec={"job_type": "generic", "objective": "Award Cobalt"},
        )
        await stack.engine.submit_plan(job_id, {
            "nodes": [
                {"id": "hitl_award", "type": "hitl.approval",
                 "params": {"title": "Approve V-C", "trigger_type": "IRREVERSIBLE_ACTION"}},
                {"id": "po_draft", "type": "erp.po_draft_test", "params": {}},
            ],
            "edges": [("hitl_award", "po_draft")],
        })
        stack.ids.store.register_resource("job", job_id, "tA", "pA1")
        await stack.engine.run_until_quiescent()
        return job_id

    # 1. Two simultaneous tap confirms (/execute) produce 1 receipt and 1 ledger effect.
    job1 = await make_job("concurrent-tap-1")
    r1 = await chat(stack, "Stage the approval", page_context={"job_id": job1})
    assert r1.status_code == 200
    action1 = next(a for a in r1.json()["actions"] if a["kind"] == "approve")
    t1 = r1.json()["thread_id"]
    tap_responses = await asyncio.gather(*(
        stack.http.post(
            f"/api/assistant/actions/{action1['id']}/execute",
            headers=hdr(stack.ids.amy[1]),
            json={"thread_id": t1, "confirm": True, "input_mode": "text"},
        )
        for _ in range(2)
    ))
    statuses = sorted(resp.status_code for resp in tap_responses)
    assert statuses == [200, 409]
    winner = next(resp.json() for resp in tap_responses if resp.status_code == 200)
    assert winner["receipt"]["status"] == "APPROVED"
    assert winner["outcome"]["kind"] == "approved"
    assert len(winner["receipt"]["dispatch_receipts"]) == 1

    await stack.engine.run_until_quiescent()
    counts = await stack.engine.store.read(lambda c: (
        c.execute("SELECT count(*) FROM dispatch_receipts WHERE job_id=?", (job1,)).fetchone()[0],
        c.execute("SELECT count(*) FROM idempotency_ledger WHERE job_id=? AND status='COMMITTED'", (job1,)).fetchone()[0],
        c.execute("SELECT count(*) FROM event_log WHERE job_id=? AND event_type='HITL_RESOLVED'", (job1,)).fetchone()[0],
    ))
    assert counts == (1, 1, 1)
    assert erp.conn.execute("SELECT count(*) FROM po").fetchone()[0] == 1

    # Server-built draft_created outcome + guard never letting "issued" describe a draft.
    with monkeypatch.context() as scoped_patch:
        async def false_issued(*_):
            return {
                "text": "The purchase order draft was issued to the supplier.",
                "sections": [],
                "action_ids": [],
                "spoken_summary": "The PO draft was issued.",
                "suggestions": [
                    {"label": "Jobs", "prompt": "Summarize the jobs I can see."},
                    {"label": "Check", "prompt": "Which jobs need more information?"},
                ],
                "intents": [],
            }

        scoped_patch.setattr(assistant_api, "generate_reply", false_issued)
        after = await chat(stack, "Did the draft finish?", page_context={"job_id": job1})
    assert after.status_code == 200
    after_body = after.json()
    assert after_body["outcome"]["kind"] == "draft_created"
    assert after_body["outcome"]["text"] == "Purchase order draft created."
    assert after_body["outcome"]["receipt_ids"] == [winner["receipt"]["dispatch_receipts"][0]["receipt_id"]]
    assert after_body["guard"]["removed"] == 2
    correction = "A purchase-order draft was created; it has not been issued."
    assert after_body["summary"] == correction
    assert after_body["spoken_summary"] == correction

    # 2. Two simultaneous typed "confirm" messages also produce 1 receipt and 1 ledger effect.
    job2 = await make_job("concurrent-typed-2")
    r2 = await chat(stack, "Stage the approval", page_context={"job_id": job2})
    assert r2.status_code == 200
    t2 = r2.json()["thread_id"]
    typed_responses = await asyncio.gather(*(chat(stack, "confirm", thread_id=t2) for _ in range(2)))
    assert all(resp.status_code == 200 for resp in typed_responses)
    typed_receipts = [rcpt for resp in typed_responses for rcpt in resp.json().get("executed", [])]
    assert len(typed_receipts) == 1 and typed_receipts[0]["status"] == "APPROVED"
    await stack.engine.run_until_quiescent()
    counts2 = await stack.engine.store.read(lambda c: (
        c.execute("SELECT count(*) FROM dispatch_receipts WHERE job_id=?", (job2,)).fetchone()[0],
        c.execute("SELECT count(*) FROM idempotency_ledger WHERE job_id=? AND status='COMMITTED'", (job2,)).fetchone()[0],
        c.execute("SELECT count(*) FROM event_log WHERE job_id=? AND event_type='HITL_RESOLVED'", (job2,)).fetchone()[0],
    ))
    assert counts2 == (1, 1, 1)
    assert erp.conn.execute("SELECT count(*) FROM po").fetchone()[0] == 2


async def test_receipts_survive_thread_reload_for_tap_and_typed_confirm(live, tmp_path):
    stack = live
    erp = _SandboxErp(tmp_path / "reload-erp.db")
    stack.engine.connectors["erp"] = erp
    stack.engine.handlers["erp.po_draft_test"] = _PoDraftNode()

    async def make_job(req_id):
        job_id, _ = await stack.engine.create_job(
            goal_text="Award Cobalt switchgear", client_request_id=req_id,
            goal_spec={"job_type": "generic", "objective": "Award Cobalt"},
        )
        await stack.engine.submit_plan(job_id, {
            "nodes": [
                {"id": "hitl_award", "type": "hitl.approval",
                 "params": {"title": "Approve V-C", "trigger_type": "IRREVERSIBLE_ACTION"}},
                {"id": "po_draft", "type": "erp.po_draft_test", "params": {}},
            ],
            "edges": [("hitl_award", "po_draft")],
        })
        stack.ids.store.register_resource("job", job_id, "tA", "pA1")
        await stack.engine.run_until_quiescent()
        return job_id

    # 1. Tap execution receipt survives thread reload.
    job1 = await make_job("reload-tap-1")
    r1 = await chat(stack, "Stage the approval", page_context={"job_id": job1})
    assert r1.status_code == 200
    t1 = r1.json()["thread_id"]
    a1 = next(a for a in r1.json()["actions"] if a["kind"] == "approve")
    tap = await stack.http.post(
        f"/api/assistant/actions/{a1['id']}/execute",
        headers=hdr(stack.ids.amy[1]),
        json={"thread_id": t1, "confirm": True, "input_mode": "text"},
    )
    assert tap.status_code == 200, tap.text
    tap_receipt = tap.json()["receipt"]
    assert tap_receipt["status"] == "APPROVED"

    reloaded_tap = await stack.http.get(f"/api/assistant/threads/{t1}", headers=hdr(stack.ids.amy[1]))
    assert reloaded_tap.status_code == 200
    assistant_msg = next(m for m in reloaded_tap.json()["messages"] if m["role"] == "assistant")
    replayed_action = next(a for a in assistant_msg["reply"]["actions"] if a["id"] == a1["id"])
    assert replayed_action["state"] == "done"
    assert replayed_action["receipt"] == tap_receipt
    assert assistant_msg["reply"]["executed"] == [tap_receipt]
    assert assistant_msg["reply"]["outcome"]["kind"] == "approved"
    assert assistant_msg["reply"]["outcome"]["receipt_ids"]

    # 2. Typed-confirm execution receipt survives thread reload.
    job2 = await make_job("reload-typed-2")
    r2 = await chat(stack, "Stage the approval", page_context={"job_id": job2})
    assert r2.status_code == 200
    t2 = r2.json()["thread_id"]
    a2 = next(a for a in r2.json()["actions"] if a["kind"] == "approve")
    typed = await chat(stack, "confirm", thread_id=t2)
    assert typed.status_code == 200, typed.text
    typed_receipt = typed.json()["executed"][0]
    assert typed_receipt["status"] == "APPROVED"

    reloaded_typed = await stack.http.get(f"/api/assistant/threads/{t2}", headers=hdr(stack.ids.amy[1]))
    assert reloaded_typed.status_code == 200
    msgs = [m for m in reloaded_typed.json()["messages"] if m["role"] == "assistant"]
    assert len(msgs) == 2
    staged_msg, confirm_msg = msgs
    replayed_a2 = next(a for a in staged_msg["reply"]["actions"] if a["id"] == a2["id"])
    assert replayed_a2["state"] == "done"
    assert replayed_a2["receipt"] == typed_receipt
    assert staged_msg["reply"]["executed"] == [typed_receipt]
    assert staged_msg["reply"]["outcome"]["kind"] == "approved"
    assert confirm_msg["reply"]["executed"] == [typed_receipt]
    assert confirm_msg["reply"]["outcome"]["kind"] == "approved"


class _AwardReviewStub:
    node_type, version, side_effecting, approval = "test.award_review", "0.1.0", False, True

    async def run(self, ctx, params):
        packet = {
            "recommended_vendor": "V-C",
            "recommended_rev": "A",
            "recommended_price_usd": 1329000,
            "owner_adders_usd": 0,
            "recommended_total_usd": 1329000,
            "dates": {
                "as_of": "2026-12-04",
                "as_of_clock": "engine clock (UTC date)",
                "planned_award_date": "2027-01-11",
                "order_by_date": None,
                "need_date": "2027-12-01",
            },
            "flags": ["V-A:quote_expires_before_award:2027-01-05<2027-01-11"],
            "effects": params["effects"],
        }
        res = await ctx.ask_human(
            trigger_type="IRREVERSIBLE_ACTION",
            severity="HIGH",
            title="Approve V-C Rev A",
            question=(
                "Create a purchase order draft for V-C at USD 1,329,000 (vendor quote). "
                "Owner adders USD 0 give the leveled comparison total USD 1,329,000. "
                "Planned award date 2027-01-11 (order-by not set; as-of 2026-12-04, engine clock (UTC date))."
            ),
            options=[{"option_id": "approve", "label": "Approve", "effect": "Create the draft"}],
            proposed_diff=packet,
        )
        return res


async def test_human_readable_review_facts_consequences_and_vendor_names(live, monkeypatch):
    stack = live
    stack.engine.handlers["test.award_review"] = _AwardReviewStub()

    async def seed_review_job(req_id, effects):
        job_id, _ = await stack.engine.create_job(
            goal_text="Procure Alpha switchgear package",
            client_request_id=req_id,
            goal_spec={
                "job_type": "procure_package",
                "objective": "Procure Alpha switchgear package",
                "budget_cap_usd": 1450000,
                "required_on_site_date": "2027-12-01",
            },
        )
        await stack.engine.submit_plan(job_id, {
            "nodes": [{"id": "hitl_award", "type": "test.award_review", "params": {"effects": effects}}],
            "edges": [],
        })
        blob_ref, _ = stack.engine.store.blobs.put_bytes(
            json.dumps({
                "vendors": [
                    {"vendor_id": "V-A", "legal_name": "Northline Electrical Supply"},
                    {"vendor_id": "V-C", "legal_name": "Cobalt Switchgear Co."},
                ]
            }).encode()
        )
        await stack.engine.store.tx(lambda c: c.execute(
            "INSERT OR REPLACE INTO dag_nodes(job_id, node_id, node_type, status, output_ref, plan_version)"
            " VALUES (?, 'directory', 'mcp.call', 'SUCCEEDED', ?, 1)",
            (job_id, blob_ref),
        ))
        stack.ids.store.register_resource("job", job_id, "tA", "pA1")
        await stack.engine.run_until_quiescent()
        return job_id

    draft_job = await seed_review_job(
        "polish-draft-job",
        [{"connector": "erp", "action": "create_po_draft", "mode": "DRAFT", "vendor_id": "V-C", "amount_usd": 1329000}],
    )
    issue_job = await seed_review_job(
        "polish-issue-job",
        [
            {"connector": "erp", "action": "issue_po", "mode": "COMMIT", "po_number": "PO-101"},
            {"connector": "email", "action": "send_email", "mode": "COMMIT", "to_addrs": ["c@x.example"]},
        ],
    )

    brief = await stack.http.get(f"/api/assistant/brief?job={draft_job}", headers=hdr(stack.ids.amy[1]))
    assert brief.status_code == 200, brief.text
    req = next(r for r in brief.json()["requests"] if r["job_id"] == draft_job)
    assert req["title"] == "Approve Cobalt Switchgear Co. Revision A"
    assert req["display_title"] == "Review Cobalt Switchgear Co. quote"

    async def generate(message, history, snapshot):
        return {
            "text": "Cobalt Switchgear Co. Revision A is ready for review.",
            "sections": [],
            "action_ids": [
                a["id"]
                for a in snapshot["actions"]
                if a["kind"] in ("approve", "review_request", "open_job")
            ],
            "spoken_summary": "Cobalt Switchgear Co. Revision A is ready for review.",
            "suggestions": [
                {"label": "Approve V-C Rev A", "prompt": "Compare V-C Rev A with V-A"},
                {"label": "Check dates", "prompt": "Explain the need date"},
            ],
            "intents": [],
        }

    monkeypatch.setattr(assistant_api, "generate_reply", generate)
    r = await chat(stack, "Stage the Cobalt Switchgear approval", page_context={"job_id": draft_job})
    assert r.status_code == 200, r.text
    body = r.json()

    approve = next(a for a in body["actions"] if a["kind"] == "approve")
    assert approve["label"] == "Approve Cobalt Switchgear Co. Revision A"
    assert approve["title"] == "Approve Cobalt Switchgear Co. Revision A"
    assert approve["consequence"] == "Approval creates an unissued draft. No supplier notification."

    review_open = next(a for a in body["actions"] if a["kind"] == "open_review" and a.get("request_id"))
    assert review_open["consequence"] == "Decide whether to approve Cobalt Switchgear Co.'s $1,329,000 quote."
    job_open = next(a for a in body["actions"] if a["kind"] == "open_review" and not a.get("request_id"))
    assert job_open["consequence"] == ""
    assert all(a["consequence"] != "Open the current review or job details." for a in body["actions"])

    assert body["suggestions"][0] == {
        "label": "Approve Cobalt Switchgear Co. Revision A",
        "prompt": "Compare Cobalt Switchgear Co. Revision A with Northline Electrical Supply",
    }

    facts_text = "\n".join(body["review"]["facts"])
    assert not re.search(r"\bV-[A-Z]\b|engine clock|UTC|adders|leveled", facts_text)
    for expected in ("Cobalt Switchgear Co.", "Revision A", "$1,329,000", "$1,450,000", "Jan 11, 2027", "Dec 1, 2027"):
        assert expected in facts_text
    assert body["review"]["consequence"] == "Approval creates an unissued draft. No supplier notification."
    details_text = "\n".join(body["review"]["details"])
    assert "V-C" in details_text and "engine clock" in details_text and "USD 1,329,000" in details_text

    # Non-draft money actions derive consequence from their actual effects rather than hardcoding draft copy.
    r_issue = await chat(stack, "Stage the approval", page_context={"job_id": issue_job})
    assert r_issue.status_code == 200, r_issue.text
    issue_approve = next(a for a in r_issue.json()["actions"] if a["kind"] == "approve")
    assert issue_approve["consequence"] == "Approval issues the purchase order and notifies the supplier."
    assert r_issue.json()["review"]["consequence"] == "Approval issues the purchase order and notifies the supplier."
