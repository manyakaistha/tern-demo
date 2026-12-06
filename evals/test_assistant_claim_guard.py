"""The prose guard preserves facts and requires action-specific evidence."""

import pytest

from amberd.assistant_outcomes import guard_reply, receipt_outcome


JOB = "job_01ABC"
OTHER_JOB = "job_02XYZ"
PO = "PO-DC02-000123"
CORRECTION = "A purchase-order draft was created; it has not been issued."
DRAFT = {
    "action": "create_po_draft", "mode": "DRAFT", "status": "COMMITTED",
    "connector": "erp", "external_ref": PO, "receipt_id": "receipt-draft",
}
RFQ = {
    "action": "send_email", "mode": "COMMIT", "status": "COMMITTED",
    "connector": "email", "node_id": "rfq_send:V-C", "external_ref": "msg-123",
    "receipt_id": "receipt-rfq",
}
PO_MAIL = {**RFQ, "node_id": "po_issue", "request_hash": "po-mail-hash"}
ISSUE_REVIEW = {
    "status": "APPROVED", "hitl_id": "hitl_03GHI", "job_id": JOB, "proposed_diff": {
        "effects": [
            {"connector": "erp", "action": "issue_po", "po_number": PO},
            {"connector": "email", "action": "send_email", "po_number": PO, "vendor_id": "V-C",
             "request_hash": "po-mail-hash", "to_addrs": ["cobalt@example.invalid"]},
        ],
    },
}
AWARD = {
    "kind": "approve", "status": "APPROVED", "job_id": JOB, "hitl_id": "hitl_01ABC",
    "dispatch_receipts": [{"receipt_id": "receipt-award", "effect_node_id": "po_draft"}],
}
ANSWER = {"kind": "answer_request", "status": "EDITED", "job_id": JOB, "hitl_id": "hitl_02DEF"}
START = {"kind": "start_job", "created": True, "job_id": JOB}


def test_approval_outcome_uses_observed_draft_facts():
    approval = {**AWARD, "action_id": "approve-cobalt", "job_status": "RUNNING"}
    assert receipt_outcome(approval)["text"] == "Approval recorded."
    approval["purchase_order_draft"] = {
        "po_number": PO, "supplier": "Cobalt Switchgear Co.", "amount_usd": 1_329_000,
    }
    assert receipt_outcome(approval) == {
        "kind": "approved",
        "text": f"Purchase order draft {PO} for Cobalt Switchgear Co. at $1,329,000 — drafted, unissued, supplier not notified.",
        "receipt_ids": ["receipt-award"],
    }


def snapshot(actions=(), *, reached=None, reviews=(), status=None, focus=JOB):
    return {
        "jobs": [{"job_id": JOB, "status": status}] if status else [],
        "page_context": {"job_id": focus},
        "supplier_names": {"V-C": "Cobalt Switchgear"},
        "details": {JOB: {
            "recent_actions": actions, "recent_reviews": reviews, "completion": {"domain": {
                "purchase_orders": [{"po_number": PO, "reached": reached}] if reached else [],
            }},
        }},
    }


