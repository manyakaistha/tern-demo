"""Exercise the selection against the actual seeded ERP submittal rows."""
import pytest
from mcp_erp.seed import submittal_rows
from amber_harness.submittals import group_overdue, overdue_cutoff


def test_seeded_selection_and_exclusive_boundary():
    fields = ("submittal_id", "spec_section", "title", "responsible_vendor_id", "ball_in_court", "due_date", "status", "last_activity_at")
    rows = [dict(zip(fields, row)) for row in submittal_rows()]
    grouped = group_overdue(rows, as_of="2027-03-01", threshold_days=7)
    assert {p: len(v) for p, v in grouped.items()} == {"ARCHITECT": 2, "ENGINEER": 1, "GC": 2, "OWNER": 1, "V-A": 3}
    assert overdue_cutoff("2027-03-01", 7) == "2027-02-22"
    assert all(r["due_date"] < "2027-02-22" for group in grouped.values() for r in group)
    assert not any(r["title"] == "Nameplate schedule" for group in grouped.values() for r in group)


def test_invalid_threshold_rejected():
    for value in (-1, True, 1.5):
        with pytest.raises(ValueError):
            overdue_cutoff("2027-03-01", value)


def test_next_action_party_takes_precedence_over_vendor():
    row = {"submittal_id": "S-1", "due_date": "2027-01-01", "status": "SUBMITTED",
           "responsible_vendor_id": "V-A", "ball_in_court": "ARCHITECT"}
    assert list(group_overdue([row], as_of="2027-03-01", threshold_days=7)) == ["ARCHITECT"]


def test_followups_only_address_erp_vendors_and_never_invent_one():
    from amber_harness.submittals import draft_followups, resolve_contact
    vendors = {"V-A": {"vendor_id": "V-A", "status": "ACTIVE", "prequalified": True, "rfq_email": "rfq@a.invalid",
                       "db_ref": "vendors:V-A"}}
    assert resolve_contact("V-A", vendors)["to_addrs"] == ["rfq@a.invalid"]
    assert resolve_contact("OWNER", vendors) == {"kind": "ROLE", "to_addrs": None, "erp_ref": None}
    with pytest.raises(ValueError, match="does not exist"):
        resolve_contact("V-X", vendors)
    with pytest.raises(ValueError, match="ACTIVE prequalified"):
        resolve_contact("V-A", {"V-A": {**vendors["V-A"], "status": "BLOCKED"}})
    row = {"submittal_id": "S-1", "spec_section": "26 23 00", "title": "Gear", "status": "SUBMITTED",
           "due_date": "2027-02-01", "db_ref": "submittals:S-1"}
    [msg] = draft_followups({"V-A": [row]}, as_of="2027-03-01", threshold_days=7, vendors=vendors)
    assert "28 days overdue" in msg["body_text"] and msg["citations"] == ["submittals:S-1"]
    with pytest.raises(ValueError):
        draft_followups({"V-X": [row]}, as_of="2027-03-01", threshold_days=7, vendors=vendors)
