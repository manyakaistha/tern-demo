"""E6 (#40): complete construction workflows. ALL non-live.

Real engine + real SQLite files (harness.db, erp.db, mail.db) + the real receipt/ledger gate, with the real ``ErpStore`` /
``ErpConnector`` and the sandbox mail provider. Nothing contacts a vendor, a mail provider or a real ERP; no real PO exists.
The few ``test.*`` handlers are glue only (static data in, the PO draft effect out); every assertion is on ERP rows, ledger
rows, receipt rows, mail rows or ticket rows, never on mocks.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness import ledger
from amber_harness.clock import SimClock
from amber_harness.completion import completion
from amber_harness.construction import (
    ApprovedErpConnector, check_issue_order, find_disagreements, hard_gates, rfq_packet,
)
from amber_harness.core import EngineError
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import IdentityMandateGate, MandateDenied
from amber_harness.receipts import effect_record
from amber_harness.store import HarnessStore
from amber_harness.submittal_nodes import ReplyReport, submittal_handlers
from amber_harness.submittal_replies import extract_reply
from mcp_doc_parser.emailquote import extract_email_quote
from mcp_erp.connector import ErpConnector
from mcp_erp.lifecycle import po_state
from mcp_erp.seed import seed_database
from mcp_erp.store import ErpStore
from mcp_gmail.mime_parser import parse_rfc822, verify_span

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402

pytestmark = pytest.mark.anyio

ITEM, BUDGET, SPEC = "EQ-26-2300-002", "26-2300-002", "26 23 00"
AS_OF, ORDER_BY, NEED, LEAD = "2027-03-01", "2027-03-15", "2027-09-01", 154
AMOUNT, QTY, VENDOR = 500_000, 4, "V-B"


def rows(db: Path, sql: str, *a: Any) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


# ===================================================================================== glue handlers (test only)
class Static:
    node_type, version, side_effecting = "test.static", "0.1.0", False

    async def run(self, ctx, params):
        return params["value"]


class Draft:
    """The PO DRAFT effect (what ``procurement.po_draft`` renders), against the in-process ERP connector."""

    node_type, version, side_effecting = "test.draft", "0.1.0", True

    @staticmethod
    def _e(p):
        return effect_record("erp", "create_po_draft", {"vendor_id": p["vendor_id"], "erp_item_id": ITEM, "budget_code": BUDGET,
                                                       "amount_usd": p["amount_usd"], "terms": {"quote_rev": "B"},
                                                       "hitl_approval_id": "AWARD-APPROVAL-1"}, "DRAFT")

    async def preview(self, ctx, params, pending):
        return [self._e(params)]

    async def run(self, ctx, params):
        await ctx.inputs()
        e = self._e(params)
        return await ctx.side_effect(e["connector"], e["action"], e["args"], mode=e["mode"])


class World:
    def __init__(self, tmp: Path, eng: Engine, store: ErpStore, mail: SandboxMail) -> None:
        self.tmp, self.eng, self.store, self.mail = tmp, eng, store, mail
        self.harness, self.erp, self.maildb = tmp / "harness.db", tmp / "erp.db", tmp / "mail.db"

    async def job(self, name: str = "e6") -> str:
        job, _ = await self.eng.create_job(goal_text=name, client_request_id=f"req-{name}-0001",
                                           goal_spec={"job_type": "generic", "objective": "t"})
        return job

    def out(self, job: str, node: str) -> dict[str, Any]:
        [(ref,)] = rows(self.harness, "SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?", job, node)
        return json.loads(self.eng.store.blobs.get(ref))

    def status(self, job: str) -> dict[str, str]:
        return dict(rows(self.harness, "SELECT node_id, status FROM dag_nodes WHERE job_id=?", job))

    def error(self, job: str, node: str) -> str:
        return rows(self.harness, "SELECT last_error FROM dag_nodes WHERE job_id=? AND node_id=?", job, node)[0][0] or ""

    async def ticket(self, job: str, contains: str) -> dict[str, Any]:
        ts = [t for t in (await self.eng.job_state(job))["open_hitl"] if contains in t["title"]]
        assert len(ts) == 1, [t["title"] for t in (await self.eng.job_state(job))["open_hitl"]]
        return ts[0]

    def diff(self, hitl_id: str) -> dict[str, Any]:
        return json.loads(rows(self.harness, "SELECT proposed_diff FROM hitl_requests WHERE hitl_id=?", hitl_id)[0][0])

    async def decide(self, job: str, contains: str, option: str = "approve", who: str = "script:pm") -> dict[str, Any]:
        t = await self.ticket(job, contains)
        r = await self.eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="reject" if option == "reject" else "approve",
                                        option_id=option, resolved_by=who)
        await self.eng.run_until_quiescent()
        return r

    async def run(self, job: str, plan: dict[str, Any]) -> None:
        await self.eng.submit_plan(job, plan)
        await self.eng.run_until_quiescent()

    async def domain(self, job: str) -> dict[str, Any]:
        return await self.eng.store.read(lambda c: completion(c, job))

    def po(self, sql_tail: str = "") -> list[tuple]:
        return rows(self.erp, "SELECT po_number, status, amount_usd FROM purchase_orders " + sql_tail)


@pytest.fixture
async def world(tmp_path: Path):
    seed_database(tmp_path / "erp.db")
    store = ErpStore(tmp_path / "erp.db", blob_dir=tmp_path / "blobs")
    mail = SandboxMail(tmp_path / "mail.db")
    handlers = {**BUILTIN_HANDLERS, "test.static": Static(), "test.draft": Draft(), **submittal_handlers({})}
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers=handlers, connectors={"email": mail}, clock=SimClock(),
                 retry_base_seconds=0.01)
    eng.connectors["erp"] = ApprovedErpConnector(ErpConnector(store), eng, None)
    await eng.start()
    yield World(tmp_path, eng, store, mail)
    await eng.close()
    store.close()
    mail.close()


def static(nid: str, value: Any) -> dict[str, Any]:
    return {"id": nid, "type": "test.static", "params": {"value": value}}


# ============================================================================================ F27: RFQ distribution
PACKAGE = {"package_id": "SWG-480V-DC02", "description": "480V switchgear lineup", "spec_section": SPEC,
           "scope_items": ["Main switchboard SWBD-1", "Feeder breakers (12)"], "drawing_refs": ["E-201 rev C", "E-305"],
           "spec_refs": ["26 23 00 s2.3"], "due_date": "2027-03-15", "return_instructions": "Reply to this email with a PDF quote."}


async def directory(w: World) -> dict[str, Any]:
    return {"result": await w.store.list_vendors(SPEC, True)}


def rfq_plan(dirv: dict[str, Any], vendors: list[str], *, approve: bool = True) -> dict[str, Any]:
    nodes = [static("dir", dirv), {"id": "packets", "type": "rfq.packet", "params": {
        "directory": "dir", "package": PACKAGE, "vendor_ids": vendors, "erp_item_id": ITEM}},
        {"id": "send", "type": "rfq.send", "params": {"packets": "packets"}}]
    edges = [["dir", "packets"], ["packets", "send"]]
    if approve:
        nodes.insert(2, {"id": "approve", "type": "hitl.approval", "params": {"title": "Approve RFQ distribution"}})
        edges = [["dir", "packets"], ["packets", "approve"], ["approve", "send"], ["packets", "send"]]
    return {"nodes": nodes, "edges": edges}


def test_rfq_packet_carries_scope_refs_due_date_and_return_instructions_and_refuses_incomplete_packages():
    v = {"vendor_id": "V-A", "rfq_email": "rfq@v-a.sandbox.invalid"}
    p = rfq_packet(package=PACKAGE, vendor=v)
    for needle in ("Main switchboard SWBD-1", "E-201 rev C", "26 23 00 s2.3", "Quote due: 2027-03-15", "Reply to this email"):
        assert needle in p["body_text"]
    assert p == rfq_packet(package=PACKAGE, vendor=v) and p["to_addrs"] == ["rfq@v-a.sandbox.invalid"]  # deterministic
    for bad in ({**PACKAGE, "scope_items": []}, {**PACKAGE, "drawing_refs": [], "spec_refs": []},
                {**PACKAGE, "due_date": "next Friday"}, {**PACKAGE, "return_instructions": " "}):
        with pytest.raises(EngineError, match="RFQ"):
            rfq_packet(package=bad, vendor=v)


async def test_rfq_goes_out_only_after_approval_and_exactly_as_approved(world: World):
    w, job = world, await world.job("rfq")
    await w.run(job, rfq_plan(await directory(w), ["V-A", "V-B"]))
    t = await w.ticket(job, "Approve RFQ distribution")
    assert rows(w.maildb, "SELECT COUNT(*) FROM mail_messages") == [(0,)] and rows(w.erp, "SELECT COUNT(*) FROM rfq_packages") == [(0,)]
    effects = w.diff(t["hitl_id"])["effects"]
    assert sorted(e["action"] for e in effects) == ["create_rfq", "send_email", "send_email"]  # the ticket shows every packet
    assert {e["vendor_id"] for e in effects if e["action"] == "send_email"} == {"V-A", "V-B"}
    await w.decide(job, "Approve RFQ distribution")
    assert w.status(job)["send"] == "SUCCEEDED"
    sent = rows(w.maildb, "SELECT to_addrs, subject, body_text FROM mail_messages ORDER BY to_addrs")
    assert len(sent) == 2 and all("Quote due: 2027-03-15" in b and "E-201 rev C" in b for _, _, b in sent)
    assert rows(w.erp, "SELECT status FROM rfq_packages") == [("ISSUED",)]
    assert rows(w.erp, "SELECT vendor_id FROM rfq_invitations ORDER BY 1") == [("V-A",), ("V-B",)]
    assert rows(w.harness, "SELECT status, consumed_idem_key IS NOT NULL FROM dispatch_receipts") == [("CONSUMED", 1)] * 3


async def test_rfq_send_without_an_approval_is_refused_and_nothing_leaves(world: World):
    w, job = world, await world.job("rfq-noapp")
    await w.run(job, rfq_plan(await directory(w), ["V-A"], approve=False))
    assert w.status(job)["send"] == "FAILED" and "no receipt" in w.error(job, "send")
    assert rows(w.maildb, "SELECT COUNT(*) FROM mail_messages") == [(0,)] and rows(w.erp, "SELECT COUNT(*) FROM rfq_packages") == [(0,)]
    assert rows(w.harness, "SELECT COUNT(*) FROM idempotency_ledger") == [(0,)]


async def test_rfq_is_never_prepared_for_a_vendor_the_erp_does_not_list(world: World):
    w, job = world, await world.job("rfq-novendor")
    await w.run(job, rfq_plan(await directory(w), ["V-X"]))  # V-X is not an ERP vendors row
    assert w.status(job)["packets"] == "FAILED" and "V-X" in w.error(job, "packets")
    assert rows(w.maildb, "SELECT COUNT(*) FROM mail_messages") == [(0,)]


# ====================================================================================== F28: plain-text email quotes
GOOD = ("Hi,\n\nOur firm price for the 480V switchgear lineup is $1,294,350.50 delivered. This quote is valid for 30 days.\n"
        "Lead time is 22 weeks ARO.\nExclusions: freight to site, temporary power, and commissioning.\n\n"
        "> On Mon, buyer wrote:\n> price was $9 total\n\nRegards,\nV-B Sales\n")


def eml(body: str, mid: str = "<q1@v-b.sandbox.invalid>") -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "sales@v-b.sandbox.invalid", "buyer@amber.local", "Quote", mid
    m["Date"] = "Mon, 01 Mar 2027 10:00:00 +0000"
    m.set_content(body)
    return m.as_bytes()


def test_plain_text_quote_yields_exact_email_span_citations_verified_against_the_raw_message():
    raw = eml(GOOD)
    parsed = parse_rfc822(raw)
    q = extract_email_quote(parsed.body_text, email_id=parsed.message_id)
    assert q["status"] == "COMPLETE" and q["clarification"] is None
    assert q["fields"]["price"]["amount_cents"] == 129_435_050 and q["fields"]["price"]["amount"] == "1294350.50"
    assert q["fields"]["validity"]["days"] == 30 and q["fields"]["lead_time"]["max_days"] == 154
    assert q["fields"]["exclusions"]["items"] == ["freight to site", "temporary power", "commissioning"]
    for name, f in q["fields"].items():
        c = f["citation"]
        assert c["anchor_type"] == "EMAIL_SPAN" and c["email_id"] == parsed.message_id
        assert parsed.body_text[c["char_start"]:c["char_end"]] == c["quoted_text"], name
        assert verify_span(raw, c["char_start"], c["char_end"], c["quoted_text"]), name  # the E2 verifier agrees
    assert "$9" not in json.dumps(q)  # quoted reply history is not this message's quote


@pytest.mark.parametrize("body,field,reason", [
    ("Thanks for the RFQ. We will send pricing next week.", "price", "MISSING"),
    ("Total $10,000. Option B total $12,000. Valid 30 days. 8 weeks lead time. No exclusions.", "price", "CONFLICTING_PRICES"),
    ("Price approximately $10,000 total. Valid 30 days. 8 weeks lead time. No exclusions.", "price", "NON_BINDING_PRICE"),
    ("Price is $1.2M total. Valid 30 days. 8 weeks lead time. No exclusions.", "price", "UNSUPPORTED_AMOUNT_FORMAT"),
    ("Total $10,000. Valid 30 days. No exclusions.", "lead_time", "MISSING"),
    ("Total $10,000. 8 weeks lead time. No exclusions.", "validity", "MISSING"),
    ("Total $10,000. Valid 30 days. 8 weeks lead time.", "exclusions", "MISSING"),
    ("Total $10,000. Valid 30 days. Lead time 8 weeks. Lead time 20 weeks. No exclusions.", "lead_time", "CONFLICTING_STATEMENTS"),
])
def test_incomplete_or_ambiguous_email_quote_opens_a_clarification_and_is_never_guessed(body, field, reason):
    q = extract_email_quote(body, email_id="<x>")
    assert q["status"] == "NEEDS_CLARIFICATION"
    assert field in q["clarification"]["fields_needed"] and q["clarification"]["reasons"][field] == reason
    assert field not in q["fields"] and len(q["clarification"]["questions"]) == len(q["clarification"]["fields_needed"])


async def test_service_extracts_a_text_only_eml_from_the_blob_store(tmp_path: Path):
    from amber_connectors_sdk.blobs import BlobStore
    from mcp_doc_parser.service import Service
    blobs = BlobStore(tmp_path / "b")
    aid, _ = blobs.put_bytes(eml(GOOD))
    q = await Service(blobs).extract_email_quote(aid)
    assert q["status"] == "COMPLETE" and q["email_id"] == "<q1@v-b.sandbox.invalid>"


async def email_quote_job(w: World, body: str, name: str) -> str:
    job = await w.job(name)
    await w.eng.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key=f"q:{name}", payload={},
                                      artifacts=[{"logical_name": "quote_email:V-B", "kind": "SOURCE_EMAIL",
                                                  "mime_type": "message/rfc822", "content_b64": __import__("base64").b64encode(eml(body)).decode()}])
    await w.run(job, {"nodes": [{"id": "quote", "type": "procurement.email_quote",
                                 "params": {"logical_name": "quote_email:V-B", "vendor_id": "V-B"}}], "edges": []})
    return job


async def test_email_quote_node_extracts_a_complete_quote_without_a_ticket(world: World):
    job = await email_quote_job(world, GOOD, "eq-ok")
    out = world.out(job, "quote")
    assert out["status"] == "EXTRACTED" and out["price_cents"] == 129_435_050 and not out["excluded_from_leveling"]
    assert all(c["anchor_type"] == "EMAIL_SPAN" for c in out["citations"]) and (await world.eng.job_state(job))["open_hitl"] == []


async def test_email_quote_node_opens_a_clarification_ticket_and_holds_the_vendor_out_of_leveling(world: World):
    job = await email_quote_job(world, "Our price is approximately $1.3M. Valid 30 days.", "eq-bad")
    t = await world.ticket(job, "Clarify V-B email quote")
    assert t["trigger_type"] == "MISSING_DATA" if "trigger_type" in t else True
    d = world.diff(t["hitl_id"])
    assert set(d["clarification"]["fields_needed"]) == {"price", "lead_time", "exclusions"} and d["clarification"]["questions"]
    assert world.status(job)["quote"] in ("WAITING", "RUNNING", "READY")  # the node is parked on the ticket, not crashed
    await world.decide(job, "Clarify V-B email quote", option="hold")
    out = world.out(job, "quote")
    assert out["status"] == "CLARIFICATION_OPEN" and out["excluded_from_leveling"] is True and "price_cents" not in out


# ================================================================================== F30: specialist disagreements
CLAIMS = [{"subject": "V-B", "specialist": "mcp-spec-compliance", "stance": "SUPPORTS_AWARD", "confidence": 0.99,
           "summary": "meets 26 23 00 incl. 65 kAIC", "citations": [{"anchor_type": "XLSX_CELL", "sheet_cell": "Clarifications!B4"}]},
          {"subject": "V-B", "specialist": "mcp-schedule-risk", "stance": "OPPOSES_AWARD", "confidence": 0.2,
           "summary": "154 day lead time misses the 2027-09-01 need date", "citations": [{"anchor_type": "EMAIL_SPAN", "char_start": 10, "char_end": 40}]},
          {"subject": "V-A", "specialist": "mcp-spec-compliance", "stance": "SUPPORTS_AWARD", "summary": "compliant", "citations": []}]


def test_disagreement_keeps_every_claim_and_ignores_confidence():
    [d] = find_disagreements(CLAIMS)
    assert d["subject"] == "V-B" and d["blocks_award"] and d["stances"] == ["OPPOSES_AWARD", "SUPPORTS_AWARD"]
    assert [c["specialist"] for c in d["claims"]] == ["mcp-spec-compliance", "mcp-schedule-risk"]  # both, in order
    assert d["claims"][0]["citations"] and d["claims"][1]["citations"] and d["evidence_requests"]
    assert find_disagreements([c for c in CLAIMS if c["subject"] == "V-A"]) == []
    with pytest.raises(EngineError):
        find_disagreements([{"subject": "V", "specialist": "s"}])


def guard_plan(*, claims: list[dict], budget: dict, extra: dict | None = None) -> dict[str, Any]:
    return {"nodes": [static("budget", budget),
                      {"id": "dis", "type": "procurement.disagreements", "params": {"claims": claims}},
                      {"id": "guard", "type": "procurement.award_guard", "params": {
                          "disagreements": "dis", "budget": "budget", "amount_usd": AMOUNT, "as_of_date": AS_OF,
                          "order_by_date": ORDER_BY, "required_on_site": NEED, "lead_time_days": LEAD, **(extra or {})}},
                      {"id": "award", "type": "hitl.approval", "params": {"title": "Approve award"}},
                      {"id": "draft", "type": "test.draft", "params": {"vendor_id": VENDOR, "amount_usd": AMOUNT}}],
            "edges": [["budget", "guard"], ["dis", "guard"], ["guard", "award"], ["award", "draft"]]}


async def budget_env(w: World) -> dict[str, Any]:
    return {"result": await w.store.get_budget(BUDGET)}


async def test_open_disagreement_blocks_the_award_until_a_person_decides_and_never_by_confidence(world: World):
    w, job = world, await world.job("dis-block")
    await w.run(job, guard_plan(claims=CLAIMS, budget=await budget_env(w)))
    t = await w.ticket(job, "Specialists disagree on V-B")  # 0.99 vs 0.2 confidence still needs a person
    d = w.diff(t["hitl_id"])["disagreement"]
    assert {c["specialist"] for c in d["claims"]} == {"mcp-spec-compliance", "mcp-schedule-risk"}
    assert [o["option_id"] for o in t["options"]] == ["adopt:OPPOSES_AWARD", "adopt:SUPPORTS_AWARD", "request_evidence"]
    assert w.status(job)["guard"] in ("PENDING", "BLOCKED", "READY") and "award" not in [n for n, s in w.status(job).items() if s == "SUCCEEDED"]
    await w.decide(job, "Specialists disagree on V-B", option="request_evidence")
    assert w.out(job, "dis")["blocked_subjects"] == ["V-B"]
    assert w.status(job)["guard"] == "FAILED" and "SPECIALIST_DISAGREEMENT_OPEN" in w.error(job, "guard")
    assert w.po() == [] and rows(w.harness, "SELECT COUNT(*) FROM hitl_requests WHERE title LIKE 'Approve award%'") == [(0,)]


async def test_a_human_decision_clears_the_guard_and_the_award_proceeds_to_a_draft_only(world: World):
    w, job = world, await world.job("dis-adopt")
    await w.run(job, guard_plan(claims=CLAIMS, budget=await budget_env(w)))
    await w.decide(job, "Specialists disagree on V-B", option="adopt:SUPPORTS_AWARD", who="script:pm")
    assert w.out(job, "dis")["decisions"][0]["basis"] == "HUMAN_DECISION" and w.out(job, "dis")["open"] == 0
    await w.decide(job, "Approve award")
    assert w.po() == [("PO-DC02-000123", "DRAFT", AMOUNT)]  # an award yields a DRAFT, never an issued PO


# =============================================================================== F31: budget and deadline hard gates
def test_hard_gates_budget_ceiling_order_by_and_required_on_site():
    ok = dict(amount_usd=AMOUNT, available_usd=AMOUNT, as_of=AS_OF, order_by=ORDER_BY, required_on_site=NEED, lead_time_days=LEAD)
    assert hard_gates(**ok) == []
    assert [g["code"] for g in hard_gates(**{**ok, "available_usd": AMOUNT - 1})] == ["BUDGET_CEILING"]
    assert hard_gates(**{**ok, "available_usd": AMOUNT - 1})[0]["over_by_usd"] == 1
    late = hard_gates(**{**ok, "as_of": "2027-03-16"})
    assert late[0]["code"] == "ORDER_BY_EXPIRED" and late[0]["days_late"] == 1
    far = hard_gates(**{**ok, "lead_time_days": 190})
    assert far[0]["code"] == "REQUIRED_ON_SITE_UNREACHABLE" and far[0]["earliest_arrival"] == "2027-09-07" and far[0]["days_late"] == 6
    assert [g["code"] for g in hard_gates(**{**ok, "as_of": "03/01/2027"})] == ["AS_OF_DATE_UNUSABLE"]  # fail closed
    assert [g["code"] for g in hard_gates(**{**ok, "order_by": "soon"})] == ["ORDER_BY_UNPARSEABLE"]


@pytest.mark.parametrize("extra,code", [({"amount_usd": 10**9}, "BUDGET_CEILING"), ({"as_of_date": "2027-03-16"}, "ORDER_BY_EXPIRED"),
                                        ({"lead_time_days": 365}, "REQUIRED_ON_SITE_UNREACHABLE")])
async def test_award_guard_fails_closed_before_any_approval_or_draft(world: World, extra, code):
    w, job = world, await world.job("gate-" + code.lower())
    await w.run(job, guard_plan(claims=[], budget=await budget_env(w), extra=extra))
    assert w.status(job)["guard"] == "FAILED" and code in w.error(job, "guard")
    assert (await w.eng.job_state(job))["open_hitl"] == [] and w.po() == []


# ====================================================================== F32-F35: PO issue / ack / amend / delivery
def po_plan(deliveries: int, *, amount: int = AMOUNT, lead: int = LEAD) -> dict[str, Any]:
    issue_params = {"draft": "draft", "budget": "budget", "amount_usd": amount, "ordered_qty": QTY, "as_of_date": AS_OF,
                    "order_by_date": ORDER_BY, "required_on_site": NEED, "lead_time_days": lead}
    nodes = [{"id": "award", "type": "hitl.approval", "params": {"title": "Approve award"}},
             {"id": "draft", "type": "test.draft", "params": {"vendor_id": VENDOR, "amount_usd": amount}},
             {"id": "issue_approval", "type": "po.issue_approval", "params": issue_params},
             {"id": "issue", "type": "po.issue", "params": {"approval": "issue_approval", "directory": "dir", "vendor_id": VENDOR}},
             {"id": "ack_wait", "type": "po.await_evidence", "params": {"evidence": "ack", "issue": "issue", "vendor_id": VENDOR}},
             {"id": "ack_appr", "type": "po.record_approval", "params": {"evidence": "ack_wait"}},
             {"id": "ack_rec", "type": "po.record", "params": {"evidence": "ack_wait", "approval": "ack_appr"}}]
    edges = [["award", "draft"], ["draft", "issue_approval"], ["budget", "issue_approval"], ["issue_approval", "issue"],
             ["dir", "issue"], ["issue", "ack_wait"], ["ack_wait", "ack_appr"], ["ack_appr", "ack_rec"], ["ack_wait", "ack_rec"]]
    prev = "ack_rec"
    for i in range(1, deliveries + 1):
        nodes += [{"id": f"d{i}_wait", "type": "po.await_evidence", "params": {"evidence": "delivery", "issue": "issue", "seq": i,
                                                                               "vendor_id": VENDOR}},
                  {"id": f"d{i}_appr", "type": "po.record_approval", "params": {"evidence": f"d{i}_wait"}},
                  {"id": f"d{i}_rec", "type": "po.record", "params": {"evidence": f"d{i}_wait", "approval": f"d{i}_appr"}}]
        edges += [[prev, f"d{i}_wait"], ["issue", f"d{i}_wait"], [f"d{i}_wait", f"d{i}_appr"], [f"d{i}_appr", f"d{i}_rec"],
                  [f"d{i}_wait", f"d{i}_rec"]]
        prev = f"d{i}_rec"
    return {"nodes": nodes, "edges": edges}


async def start_po_job(w: World, name: str, deliveries: int, **kw: Any) -> str:
    job = await w.job(name)
    plan = po_plan(deliveries, **kw)
    plan["nodes"] += [static("dir", await directory(w)), static("budget", await budget_env(w))]
    await w.run(job, plan)
    return job


def vendor_email(w: World) -> str:
    return rows(w.erp, "SELECT rfq_email FROM vendors WHERE vendor_id=?", VENDOR)[0][0]


async def reply(w: World, job: str, kind: str, seq: int, body: str, evidence: dict[str, Any], *, sender: str | None = None) -> None:
    [(po_mid,)] = rows(w.harness, "SELECT external_ref FROM idempotency_ledger WHERE job_id=? AND action='send_email'", job)
    await w.eng.submit_external_event(job_id=job, event_kind="vendor_email", dedupe_key=f"{kind}:{seq}:{body[:12]}", payload={
        "evidence_kind": kind, "evidence_seq": seq, "in_reply_to": po_mid, "from_addr": sender or vendor_email(w),
        "message_id": f"<{kind}{seq}@v-b.sandbox.invalid>", "body_text": body, "evidence": evidence})
    await w.eng.run_until_quiescent()


ACK_BODY = f"PO PO-DC02-000123 version 1 acknowledged. Price {AMOUNT:,} USD for quantity {QTY}, delivery 2027-08-15."
ACK = {"acked_version": 1, "acked_amount": f"{AMOUNT:,}", "acked_qty": QTY, "acked_delivery_date": "2027-08-15"}


async def test_draft_approval_never_authorises_the_issue_and_a_draft_is_never_issued_or_delivered(world: World):
    w = world
    job = await start_po_job(w, "po-draft-only", 0)
    await w.decide(job, "Approve award")
    assert w.po() == [("PO-DC02-000123", "DRAFT", AMOUNT)]
    issue_ticket = await w.ticket(job, "Approve ISSUE of PO-DC02-000123")
    award = rows(w.harness, "SELECT hitl_id FROM hitl_requests WHERE title='Approve award'")[0][0]
    assert issue_ticket["hitl_id"] != award
    # the draft's consumed receipt (and the award approval) can not release issue_po: there is no receipt for it
    args = {"po_number": "PO-DC02-000123", "version": 1, "hitl_approval_id": award, "ordered_qty": QTY, "as_of_date": AS_OF}
    with pytest.raises(ledger.DispatchRefused):
        await ledger.side_effect(w.eng, job_id=job, node_id="issue", connector="erp", action="issue_po", args=args, mode="COMMIT")
    assert w.po()[0][1] == "DRAFT" and rows(w.erp, "SELECT COUNT(*) FROM po_issues") == [(0,)]
    # the ERP itself also refuses to take the DRAFT's approval id as an issue approval
    with pytest.raises(ToolFailure, match="DRAFT approval"):
        await w.store.issue_po(idempotency_key="direct-1", **{**args, "hitl_approval_id": "AWARD-APPROVAL-1", "as_of_date": AS_OF}, **{k: v for k, v in ISSUE.items() if k not in args})
    # evidence-based completion: a draft is DRAFTED and handed off; never ISSUED / ACCEPTED / DELIVERED
    dom = await w.domain(job)
    assert [p["state"] for p in dom["domain"]["purchase_orders"]] == ["DRAFTED"] and dom["outcome"] is None
    await w.decide(job, "Approve ISSUE of PO-DC02-000123", option="reject")  # the issue is declined: the job ends on the draft
    assert w.po()[0][1] == "DRAFT" and rows(w.maildb, "SELECT COUNT(*) FROM mail_messages") == [(0,)]
    dom = await w.domain(job)
    assert [p["state"] for p in dom["domain"]["purchase_orders"]] == ["DRAFTED"]
    assert w.po()[0][1] != "ISSUED" and not any("issue_po" in m for m in dom["met"])


async def test_issue_needs_its_own_receipt_then_issues_commits_budget_and_notifies_the_supplier(world: World):
    w = world
    job = await start_po_job(w, "po-issue", 1)
    await w.decide(job, "Approve award")
    t = await w.ticket(job, "Approve ISSUE")
    effects = w.diff(t["hitl_id"])["effects"]
    assert sorted(e["action"] for e in effects) == ["issue_po", "send_email"]
    assert next(e for e in effects if e["action"] == "issue_po")["args"]["hitl_approval_id"] == t["hitl_id"]
    before = (await w.store.get_budget(BUDGET))["committed_usd"]
    await w.decide(job, "Approve ISSUE")
    assert w.po() == [("PO-DC02-000123", "ISSUED", AMOUNT)]
    assert (await w.store.get_budget(BUDGET))["committed_usd"] == before + AMOUNT
    [(to, subj)] = rows(w.maildb, "SELECT to_addrs, subject FROM mail_messages")
    assert vendor_email(w) in to and "PO-DC02-000123 v1" in subj
    dom = await w.domain(job)
    assert [p["reached"] for p in dom["domain"]["purchase_orders"]] == ["ISSUED"]  # issued, NOT accepted or delivered


async def test_blocked_gate_at_issue_opens_an_acknowledge_only_ticket_and_issues_nothing(world: World):
    w = world
    job = await start_po_job(w, "po-gate", 0, lead=400)  # earliest arrival is after the need date
    await w.decide(job, "Approve award")
    t = await w.ticket(job, "cannot be issued")
    assert w.diff(t["hitl_id"])["violations"][0]["code"] == "REQUIRED_ON_SITE_UNREACHABLE" and "effects" not in w.diff(t["hitl_id"])
    await w.decide(job, "cannot be issued", option="ack")
    assert w.out(job, "issue")["skipped"] == "GATE_BLOCKED" and w.po()[0][1] == "DRAFT"
    assert rows(w.maildb, "SELECT COUNT(*) FROM mail_messages") == [(0,)]


@pytest.mark.parametrize("sender,evidence,reason", [
    ("mallory@evil.example", ACK, "SENDER_NOT_A_CHASER_RECIPIENT"),
    (None, {**ACK, "acked_qty": 9}, "UNCITED_VALUE"),  # 9 does not occur in the message text
    (None, {k: v for k, v in ACK.items() if k != "acked_amount"}, "MISSING_FIELD")])
async def test_untrusted_uncited_or_incomplete_ack_evidence_is_rejected_and_writes_nothing(world: World, sender, evidence, reason):
    w = world
    job = await start_po_job(w, "po-badack-" + reason.lower()[:6], 1)
    await w.decide(job, "Approve award")
    await w.decide(job, "Approve ISSUE")
    await reply(w, job, "po_ack", 1, ACK_BODY, evidence, sender=sender)
    out = w.out(job, "ack_wait")
    assert out["items"] == [] and out["rejected"][0]["reason"] == reason
    assert (await w.eng.job_state(job))["open_hitl"] == [] and rows(w.erp, "SELECT COUNT(*) FROM po_acks") == [(0,)]


async def test_clean_ack_and_partial_delivery_end_in_a_handoff_not_a_completion(world: World):
    w = world
    job = await start_po_job(w, "po-clean", 1)
    await w.decide(job, "Approve award")
    await w.decide(job, "Approve ISSUE")
    await reply(w, job, "po_ack", 1, ACK_BODY, ACK)
    t = await w.ticket(job, "supplier ack")
    ev = w.diff(t["hitl_id"])["evidence"][0]
    assert ev["citation"]["anchor_type"] == "EMAIL_SPAN" and ACK_BODY[ev["citation"]["char_start"]:ev["citation"]["char_end"]] == ev["citation"]["quoted_text"]
    await w.decide(job, "supplier ack")
    assert rows(w.erp, "SELECT status, discrepancies FROM po_acks") == [("ACCEPTED", "[]")]
    assert [p["reached"] for p in (await w.domain(job))["domain"]["purchase_orders"]] == ["ACCEPTED"]
    body = "Delivered 3 units on 2027-08-20; 1 unit damaged in transit."
    await reply(w, job, "po_delivery", 1, body, {"received_qty": 3, "damaged_qty": 1, "received_on": "2027-08-20", "note": "1 unit damaged"})
    await w.decide(job, "supplier delivery")
    got = (await w.store.get_po("PO-DC02-000123"))
    assert got["state"] == "PARTIALLY_DELIVERED" and got["shortage_qty"] == 2 and [e["kind"] for e in got["open_exceptions"]] == ["DAMAGE"]
    assert (await w.eng.job_state(job))["status"] == "SUCCEEDED"
    dom = await w.domain(job)
    [po] = dom["domain"]["purchase_orders"]
    assert dom["outcome"] == "COMPLETED_WITH_HANDOFF"  # never COMPLETED: 2 units are still owed
    assert po["state"] == "HANDED_OFF" and po["reached"] == "PARTIALLY_DELIVERED" and po["detail"]["shortage_qty"] == 2
    assert "shortage of 2" in po["remaining"] and any("PARTIALLY_DELIVERED" in h and "shortage of 2" in h for h in dom["handed_off"])
    assert (await w.eng.job_state(job))["outcome"] == "COMPLETED_WITH_HANDOFF"


async def test_full_clean_delivery_is_the_only_thing_that_completes_the_job(world: World):
    w = world
    job = await start_po_job(w, "po-full", 1)
    await w.decide(job, "Approve award")
    await w.decide(job, "Approve ISSUE")
    await reply(w, job, "po_ack", 1, ACK_BODY, ACK)
    await w.decide(job, "supplier ack")
    await reply(w, job, "po_delivery", 1, "All 4 units received on 2027-08-20 in good order.",
                {"received_qty": 4, "received_on": "2027-08-20"})
    await w.decide(job, "supplier delivery")
    assert (await w.store.get_po("PO-DC02-000123"))["state"] == "DELIVERED"
    dom = await w.domain(job)
    assert dom["outcome"] == "COMPLETED" and [p["state"] for p in dom["domain"]["purchase_orders"]] == ["DELIVERED"]


# ---------------------------------------------------------------------------- ERP-level lifecycle rules on a real erp.db
@pytest.fixture
def erp(tmp_path: Path):
    seed_database(tmp_path / "erp.db")
    s = ErpStore(tmp_path / "erp.db")
    yield s, tmp_path / "erp.db"
    s.close()


async def draft_po(s: ErpStore, key: str = "d1", approval: str = "award-1", amount: int = AMOUNT) -> str:
    return (await s.create_po_draft(idempotency_key=key, vendor_id=VENDOR, erp_item_id=ITEM, budget_code=BUDGET, amount_usd=amount,
                                    terms={"rev": "B"}, hitl_approval_id=approval))["po_number"]


ISSUE = dict(ordered_qty=QTY, as_of_date=AS_OF, order_by_date=ORDER_BY, required_on_site=NEED, lead_time_days=LEAD)


async def test_erp_issue_needs_its_own_unused_approval_the_current_version_and_clears_the_hard_gates(erp):
    s, db = erp
    po = await draft_po(s)
    with pytest.raises(ToolFailure, match="DRAFT approval"):
        await s.issue_po(idempotency_key="i0", po_number=po, version=1, hitl_approval_id="award-1", **ISSUE)
    with pytest.raises(ToolFailure, match="superseded version"):
        await s.issue_po(idempotency_key="i0", po_number=po, version=2, hitl_approval_id="issue-1", **ISSUE)
    with pytest.raises(ToolFailure, match="ORDER_BY_EXPIRED"):
        await s.issue_po(idempotency_key="i0", po_number=po, version=1, hitl_approval_id="issue-1", **{**ISSUE, "as_of_date": "2027-04-01"})
    with pytest.raises(ToolFailure, match="REQUIRED_ON_SITE_UNREACHABLE"):
        await s.issue_po(idempotency_key="i0", po_number=po, version=1, hitl_approval_id="issue-1", **{**ISSUE, "lead_time_days": 300})
    with pytest.raises(ToolFailure, match="ISO date"):
        await s.issue_po(idempotency_key="i0", po_number=po, version=1, hitl_approval_id="issue-1", **{**ISSUE, "as_of_date": "March 1"})
    assert rows(db, "SELECT status FROM purchase_orders") == [("DRAFT",)]  # every refusal left the draft untouched
    r = await s.issue_po(idempotency_key="i1", po_number=po, version=1, hitl_approval_id="issue-1", **ISSUE)
    assert r["status"] == "ISSUED" and r["created"]
    assert (await s.issue_po(idempotency_key="i1", po_number=po, version=1, hitl_approval_id="issue-1", **ISSUE))["created"] is False
    with pytest.raises(ToolFailure) as e:  # the same key for different arguments is a CONFLICT, never a silent replay
        await s.issue_po(idempotency_key="i1", po_number=po, version=1, hitl_approval_id="issue-1", **{**ISSUE, "ordered_qty": 9})
    assert e.value.code == "CONFLICT"
    with pytest.raises(ToolFailure, match="already ISSUED"):
        await s.issue_po(idempotency_key="i2", po_number=po, version=1, hitl_approval_id="issue-2", **ISSUE)


async def test_erp_issue_budget_ceiling_is_a_hard_gate(erp):
    s, db = erp
    po = await draft_po(s, amount=1_000)
    sqlite3.connect(db).execute("UPDATE budget_lines SET committed_usd=budget_usd-500").connection.commit()
    with pytest.raises(ToolFailure) as e:
        await s.issue_po(idempotency_key="i1", po_number=po, version=1, hitl_approval_id="issue-1", **ISSUE)
    assert e.value.code == "BUDGET_EXCEEDED" and rows(db, "SELECT status FROM purchase_orders") == [("DRAFT",)]


async def issued(s: ErpStore, key: str = "i1") -> str:
    po = await draft_po(s)
    await s.issue_po(idempotency_key=key, po_number=po, version=1, hitl_approval_id=f"issue-{key}", **ISSUE)
    return po


async def test_supplier_ack_must_match_the_issued_version_and_flags_price_qty_and_date_discrepancies(erp):
    s, db = erp
    draft = await draft_po(s)
    with pytest.raises(ToolFailure, match="DRAFT"):  # a draft was never sent: nothing to acknowledge
        await s.record_supplier_ack(idempotency_key="a0", po_number=draft, acked_version=1, acked_amount="500000", acked_qty=QTY,
                                    acked_delivery_date="2027-08-15")
    await s.issue_po(idempotency_key="i1", po_number=draft, version=1, hitl_approval_id="issue-1", **ISSUE)
    with pytest.raises(ToolFailure, match="version 2"):
        await s.record_supplier_ack(idempotency_key="a1", po_number=draft, acked_version=2, acked_amount="500000", acked_qty=QTY,
                                    acked_delivery_date="2027-08-15")
    bad = await s.record_supplier_ack(idempotency_key="a2", po_number=draft, acked_version=1, acked_amount="$512,500.00",
                                      acked_qty=3, acked_delivery_date="2027-09-30")
    assert bad["status"] == "DISCREPANT" and {d["field"] for d in bad["discrepancies"]} == {"price", "quantity", "delivery_date"}
    price = next(d for d in bad["discrepancies"] if d["field"] == "price")
    assert price["delta"] == "12500.00"  # cents-exact Decimal, no float
    got = await s.get_po(draft)
    assert got["state"] == "ISSUED" and [e["kind"] for e in got["open_exceptions"]] == ["ACK_DISCREPANCY"]  # not ACCEPTED
    good = await s.record_supplier_ack(idempotency_key="a3", po_number=draft, acked_version=1, acked_amount="500,000", acked_qty=QTY,
                                       acked_delivery_date="2027-08-15")
    assert good["status"] == "ACCEPTED"
    got = await s.get_po(draft)
    assert got["state"] == "ACCEPTED" and got["open_exceptions"] == []
    assert [a["status"] for a in got["acks"]] == ["SUPERSEDED", "ACCEPTED"]


async def test_amend_invalidates_superseded_approvals_and_acks_and_needs_a_new_issue_approval(erp):
    s, db = erp
    po = await issued(s)
    await s.record_supplier_ack(idempotency_key="a1", po_number=po, acked_version=1, acked_amount="500000", acked_qty=QTY,
                                acked_delivery_date="2027-08-15")
    committed = (await s.get_budget(BUDGET))["committed_usd"]
    with pytest.raises(ToolFailure, match="version 1"):
        await s.amend_po(idempotency_key="m0", po_number=po, expected_version=2, reason="x", amount_usd=450_000)
    r = await s.amend_po(idempotency_key="m1", po_number=po, expected_version=1, reason="scope reduced", amount_usd=450_000)
    assert r["version"] == 2 and r["status"] == "PENDING_APPROVAL" and r["approvals_invalidated"]
    assert (await s.get_budget(BUDGET))["committed_usd"] == committed - AMOUNT  # no longer an issued commitment
    got = await s.get_po(po)
    assert got["state"] == "AMENDMENT_PENDING" and got["acks"][0]["status"] == "SUPERSEDED"
    assert rows(db, "SELECT hitl_approval_id, invalidated_at IS NOT NULL FROM po_authorizations ORDER BY 1") == [
        ("award-1", 1), ("issue-i1", 1)]
    with pytest.raises(ToolFailure, match="already used"):  # the invalidated v1 issue approval can not be replayed for v2
        await s.issue_po(idempotency_key="i2", po_number=po, version=2, hitl_approval_id="issue-i1", **ISSUE)
    with pytest.raises(ToolFailure, match="superseded version"):
        await s.issue_po(idempotency_key="i3", po_number=po, version=1, hitl_approval_id="issue-new", **ISSUE)
    with pytest.raises(ToolFailure, match="version 1|DRAFT|ISSUED|PENDING"):  # an ack of the OLD version is not an acceptance
        await s.record_supplier_ack(idempotency_key="a2", po_number=po, acked_version=1, acked_amount="500000", acked_qty=QTY,
                                    acked_delivery_date="2027-08-15")
    await s.issue_po(idempotency_key="i4", po_number=po, version=2, hitl_approval_id="issue-v2", **ISSUE)
    got = await s.get_po(po)
    assert got["state"] == "ISSUED" and got["amount_usd"] == 450_000 and got["issued"]["version"] == 2  # re-issued, no ack yet
    assert (await s.get_budget(BUDGET))["committed_usd"] == committed - AMOUNT + 450_000


async def test_delivery_partial_damaged_over_and_complete_with_open_exceptions(erp):
    s, db = erp
    po = await issued(s)
    d1 = await s.record_delivery(idempotency_key="v1", po_number=po, received_qty=3, damaged_qty=1, received_on="2027-08-20", note="1 cracked")
    assert (d1["delivery_status"], d1["good_qty"], d1["shortage_qty"]) == ("PARTIAL", 2, 2) and d1["state"] == "PARTIALLY_DELIVERED"
    assert [e["kind"] for e in d1["open_exceptions"]] == ["DAMAGE"]
    d2 = await s.record_delivery(idempotency_key="v2", po_number=po, received_qty=2, received_on="2027-08-25")
    assert d2["state"] == "DELIVERED_WITH_EXCEPTIONS" and d2["shortage_qty"] == 0 and d2["delivery_status"] == "COMPLETE_WITH_EXCEPTIONS"
    with pytest.raises(ToolFailure, match="deliveries recorded"):
        await s.amend_po(idempotency_key="m1", po_number=po, expected_version=1, reason="late change", amount_usd=1)
    ex = (await s.get_po(po))["open_exceptions"][0]["exception_id"]
    r = await s.resolve_po_exception(idempotency_key="r1", exception_id=ex, resolution="replacement shipped and counted")
    assert r["state"] == "DELIVERED"
    over = await s.record_delivery(idempotency_key="v3", po_number=po, received_qty=1, received_on="2027-09-01")
    assert [e["kind"] for e in over["open_exceptions"]] == ["OVER_DELIVERY"] and over["state"] == "DELIVERED_WITH_EXCEPTIONS"
    with pytest.raises(ToolFailure):
        await s.record_delivery(idempotency_key="v4", po_number=po, received_qty=1, damaged_qty=2, received_on="2027-09-01")
    with pytest.raises(ToolFailure, match="DRAFT"):
        await s.record_delivery(idempotency_key="v5", po_number=await draft_po(s, "d2", "award-2"), received_qty=1, received_on="2027-09-01")


def test_po_state_never_reads_issued_accepted_or_delivered_for_a_draft():
    base = {"issued": None, "ack": None, "deliveries": [], "open_exceptions": []}
    assert po_state({**base, "status": "DRAFT"})["state"] == "DRAFTED"
    assert po_state({**base, "status": "DRAFT", "deliveries": [{"version": 1, "received_qty": 4, "damaged_qty": 0}]})["state"] == "DRAFTED"
    assert po_state({**base, "status": "VOID"})["state"] == "VOID"


async def test_erp_connector_lifecycle_actions_are_commit_only_and_replay_by_ledger_key(erp):
    s, _ = erp
    c = ErpConnector(s)
    po = await draft_po(s)
    args = {"po_number": po, "version": 1, "hitl_approval_id": "issue-1", **ISSUE}
    with pytest.raises(ToolFailure, match="COMMIT"):
        await c.act("issue_po", args, idempotency_key="k1", mode="DRAFT")
    out = await c.act("issue_po", args, idempotency_key="k1", mode="COMMIT")
    assert out["external_ref"] == po and (await c.lookup("issue_po", idempotency_key="k1"))["external_ref"] == po
    assert await c.lookup("issue_po", idempotency_key="never") is None


# ------------------------------------------------------------------------------------ E1 mandate on PO issue
def _identity(tmp_path: Path, *, max_usd: str, domain: str = "v.sandbox.invalid"):
    from amberd.identity.mandates import Authorizer
    from amberd.identity.models import Permission, Principal, Role
    from amberd.identity.store import IdentityStore

    st = IdentityStore(str(tmp_path / "identity.db"))
    t = st.create_tenant("acme")
    proj = st.create_project(t, "P1")
    pm_uid = st.create_user(t, "pm@acme.example")
    st.grant(t, pm_uid, proj, Role.PROJECT_MANAGER)
    uid = st.create_user(t, "approver@acme.example")  # the PO issue approver (APPROVER carries ISSUE_ORDER)
    st.grant(t, uid, proj, Role.APPROVER)
    az = Authorizer(st)
    pm = Principal(actor=f"user:{pm_uid}", tenant_id=t, user_id=pm_uid, auth_method="api_key")
    az.create_mandate(pm, proj, action_types={Permission.ISSUE_ORDER, Permission.SEND_MESSAGE}, allowed_domains={domain},
                      max_usd=max_usd, expires_at=4_000_000_000)
    return st, az, uid, proj, t


@pytest.mark.parametrize("ceiling,ok", [("600000", True), ("100000", False)])
async def test_po_issue_passes_the_e1_mandate_amount_ceiling_at_dispatch(world: World, tmp_path: Path, ceiling: str, ok: bool):
    w = world
    st, az, uid, proj, tenant = _identity(tmp_path, max_usd=ceiling, domain=vendor_email(w).split("@")[1])
    w.eng.connectors["erp"] = ApprovedErpConnector(ErpConnector(w.store), w.eng, IdentityMandateGate(st, az))
    job = await w.job("mandate-" + ceiling)
    st.register_resource("job", job, tenant, proj)
    po = await draft_po(w.store)
    args = {"po_number": po, "version": 1, "hitl_approval_id": "issue-m1", **ISSUE}
    await approve_one(w.eng, job, "erp", "issue_po", args, "COMMIT", for_node="issue", resolved_by=f"user:{uid}")
    if ok:
        r = await ledger.side_effect(w.eng, job_id=job, node_id="issue", connector="erp", action="issue_po", args=args, mode="COMMIT")
        assert r["status"] == "ISSUED" and w.po()[0][1] == "ISSUED"
    else:
        with pytest.raises(ledger.PermanentRefusal, match="mandate"):
            await ledger.side_effect(w.eng, job_id=job, node_id="issue", connector="erp", action="issue_po", args=args, mode="COMMIT")
        assert w.po()[0][1] == "DRAFT"  # the ERP was never called
        denied = [r for r in st.audit_rows(tenant) if r["outcome"] == "denied"]
        assert denied and json.loads(denied[-1]["detail"])["code"] == "MANDATE_OUT_OF_SCOPE"


def test_issue_order_mandate_is_fail_closed_for_unscoped_jobs_and_non_user_approvers(tmp_path: Path):
    st, az, uid, proj, tenant = _identity(tmp_path, max_usd="600000")
    gate = IdentityMandateGate(st, az)
    with pytest.raises(MandateDenied, match="no tenant/project scope"):
        check_issue_order(gate, job_id="job_x", approver=f"human:user:{uid}", amount_usd=1, recipients=("a@v.sandbox.invalid",))
    st.register_resource("job", "job_x", tenant, proj)
    with pytest.raises(MandateDenied, match="not a provisioned user"):
        check_issue_order(gate, job_id="job_x", approver="human:script:bot", amount_usd=1, recipients=("a@v.sandbox.invalid",))
    check_issue_order(gate, job_id="job_x", approver=f"human:user:{uid}", amount_usd=600_000, recipients=("a@v.sandbox.invalid",))
    with pytest.raises(MandateDenied):
        check_issue_order(gate, job_id="job_x", approver=f"human:user:{uid}", amount_usd=600_001, recipients=("a@v.sandbox.invalid",))


# ===================================================================================== F26: submittal closure
IDS = ["26 23 00-001", "26 23 00-002", "26 23 00-003"]
REPLY = "Hi,\n26 23 00-001 has been submitted today.\n26 23 00-002 will be submitted by 2027-03-20.\nThanks"


def test_reply_citations_are_exact_email_span_offsets_and_keep_the_round_one_keys():
    got = {f["submittal_id"]: f for f in extract_reply(REPLY, submittal_ids=IDS, reply_message_id="<r1@v-a>")}
    for i in IDS[:2]:
        c = got[i]["citation"]
        assert c["anchor_type"] == "EMAIL_SPAN" and c["email_id"] == "<r1@v-a>"
        assert REPLY[c["char_start"]:c["char_end"]] == c["quoted_text"] == c["quote"] and i in c["quoted_text"]
        assert c["source"] == "email" and c["message_id"] == "<r1@v-a>" and len(c["span"]) == 2  # Round 1 consumers unchanged
    assert got[IDS[2]]["citation"] is None


class _Ctx:
    def __init__(self, outputs: dict[str, Any]) -> None:
        self.outputs = outputs

    async def upstream(self, node: str) -> Any:
        return self.outputs[node]


async def test_reply_report_lists_resolved_open_and_the_schedule_exposure():
    f = lambda i, kind, d, status, outcome_extra=None: {  # noqa: E731
        "submittal_id": i, "party": "V-A", "kind": kind, "committed_date": d, "citation": {"quoted_text": "q"},
        "exposure": {"status": status, **(outcome_extra or {})}}
    exposure = {"status": "RECEIVED", "as_of_date": "2027-03-01", "rejected": [{"message_id": "<m>", "reason": "NO_CHASER_MATCH"}],
                "findings": [f(IDS[0], "SUBMITTED", None, "NONE"),
                             f(IDS[1], "COMMITTED_DATE", "2027-03-20", "EXPOSED", {"project_finish_delta_days": 4})],
                "chased": [{"submittal_id": i, "party": "V-A", "due_date": "2027-02-01", "status": "NOT_SUBMITTED",
                            "spec_section": "26 23 00"} for i in IDS]}
    out = await ReplyReport().run(_Ctx({"exp": exposure, "upd": {"updated": [{"submittal_id": IDS[0]}]}}),
                                  {"exposure": "exp", "log_update": "upd"})
    assert out["resolved"] == [IDS[0]]
    assert {(o["submittal_id"], o["reason"]) for o in out["open_items"]} == {(IDS[1], "COMMITTED_DATE"), (IDS[2], "NO_REPLY")}
    assert out["schedule_exposure"] == {"exposed_submittals": [IDS[1]], "max_project_finish_delta_days": 4}
    assert out["needs_human"] == [IDS[1]]  # exposed: a person decides


async def test_an_e2_ingested_reply_without_a_kind_field_satisfies_the_wait_and_is_correlated(world: World):
    """E2 events (event_kind=vendor_email) carry no ``kind``; before E6 they never woke the reply wait."""
    w, job = world, await world.job("e2-reply")
    rows_ = [{"submittal_id": i, "due_date": "2027-02-01", "status": "NOT_SUBMITTED", "spec_section": "26 23 00", "db_ref": f"submittals:{i}"}
             for i in IDS]
    selected = {"groups": [{"party": "V-A", "rows": rows_, "submittal_ids": IDS}]}
    chase = {"sent": [{"party": "V-A", "message_id": "<chaser1@amber.local>", "to_addrs": ["rfq@v-a.sandbox.invalid"], "submittal_ids": IDS}]}
    window = {"await_replies": True, "reply_quorum": 1, "as_of_date": "2027-03-01"}
    await w.run(job, {"nodes": [static("win", window), static("chase", chase), static("sel", selected),
                                {"id": "replies", "type": "submittals.replies", "params": {"window": "win", "chase": "chase", "selected": "sel"}}],
                      "edges": [["win", "replies"], ["chase", "replies"], ["sel", "replies"]]})
    assert w.status(job)["replies"] == "WAITING"
    await w.eng.submit_external_event(job_id=job, event_kind="vendor_email", dedupe_key="email:<v1@v-a>", payload={
        "message_id": "<v1@v-a>", "in_reply_to": "<chaser1@amber.local>", "from_addr": "rfq@v-a.sandbox.invalid",
        "received_at": "2027-03-02T14:05:00Z", "body_text": REPLY, "trust": "UNTRUSTED_EXTERNAL"})
    await w.eng.run_until_quiescent()
    out = w.out(job, "replies")
    assert out["status"] == "RECEIVED" and out["rejected"] == []
    byid = {f["submittal_id"]: f for f in out["findings"]}
    assert byid[IDS[0]]["kind"] == "SUBMITTED" and byid[IDS[1]]["committed_date"] == "2027-03-20" and byid[IDS[2]]["kind"] == "UNCLEAR"
    assert byid[IDS[0]]["citation"]["anchor_type"] == "EMAIL_SPAN" and {c["submittal_id"] for c in out["chased"]} == set(IDS)
