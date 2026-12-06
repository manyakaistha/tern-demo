"""#54 slice C: plain-text email quotes feed bid leveling, and the PO amendment stage. ALL non-live.

Real engine + real SQLite (harness.db, erp.db, mail.db) + the real receipt/ledger gate, the REAL ``config/templates``
(``amend_po.yaml``, ``procure_package.yaml``) and real sandbox ``mcp-erp`` / ``mcp-bid-leveler`` / ``mcp-doc-parser`` /
``mcp-spec-compliance`` / ``mcp-schedule-risk`` subprocesses over Streamable HTTP. Every assertion is on ERP rows, ledger
rows, receipt rows, tickets or node outputs. Nothing contacts a vendor, a mail provider or a real ERP.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import sys
from contextlib import ExitStack
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness import ledger
from amber_harness.clock import SimClock
from amber_harness.completion import completion
from amber_harness.construction import ApprovedErpConnector
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.mcp_pool import McpEndpoint
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.submittal_nodes import submittal_handlers
from amber_harness.templates import compile_template, load_templates
from mcp_erp.connector import ErpConnector
from mcp_erp.seed import seed_database
from mcp_erp.store import ErpStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402
from test_connectors_harness import ROOT, ServerProc  # noqa: E402
from test_e6_construction_workflows import (  # noqa: E402,F401  (``world`` is a fixture)
    AMOUNT, BUDGET, ISSUE, ITEM, VENDOR, World, draft_po, rows, world,
)

pytestmark = pytest.mark.anyio
TEMPLATES = load_templates(ROOT / "config/templates")


def b64(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


# =============================================================================================== PO amendment
async def issued_po(w: World) -> str:
    po = await draft_po(w.store)
    await w.store.issue_po(idempotency_key="i1", po_number=po, version=1, hitl_approval_id="issue-appr-1", **ISSUE)
    return po


async def upload(w: World, job: str, po: str, *, rev: str, amount: int, reason: str = "supplier price revision") -> None:
    doc = {"po_number": po, "po_version": 1, "reason": reason, "amount_usd": amount}
    await w.eng.submit_external_event(
        job_id=job, event_kind="document_uploaded", dedupe_key=f"amend-ev-{rev}", payload={"kind": "po_amendment_evidence"},
        artifacts=[{"logical_name": "po_amendment_evidence", "kind": "SOURCE_EMAIL", "mime_type": "application/json",
                    "content_b64": b64(doc), "revision": rev}])
    await w.eng.run_until_quiescent()


async def amend_job(w: World, name: str) -> str:
    job = await w.job(name)
    plan = compile_template(TEMPLATES["amend_po"], {"job_type": "amend_po", "objective": "amend"})
    await w.eng.submit_plan(job, plan)
    return job


def ledger_rows(w: World, action: str) -> list[tuple]:
    return rows(w.harness, "SELECT status, node_id FROM idempotency_ledger WHERE action=?", action)


async def test_amend_needs_its_own_approval_and_an_old_receipt_cannot_authorise_it(world: World):
    w = world
    po = await issued_po(w)
    job = await amend_job(w, "amend-own-approval")
    await upload(w, job, po, rev="A", amount=480_000)
    t = await w.ticket(job, f"Approve AMENDMENT of {po} v1 to v2")
    effects = w.diff(t["hitl_id"])["effects"]
    assert [(e["action"], e["node_id"]) for e in effects] == [("amend_po", "amend")]  # the packet renders ONLY the amend
    assert effects[0]["args"]["expected_version"] == 1 and effects[0]["args"]["amount_usd"] == 480_000
    assert "po_amendment_evidence rev A" in effects[0]["args"]["reason"]
    assert rows(w.erp, "SELECT COUNT(*) FROM po_versions WHERE po_number=? AND version=2", po) == [(0,)]
    # a receipt for the original issue_po (on the same node) does not release the amend
    await approve_one(w.eng, job, "erp", "issue_po", {"po_number": po, "version": 1, "hitl_approval_id": "x", **ISSUE}, "COMMIT",
                      for_node="amend")
    with pytest.raises(ledger.DispatchRefused):
        await ledger.side_effect(w.eng, job_id=job, node_id="amend", connector="erp", action="amend_po",
                                 args=effects[0]["args"], mode="COMMIT")
    assert rows(w.erp, "SELECT COUNT(*) FROM po_versions WHERE po_number=?", po) == [(1,)]
    assert w.status(job)["amend"] != "SUCCEEDED"


async def test_changed_evidence_invalidates_the_pending_amend_approval_then_one_amend_is_dispatched(world: World):
    w = world
    po = await issued_po(w)
    job = await amend_job(w, "amend-evidence")
    await upload(w, job, po, rev="A", amount=480_000)
    old = await w.ticket(job, "Approve AMENDMENT")
    await upload(w, job, po, rev="B", amount=470_000)  # the evidence changed BEFORE dispatch
    assert rows(w.harness, "SELECT status FROM hitl_requests WHERE hitl_id=?", old["hitl_id"]) == [("SUPERSEDED",)]
    with pytest.raises(EngineError, match="STALE_NONCE"):
        await w.eng.resolve_hitl(hitl_id=old["hitl_id"], decision_nonce=old["decision_nonce"], decision="approve",
                                 option_id="approve", resolved_by="script:pm")
    assert rows(w.erp, "SELECT COUNT(*) FROM po_versions WHERE po_number=?", po) == [(1,)]  # nothing amended on the old packet
    new = await w.ticket(job, "Approve AMENDMENT")
    assert new["hitl_id"] != old["hitl_id"]
    assert w.diff(new["hitl_id"])["effects"][0]["args"]["amount_usd"] == 470_000
    await w.decide(job, "Approve AMENDMENT")
    # one dispatch, visible in the ERP store and the ledger
    assert rows(w.erp, "SELECT version, amount_usd, reason FROM po_versions WHERE po_number=? ORDER BY version", po)[1][:2] == (2, 470_000)
    assert "rev B" in rows(w.erp, "SELECT reason FROM po_versions WHERE po_number=? AND version=2", po)[0][0]
    assert w.po()[0][1:] == ("PENDING_APPROVAL", 470_000)
    assert ledger_rows(w, "amend_po") == [("COMMITTED", "amend")]
    assert rows(w.harness, "SELECT COUNT(*) FROM dispatch_receipts WHERE status='CONSUMED' AND effect_node_id='amend'") == [(1,)]
    out = w.out(job, "amend")
    assert (out["version"], out["superseded_version"], out["status"]) == (2, 1, "PENDING_APPROVAL")
    dom = (await w.domain(job))["domain"]["purchase_orders"]
    assert [(p["reached"], p["detail"]["version"]) for p in dom] == [("AMENDMENT_PENDING", 2)]


async def test_restart_does_not_duplicate_the_amend(world: World, tmp_path: Path):
    w = world
    po = await issued_po(w)
    job = await amend_job(w, "amend-restart")
    await upload(w, job, po, rev="A", amount=480_000)
    await w.decide(job, "Approve AMENDMENT")
    args = w.diff(rows(w.harness, "SELECT hitl_id FROM hitl_requests WHERE title LIKE 'Approve AMENDMENT%'")[0][0])["effects"][0]["args"]
    await w.eng.close()  # a restart: the first engine goes away (the fixture's own close is made a no-op below)
    w.eng.close = _noop
    store = ErpStore(tmp_path / "erp.db", blob_dir=tmp_path / "blobs")
    mail = SandboxMail(tmp_path / "mail.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, **submittal_handlers({})},
                 connectors={"email": mail}, clock=SimClock(), retry_base_seconds=0.01)
    eng.connectors["erp"] = ApprovedErpConnector(ErpConnector(store), eng, None)
    await eng.start()
    await eng.run_until_quiescent()
    again = await ledger.side_effect(eng, job_id=job, node_id="amend", connector="erp", action="amend_po", args=args, mode="COMMIT")
    assert again["version"] == 2
    await eng.close()
    store.close()
    mail.close()
    assert rows(w.erp, "SELECT version FROM po_versions WHERE po_number=? ORDER BY version", po) == [(1,), (2,)]
    assert ledger_rows(w, "amend_po") == [("COMMITTED", "amend")]


async def _noop() -> None:
    return None


class LostAnswerErp:
    """The ERP commits the amend, then the answer is lost (the E5 outcome-unknown shape); the lookup proves nothing."""

    name = "erp"

    def __init__(self, inner: Any) -> None:
        self.inner, self.acts = inner, 0

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        self.acts += 1
        await self.inner.act(action, args, idempotency_key=idempotency_key, mode=mode)

        class Lost(Exception):
            outcome_unknown = True
        raise Lost("connection reset after send")

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        return None


async def test_unknown_outcome_amend_is_never_blindly_resent(world: World):
    w = world
    po = await issued_po(w)
    lost = LostAnswerErp(ErpConnector(w.store))
    w.eng.connectors["erp"] = lost
    job = await amend_job(w, "amend-unknown")
    await upload(w, job, po, rev="A", amount=480_000)
    await w.decide(job, "Approve AMENDMENT")
    assert ledger_rows(w, "amend_po") == [("UNKNOWN_OUTCOME", "amend")] and lost.acts == 1
    await w.eng.run_until_quiescent()
    await w.eng.run_until_quiescent()
    assert lost.acts == 1  # parked, not re-sent
    assert rows(w.erp, "SELECT COUNT(*) FROM po_versions WHERE po_number=?", po) == [(2,)]  # and the ERP holds exactly one v2
    assert w.status(job)["amend"] != "SUCCEEDED"


async def test_amend_fails_closed_when_mcp_erp_lifecycle_is_not_enabled(tmp_path: Path):
    seed_database(tmp_path / "erp.db")
    with ExitStack() as cleanup:
        proc = ServerProc("mcp_erp", tmp_path, ["--blob-dir", str(tmp_path / "blobs"), "--db", str(tmp_path / "erp.db")])
        cleanup.callback(proc.stop)
        proc.start()
        endpoint = McpEndpoint("mcp-erp", proc.url)
        eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, **submittal_handlers({"mcp-erp": endpoint})},
                     connectors={}, clock=SimClock(), retry_base_seconds=0.01)
        await eng.start()
        w = World(tmp_path, eng, None, None)  # type: ignore[arg-type]
        job = await amend_job(w, "amend-no-lifecycle")
        await upload(w, job, "PO-X", rev="A", amount=1_000)
        assert "CAPABILITY_UNAVAILABLE" in w.error(job, "amend_approval") and "--enable-lifecycle" in w.error(job, "amend_approval")
        assert w.status(job)["amend_approval"] == "FAILED" and (await eng.job_state(job))["open_hitl"] == []
        assert rows(w.harness, "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]
        await endpoint.close()
        await eng.close()


# ========================================================================= plain-text email quote -> leveling
def eml(body: str, mid: str, *, attach: tuple[str, bytes] | None = None) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "sales@v-x.sandbox.invalid", "buyer@amber.local", "Quote", mid
    m["Date"] = "Mon, 07 Dec 2026 09:00:00 +0000"
    m.set_content(body)
    if attach:
        m.add_attachment(attach[1], maintype="application", subtype="pdf", filename=attach[0])
    return m.as_bytes()


TEXT_QUOTE = ("Our firm lump sum total is $1,250,000 for the full package.\n"
              "Lead time is 20 weeks after receipt of order.\nThis quote is valid for 60 days.\nNo exclusions.\n")


def unit_extract(body: bytes) -> dict[str, Any]:
    from mcp_doc_parser.emailquote import extract_email_quote
    from mcp_gmail.mime_parser import parse_rfc822
    p = parse_rfc822(body)
    return extract_email_quote(p.body_text, email_id=p.message_id)


def test_currency_and_credit_are_never_read_as_a_dollar_price():
    for body, field, reason in (
            (TEXT_QUOTE.replace("$1,250,000", "EUR 1,250,000 ($1,250,000)"), "currency", "NON_USD_CURRENCY"),
            (TEXT_QUOTE.replace("$1,250,000", "-$1,250,000"), "price", "NEGATIVE_AMOUNT"),
            (TEXT_QUOTE.replace("$1,250,000", "($1,250,000)"), "price", "NEGATIVE_AMOUNT")):
        q = unit_extract(eml(body, "<c@x.invalid>"))
        assert q["status"] == "NEEDS_CLARIFICATION" and q["clarification"]["reasons"][field] == reason, (body, q["clarification"])
        assert "price" not in q["fields"]


def test_email_quote_envelope_is_a_valid_cited_quote_with_exact_cents_and_reported_rounding():
    from amber_specialist_common.blobio import get_json  # noqa: F401
    from mcp_bid_leveler.email_quote import email_quote_envelope
    from mcp_gmail.mime_parser import email_span_citation
    raw = eml(TEXT_QUOTE.replace("$1,250,000", "$1,250,000.50").replace("No exclusions.", "Exclusions: freight, spare parts."), "<c2@x.invalid>")
    q = unit_extract(raw)
    env, meta = email_quote_envelope(
        extraction=q, cite=lambda s: email_span_citation(raw=raw, message_id="<c2@x.invalid>", start=s["char_start"], end=s["char_end"]),
        vendor_id="V-X", rev="A", package_id="PKG", scope_items=["Main switchboard", "Freight"], quote_date=None)
    assert meta["price_cents"] == 125_000_050 and env["result"]["printed_total"]["amount"] == 1_250_001
    assert [w["code"] for w in env["warnings"]] == ["QUOTE_VALIDITY", "EMAIL_QUOTE_EXCLUSIONS", "AMOUNT_CENTS_ROUNDED"] \
        and env["hitl"]["reasons"][0]["severity"] == "MEDIUM"
    assert {k: v["status"] for k, v in env["result"]["scope"].items()} == {"Main switchboard": "INCLUDED_ZERO", "Freight": "EXCLUDED"}
    ids = {c["citation_id"] for c in env["citations"]}
    assert env["result"]["printed_total"]["citation_id"] in ids and all(c["anchor_type"] == "EMAIL_SPAN" and c["verified"] for c in env["citations"])


# ----------------------------------------------------------------------------------- through real amberd + specialists
from amber_connectors_sdk.blobs import BlobStore  # noqa: E402
from mcp import Client  # noqa: E402
from test_wave2_procurement_e2e import (  # noqa: E402
    AMBERD, RENDERED, World as Wave2World, approve, artifact, call, receive, start_job, submit_context, ticket, until_state,
)

PDF_B = (RENDERED / "quote_VB_revB.pdf").read_bytes()


async def receive_raw(c: Client, job: str, vendor: str, raw: bytes, mid: str) -> dict[str, Any]:
    return (await call(c, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "vendor_email", "dedupe_key": f"email:{mid}",
        "payload": {"vendor_id": vendor, "kind": "vendor_response", "message_id": mid,
                    "artifacts": [artifact(f"quote:{vendor}", raw, "SOURCE_EMAIL", "message/rfc822", "A")]}}))["result"]


async def open_titles(c: Client, job: str) -> list[str]:
    return [t["title"] for t in (await call(c, AMBERD, "get_job_state", {"job_id": job}))["result"]["open_hitl"]]


def specialists_world(tmp_path: Path, cleanup: ExitStack) -> Wave2World:
    w = Wave2World(tmp_path, cleanup)
    w.start_specialists()
    return w


async def test_plain_text_vendor_reply_becomes_cited_leveling_input(tmp_path: Path):
    with ExitStack() as cleanup:
        world = specialists_world(tmp_path, cleanup)
        amberd = world.start_amberd()
        async with Client(amberd) as c:
            job = await start_job(c, request_id="q54-text", pool=("V-A", "V-B"))
            await submit_context(c, job)
            await approve(c, await ticket(c, world, job, "Approve RFQs"))
            await receive(c, job, "V-A", "email_VA_quote.eml")
            raw = eml(TEXT_QUOTE, "<vb-text-1@v-b.sandbox.invalid>")
            await receive_raw(c, job, "V-B", raw, "<vb-text-1@v-b.sandbox.invalid>")
            award = await ticket(c, world, job, "Infeasible award")  # V-B is unverifiable on tech (no datasheet in text), V-A is late
            q = world.node_output(job, "quote:V-B")
            assert q["source"] == "EMAIL_TEXT" and q["price_cents"] == 125_000_000 and q["excluded_from_leveling"] is False
            assert not [t for t in await open_titles(c, job) if "Clarify" in t or "disagree" in t]  # no ticket for a clean text quote
            level = world.node_output(job, "level_bids")
            row = next(r for r in level["result"]["bid_tab"] if r["vendor_id"] == "V-B")
            assert row["line_item_sum"] == row["printed_total"] == 1_250_000 and row["leveled_total"] == 1_250_000 and row["arithmetic_ok"]
            assert level["citations"], "level_bids returned no citations"
            rec = world.node_output(job, "recommend")
            assert "V-B" in {v["vendor_id"] for v in rec["verdicts"]}
            # every number in V-B's quote points at a verified EMAIL_SPAN of the raw message
            blob = json.loads(BlobStore(world.blobs).get(q["result_ref"]))
            spans = {x["citation_id"]: x for x in blob["citations"]}
            assert blob["result"]["printed_total"]["citation_id"] in spans
            for x in spans.values():
                assert x["anchor_type"] == "EMAIL_SPAN" and x["verified"] and x["quoted_text"] in raw.decode()
            assert spans[blob["result"]["printed_total"]["citation_id"]]["quoted_text"] == "$1,250,000"
            await approve(c, award)


async def test_contradictory_or_unresolved_quote_evidence_opens_a_ticket_and_is_excluded(tmp_path: Path):
    with ExitStack() as cleanup:
        world = specialists_world(tmp_path, cleanup)
        amberd = world.start_amberd()
        async with Client(amberd) as c:
            job = await start_job(c, request_id="q54-conflict", pool=("V-A", "V-B", "V-C"))
            await submit_context(c, job)
            await approve(c, await ticket(c, world, job, "Approve RFQs"))
            await receive(c, job, "V-A", "email_VA_quote.eml")
            # V-B: the text says $1,000,000 but the attached quote prints $1,294,350
            mid_b = "<vb-conflict-1@v-b.sandbox.invalid>"
            body_b = "Our total is $1,000,000. Lead time 34 weeks ARO. Valid 60 days. No exclusions.\n"
            await receive_raw(c, job, "V-B", eml(body_b, mid_b, attach=("quote_VB_revB.pdf", PDF_B)), mid_b)
            # V-C: a text quote in another currency
            mid_c = "<vc-eur-1@v-c.sandbox.invalid>"
            await receive_raw(c, job, "V-C", eml(TEXT_QUOTE.replace("$1,250,000", "EUR 1,250,000"), mid_c), mid_c)
            conflict = await ticket(c, world, job, "V-B email text and attachment disagree")
            clarify = await ticket(c, world, job, "Clarify V-C email quote")
            assert conflict["trigger_type"] == "EVIDENCE_CONFLICT" and conflict["citation_ids"]
            assert "price" in conflict["title"] and "currency" in clarify["question"]
            await approve(c, conflict)  # approve = the first option: hold
            await approve(c, clarify)
            await ticket(c, world, job, "Infeasible award")  # acknowledges the V-A arithmetic escalation on the way
            state = (await call(c, AMBERD, "get_job_state", {"job_id": job}))["result"]
            level = world.node_output(job, "level_bids")["result"]
            assert sorted((e["vendor_id"], e["reason"]) for e in level["excluded"]) == [("V-B", "INCOMPLETE"), ("V-C", "INCOMPLETE")]
            assert [r["vendor_id"] for r in level["bid_tab"]] == ["V-A"]  # neither contradictory figure entered leveling
            for v in ("V-B", "V-C"):
                assert world.node_output(job, f"quote:{v}")["excluded_from_leveling"] is True
            rec = world.node_output(job, "recommend")
            assert {v["vendor_id"]: v["reasons"] for v in rec["verdicts"] if v["vendor_id"] != "V-A"} == {
                "V-B": ["excluded:INCOMPLETE"], "V-C": ["excluded:INCOMPLETE"]}
            assert state["status"] != "FAILED"
