"""R-14a: a spec that yields 0 requirements is NEEDS_HUMAN with a reason, never a vacuous "compliant"."""
from __future__ import annotations

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp_spec_compliance.server import SERVER

pytestmark = pytest.mark.anyio


def unnumbered_spec() -> dict:
    """The perturbed spec from the audit: same content, clauses lettered instead of numbered, so no clause line matches."""
    d = T.Doc("spec_unnumbered", pages=2)
    d.block(1, "SECTION 26 23 00 - LOW-VOLTAGE SWITCHGEAR  Revision A", "heading")
    d.block(2, "A. Interrupting rating: 100 kA minimum at 480 V [R-02]")
    d.block(2, "B. Bus material: copper [R-04]")
    return d.build()


async def test_extract_requirements_with_zero_requirements_is_needs_human(client, store):
    env = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, unnumbered_spec())})
    assert env["result"]["requirements"] == []
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["required"] and env["hitl"]["blocking"]
    assert env["hitl"]["reasons"][0]["trigger_type"] == "MISSING_DATA" and "0 requirements" in env["hitl"]["reasons"][0]["message"]
    assert "NO_REQUIREMENTS_EXTRACTED" in [w["code"] for w in env["warnings"]]


async def test_check_compliance_against_a_zero_requirement_spec_is_never_compliant(client, store, make_quote):
    quote = make_quote("V-G", [("bus_material", "copper", "Bus material: copper")])
    env = await T.call_checked(client, SERVER, "check_compliance", {
        "spec_ref": put_json(store, unnumbered_spec()), "quote_ref": put_json(store, quote)})
    assert env["result"]["verdict"] != "COMPLIANT" and env["result"]["verdict"] == "INCOMPLETE" and env["result"]["findings"] == []
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"] and env["hitl"]["reasons"][0]["trigger_type"] == "MISSING_DATA"
    assert "NO_REQUIREMENTS_EXTRACTED" in [w["code"] for w in env["warnings"]]


async def test_a_normal_spec_is_unaffected(client, store, make_quote):
    env = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, T.spec_doc())})
    assert env["status"] == "OK" and len(env["result"]["requirements"]) == 10


def mixed_spec() -> dict:
    """R1 #31 S2: numbered clauses PLUS unnumbered requirement-like text that the clause parser cannot extract."""
    d = T.Doc("spec_mixed", pages=2)
    d.block(1, "SECTION 26 23 00 - LOW-VOLTAGE SWITCHGEAR  Revision A", "heading")
    d.block(2, "2.1.A Interrupting rating: 100 kA minimum at 480 V [R-02]")
    d.block(2, "2.1.B Bus material: copper [R-04]")
    d.block(2, "The switchgear shall be provided with a factory witness test.")
    d.block(2, "Submittals are required within 14 days.")
    return d.build()


async def test_unnumbered_requirement_text_beside_numbered_clauses_is_needs_human(client, store):
    env = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, mixed_spec())})
    assert len(env["result"]["requirements"]) == 2                         # numbered clauses still extracted
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"]
    assert env["hitl"]["reasons"][0]["trigger_type"] == "MISSING_DATA"
    msgs = [w["message"] for w in env["warnings"] if w["code"] == "UNNUMBERED_REQUIREMENT_TEXT"]
    assert len(msgs) == 2 and any("factory witness test" in m for m in msgs) and any("Submittals are required" in m for m in msgs)
    # a cache hit must not launder the flag away
    again = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, mixed_spec())})
    assert again["status"] == "NEEDS_HUMAN" and "CACHE_HIT" in [w["code"] for w in again["warnings"]]


async def test_check_compliance_never_returns_a_clean_verdict_when_extraction_flagged_uncovered_text(client, store, make_quote):
    quote = make_quote("V-G", [("bus_material", "copper", "Bus material: copper"),
                               ("interrupting_rating_kA_480V", 100, "Interrupting rating: 100 kA at 480 V")])
    env = await T.call_checked(client, SERVER, "check_compliance", {
        "spec_ref": put_json(store, mixed_spec()), "quote_ref": put_json(store, quote)})
    assert env["result"]["verdict"] == "INCOMPLETE"                       # would be COMPLIANT on the 2 numbered clauses
    assert env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"]
    assert any(r["trigger_type"] == "MISSING_DATA" and "outside numbered clauses" in r["message"] for r in env["hitl"]["reasons"])
    assert "UNNUMBERED_REQUIREMENT_TEXT" in [w["code"] for w in env["warnings"]]