@pytest.mark.parametrize(("sentence", "state", "receipts", "expected"), [
    ("Cobalt's ship date depends on approved submittals by March 5.", {}, (), "keep"),
    ("Three quotes were received.", {}, (), "keep"),
    ("Approved orders count against the budget.", {}, (), "keep"),
    ("The PO has not been issued.", {}, (), "keep"),
    ("If the PO is issued, Cobalt will need a notice.", {}, (), "keep"),
    ("The award could be approved after review.", {}, (), "keep"),
    ("What has Amber done?", {}, (), "keep"),
    ("What has Tern done?", {}, (), "keep"),
    ("The PO has been issued to Cobalt.", snapshot([DRAFT], reached="DRAFTED"), (), CORRECTION),
    ("The PO draft was sent to the supplier.", snapshot([DRAFT], reached="DRAFTED"), (), CORRECTION),
    ("The PO has already been placed.", snapshot([DRAFT]), (), CORRECTION),
    ("The P.O. was issued.", snapshot([DRAFT]), (), CORRECTION),
    ("The PO draft was issued.", snapshot([DRAFT], reached="ISSUED"), (), None),
    ("The PO was issued.", snapshot([DRAFT], reached="ISSUED"), (), "keep"),
    ("The PO was sent to the supplier.", snapshot([DRAFT], reached="ISSUED"), (), None),
    ("The PO was sent to Cobalt Switchgear.", snapshot([PO_MAIL], reached="ISSUED",
                                                     reviews=[ISSUE_REVIEW]), (), "keep"),
    ("The PO was sent to cobalt@example.invalid.", snapshot([PO_MAIL], reached="ISSUED",
                                                            reviews=[ISSUE_REVIEW]), (), "keep"),
    ("The PO was sent to Cobalt Switchgear.", snapshot([PO_MAIL], reached="AMENDMENT_PENDING",
                                                     reviews=[ISSUE_REVIEW]), (), None),
    (f"{PO} was issued.", snapshot([DRAFT], reached="ISSUED"), (), "keep"),
    ("PO-DC02-000999 was issued.", snapshot([DRAFT], reached="ISSUED"), (), None),
    ("The PO was issued to Northline.", snapshot([DRAFT], reached="ISSUED"), (), None),
    ("A PO draft was created.", snapshot([DRAFT]), (), "keep"),
    ("A PO draft was created.", snapshot([{**DRAFT, "status": "PREPARED"}]), (), None),
    ("I approved the award.", {}, (), None),
    ("I approved the award.", {}, [AWARD], "keep"),
    ("I approved the award.", {}, [{**AWARD, "dispatch_receipts": []}], None),
    ("I’ve approved the award.", snapshot(reviews=[{
        "status": "APPROVED", "hitl_id": "hitl_01ABC", "job_id": JOB,
        "proposed_diff": {"recommended_vendor": "V-C"},
    }]), (), "keep"),
    ("I approved the award.", snapshot(reviews=[{
        "status": "APPROVED", "hitl_id": "hitl_01ABC", "job_id": JOB,
    }]), (), None),
    ("Approval recorded.", {}, [AWARD], "keep"),
    ("Order placed successfully", {}, (), None),
    ("- Issued the purchase order to Cobalt.", {}, (), None),
    ("Supplier update: **Order placed successfully**", {}, (), None),
    ("Amber has sent an RFQ to Cobalt Switchgear.", snapshot([RFQ]), (), "keep"),
    ("Amber has sent an RFQ to Northline.", snapshot([RFQ]), (), None),
    ("Tern has sent an RFQ to Northline.", snapshot([RFQ]), (), None),
    ("Tern has sent an email.", {}, [AWARD], None),
    ("Amber has sent an RFQ.", snapshot([RFQ], focus=OTHER_JOB), (), None),
    ("Amber has sent an RFQ.", snapshot([{**RFQ, "mode": "DRAFT"}]), (), None),
    ("Three RFQs were sent.", snapshot([RFQ]), (), None),
    ("One RFQ was sent.", snapshot([RFQ]), (), "keep"),
    ("Amber has sent an email.", snapshot([RFQ]), (), "keep"),
    ("Amber has sent an email.", {}, [AWARD], None),
    ("Tern has sent an RFQ to Cobalt Switchgear.", snapshot([RFQ]), (), "keep"),
    ("Tern has sent an RFQ to Northline.", snapshot([RFQ]), (), None),
    ("Tern has sent an RFQ.", snapshot([RFQ], focus=OTHER_JOB), (), None),
    ("Tern has sent an email.", {}, [AWARD], None),
    ("Tern's order was placed.", {}, (), None),
    ("The job was started.", snapshot(status="RUNNING"), (), "keep"),
    ("The job was started.", snapshot(status="PLANNING"), (), None),
    ("I started the job.", snapshot(focus=OTHER_JOB), [START], "keep"),
    ("The job was started.", {}, [{**START, "created": False}], None),
    ("The job was completed.", snapshot(status="SUCCEEDED"), (), "keep"),
    ("Delivery complete.", snapshot(status="SUCCEEDED", reached="PARTIALLY_DELIVERED"), (), None),
    ("Delivery complete.", snapshot(reached="DELIVERED"), (), "keep"),
    ("The answer was submitted.", {}, [ANSWER], "keep"),
    ("The answer was submitted.", {}, [AWARD], None),
    ("Done ✅", {}, (), None),
    ("Done ✅", {}, [START], "keep"),
    ("The email was sent and delivered.", snapshot([RFQ]), (), None),
    ("I approved the award and issued the PO.", {}, [AWARD], None),
    ("A PO draft was created and issued.", snapshot([DRAFT]), (), CORRECTION),
    ("A PO draft was created and delivered.", snapshot([DRAFT]), (), None),
])
def test_action_claims(sentence, state, receipts, expected):
    reply = {"text": sentence, "spoken_summary": sentence, "sections": []}
    guard_reply(reply, state, receipts)
    if expected == "keep":
        assert reply["guard"]["removed"] == 0
        assert reply["text"] == reply["spoken_summary"] == sentence
    else:
        assert reply["guard"]["removed"] == 2
        assert reply["text"] == (expected or "I can help review the current work.")
        assert reply["spoken_summary"] == (expected or "")


def test_recent_actions_summary_preserves_receipts_and_facts():
    summary = "Amber sent an RFQ to Cobalt Switchgear. Three quotes were received."
    section = {
        "heading": "Already done",
        "body": "A purchase-order draft was created.",
        "bullets": ["Cobalt's ship date depends on approved submittals by March 5."],
    }
    reply = {"text": summary, "sections": [section]}
    guard_reply(reply, snapshot([RFQ, DRAFT]))
    assert reply["guard"]["removed"] == 0
    assert reply["summary"] == summary
    assert reply["sections"] == [{**section, "title": section["heading"]}]
