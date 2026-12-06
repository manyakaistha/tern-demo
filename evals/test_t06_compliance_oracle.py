"""T-06 (spec compliance) graded against the oracle ``fixtures/ground_truth.json``.

Full pipeline through the real MCP tools of BOTH servers (in-process ``mcp.Client``, shared BlobStore, sha256 refs):
extract_quote (bid leveler) -> check_compliance (spec compliance), deterministic extractors, no API key. The spec
requirements are extracted from a hand-made spec ParsedDocument, not copied from the fixture.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp import Client
from mcp_bid_leveler.server import SERVER as LEVELER
from mcp_bid_leveler.server import build_server as build_leveler
from mcp_spec_compliance.server import SERVER as COMPLIANCE
from mcp_spec_compliance.server import build_server as build_compliance

ROOT = Path(__file__).resolve().parents[1]
GT = json.loads((ROOT / "fixtures/ground_truth.json").read_text())
SC = T.scenario()
ITEMS, PKG = SC["scope_items"], SC["project"]["package_id"]
P1, P2 = GT["phase1_rev_a"], GT["phase2_after_rev_b"]
pytestmark = pytest.mark.anyio
DOCS = {"V-A": [T.va_quote()], "V-B": [T.vb_email(), T.vb_pricing()],
        "V-B/B": [T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text")], "V-C": [T.vc_scan()]}


@pytest.fixture
async def pipe(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    async with Client(build_leveler(store=store)) as lv, Client(build_compliance(store=store)) as cp:
        out: dict = {"store": store, "spec": put_json(store, T.spec_doc())}
        for key, docs in DOCS.items():
            vid = key.split("/")[0]
            q = await T.call_checked(lv, LEVELER, "extract_quote", {
                "parsed_doc_refs": [put_json(store, d) for d in docs], "vendor_id": vid, "package_id": PKG, "scope_items": ITEMS})
            out[key] = await T.call_checked(cp, COMPLIANCE, "check_compliance", {"spec_ref": out["spec"], "quote_ref": put_json(store, q)})
            out["q:" + key] = q
        out["cp"] = cp
        yield out


def oracle_findings(findings):
    return sorted((f["req_id"], f["clause"], f["param"], f["required"], f["offered"], f["severity"]) for f in findings)


def got_findings(env):
    return sorted((f["req_id"], f["clause"], f["param"], f["required"], f["offered"], f["verdict"])
                  for f in env["result"]["findings"] if f["verdict"] != "COMPLIANT")


async def test_requirements_extracted_from_the_spec_document_equal_the_scenario_requirements(pipe):
    env = await T.call_checked(pipe["cp"], COMPLIANCE, "extract_requirements", {"spec_ref": pipe["spec"]})
    got = [(r["req_id"], r["clause"], r["param"], r["op"], r["value"], r["critical"]) for r in env["result"]["requirements"]]
    want = [(r["req_id"], r["clause"], r["param"], r.get("op", "=="), r["required"], r["critical"]) for r in SC["spec_requirements"]]
    assert got == want


@pytest.mark.parametrize("key,vid,phase", [("V-A", "V-A", P1), ("V-B", "V-B", P1), ("V-C", "V-C", P1), ("V-B/B", "V-B", P2)])
async def test_compliance_findings_equal_the_oracle(pipe, key, vid, phase):
    env = pipe[key]
    assert env["result"]["vendor_id"] == vid
    assert got_findings(env) == oracle_findings(phase["compliance_findings"][vid]), key
    assert all(f["verdict"] != "UNVERIFIABLE" for f in env["result"]["findings"])          # every parameter had cited evidence
    assert len(env["result"]["findings"]) == len(SC["spec_requirements"])


async def test_v_b_rev_a_is_critical_on_r02_with_a_spec_citation_and_a_vendor_citation(pipe):
    env = pipe["V-B"]
    f = next(x for x in env["result"]["findings"] if x["req_id"] == "R-02")
    assert (f["verdict"], f["required"], f["offered"], f["clause"]) == ("CRITICAL_NON_COMPLIANCE", 100, 65, "2.2.B")
    cits = {c["citation_id"]: c for c in env["citations"]}
    spec = cits[f["spec_citation_id"]]
    assert spec["artifact_id"] == T.spec_doc()["artifact_id"] and "2.2.B" in spec["quoted_text"] and spec["verified"]
    vendor = [cits[c] for c in f["vendor_citation_ids"]]
    cell = next(c for c in vendor if c["anchor_type"] == "XLSX_CELL")
    assert cell["sheet_cell"] == "Clarifications!B4" and "65kAIC" in cell["quoted_text"] and cell["verified"]
    assert env["result"]["verdict"] == "NON_COMPLIANT" and env["status"] == "NEEDS_HUMAN" and env["hitl"]["blocking"] is True


async def test_v_b_rev_a_also_carries_an_evidence_conflict_with_the_cover_email(pipe):
    env = pipe["V-B"]
    expected = next(h for h in P1["expected_hitl"] if h["trigger_type"] == "CRITICAL_NON_COMPLIANCE")
    assert (expected["vendor_id"], expected["req_id"], "EVIDENCE_CONFLICT" in expected["also"]) == ("V-B", "R-02", True)
    kinds = {r["trigger_type"] for r in env["hitl"]["reasons"]}
    assert kinds == {"CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT"}
    cits = {c["citation_id"]: c for c in env["citations"]}
    f = next(x for x in env["result"]["findings"] if x["req_id"] == "R-02")
    texts = [cits[c]["quoted_text"] for c in f["vendor_citation_ids"]]
    assert any("per plans and specs" in t for t in texts) and any("65kAIC" in t for t in texts)
    ev = next(r for r in env["hitl"]["reasons"] if r["trigger_type"] == "EVIDENCE_CONFLICT")
    assert set(f["vendor_citation_ids"]) <= set(ev["citation_ids"]) and "EVIDENCE_CONFLICT" in f["note"]
    # E-44 input: the quote itself recorded the data-sheet value and the email's blanket claim separately, never merged
    t = pipe["q:V-B"]["result"]["tech"]
    assert t["interrupting_rating_kA_480V"]["value"] == 65 and t["blanket_compliance_statement"]["value"] == "fully per plans and specs"


async def test_rev_b_has_no_critical_finding_and_no_ticket(pipe):
    env = pipe["V-B/B"]
    assert all(f["verdict"] == "COMPLIANT" for f in env["result"]["findings"]) and env["result"]["verdict"] == "COMPLIANT"
    assert env["hitl"] == {"required": False} and env["status"] == "OK"
    assert not [f for f in env["result"]["findings"] if f["verdict"] == "CRITICAL_NON_COMPLIANCE"]


async def test_eligible_vendors_after_rev_b_equal_the_oracle(pipe):
    eligible = sorted(v for key, v in [("V-A", "V-A"), ("V-B/B", "V-B"), ("V-C", "V-C")]
                      if pipe[key]["result"]["verdict"] != "NON_COMPLIANT")
    assert eligible == P2["eligible_vendors"]
    assert pipe["V-B"]["result"]["verdict"] == "NON_COMPLIANT"                              # and Rev A was not eligible
    assert pipe["V-A"]["status"] == pipe["V-C"]["status"] == "OK" and pipe["V-A"]["hitl"] == {"required": False}


async def test_every_finding_is_dual_cited_and_telemetry_is_zero_without_an_llm(pipe):
    for key in ("V-A", "V-B", "V-C", "V-B/B"):
        env = pipe[key]
        cits = {c["citation_id"]: c for c in env["citations"]}
        for f in env["result"]["findings"]:
            assert cits[f["spec_citation_id"]]["verified"] and f["vendor_citation_ids"], (key, f["req_id"])
            assert all(cits[c]["verified"] for c in f["vendor_citation_ids"])
        assert env["telemetry"]["llm_calls"] == 0 and env["telemetry"]["cost_usd"] == 0
        assert env["confidence"]["band"] in ("HIGH", "MEDIUM")


async def test_v_b_conflict_reproduces_when_the_cover_email_arrives_as_parse_email_output(pipe):
    """parse_email returns the ParsedEmail contract (Message-ID + body blocks); the EVIDENCE_CONFLICT must not depend on
    the email being a ParsedDocument. The claim is then an EMAIL_SPAN citation anchored to the real Message-ID."""
    store = pipe["store"]
    async with Client(build_leveler(store=store)) as lv:
        mail = T.vb_email_parsed()
        q = await T.call_checked(lv, LEVELER, "extract_quote", {
            "parsed_doc_refs": [put_json(store, mail), put_json(store, T.vb_pricing())], "vendor_id": "V-B", "package_id": PKG,
            "scope_items": ITEMS})
    env = await T.call_checked(pipe["cp"], COMPLIANCE, "check_compliance", {"spec_ref": pipe["spec"], "quote_ref": put_json(store, q)})
    assert got_findings(env) == oracle_findings(P1["compliance_findings"]["V-B"])
    assert {r["trigger_type"] for r in env["hitl"]["reasons"]} == {"CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT"}
    cits = {c["citation_id"]: c for c in env["citations"]}
    f = next(x for x in env["result"]["findings"] if x["req_id"] == "R-02")
    email_cites = [cits[c] for c in f["vendor_citation_ids"] if cits[c]["anchor_type"] == "EMAIL_SPAN"]
    assert email_cites and email_cites[0]["email_id"] == mail["message_id"] and "per plans and specs" in email_cites[0]["quoted_text"]
