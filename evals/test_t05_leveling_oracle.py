"""T-05 (bid leveling) graded against the oracle ``fixtures/ground_truth.json``, exact to $1.

Everything runs through the real MCP tools (in-process ``mcp.Client`` -> ``register_tool`` -> envelope validation) with
sha256 blob refs and the deterministic TableExtractor (no LLM, no API key). Inputs are hand-made ParsedDocuments rendered
from ``scenario_alpha.json`` as text/table/cell data only. The live-model path is in ``test_t05_leveling_live.py``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from amber_specialist_common.guard import corpus_of, unseen_entities
from amber_specialist_common.sources import SourceSet
from mcp import Client
from mcp_bid_leveler.drafts import ExtractRequest
from mcp_bid_leveler.scope import sweep_scope
from mcp_bid_leveler.server import SERVER, build_server
from mcp_bid_leveler.table_extractor import TableExtractor

ROOT = Path(__file__).resolve().parents[1]
GT = json.loads((ROOT / "fixtures/ground_truth.json").read_text())
SC = T.scenario()
ITEMS, PKG = SC["scope_items"], SC["project"]["package_id"]
P1, P2 = GT["phase1_rev_a"], GT["phase2_after_rev_b"]
pytestmark = pytest.mark.anyio


class Rig:
    def __init__(self, store: BlobStore, client: Client) -> None:
        self.store, self.c = store, client

    async def extract(self, docs, vendor):
        return await T.call_checked(self.c, SERVER, "extract_quote", {
            "parsed_doc_refs": [put_json(self.store, d) for d in docs], "vendor_id": vendor, "package_id": PKG, "scope_items": ITEMS})

    async def level(self, envs, extra=(), **kw):
        return await T.call_checked(self.c, SERVER, "level_bids", {
            "quote_refs": [put_json(self.store, e) if isinstance(e, dict) else e for e in [*envs, *extra]],
            "allowances_ref": put_json(self.store, T.budget_workbook()), "scope_items": ITEMS, **kw})


@pytest.fixture
async def rig(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    async with Client(build_server(store=store)) as c:
        yield Rig(store, c)


@pytest.fixture
async def quotes(rig):
    q = {"V-A": await rig.extract([T.va_quote()], "V-A"), "V-B": await rig.extract([T.vb_email(), T.vb_pricing()], "V-B"),
         "V-B/B": await rig.extract([T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text")], "V-B"),
         "V-C": await rig.extract([T.vc_scan()], "V-C"), "V-X": await rig.extract([T.vx_quote()], "V-X")}
    q["extra"] = [put_json(rig.store, {"vendor_id": "V-X", "disposition": "NOT_PREQUALIFIED", "quote": q["V-X"]}),
                  put_json(rig.store, {"vendor_id": "V-D", "disposition": "NO_BID"})]
    return q


def assert_matches(env, oracle):
    rows = {r["vendor_id"]: r for r in env["result"]["bid_tab"]}
    assert set(rows) == set(oracle)
    for vid, o in oracle.items():
        r = rows[vid]
        assert r["leveled_total"] == o["leveled_total"], vid
        assert (r["line_item_sum"], r["printed_total"], r["arithmetic_delta"], r["rev"]) == (
            o["line_item_sum"], o["printed_total"], o["arithmetic_discrepancy"], o["rev"]), vid
        assert r["arithmetic_ok"] is (o["arithmetic_discrepancy"] == 0)
        assert {a["scope_item"]: a["amount"] for a in r["adders"]} == o["adders"], vid
        assert sum(a["amount"] for a in r["adders"]) == o["adder_total"]


async def test_phase1_rev_a_leveling_is_exact_to_the_dollar(rig, quotes):
    env = await rig.level([quotes["V-A"], quotes["V-B"], quotes["V-C"]], quotes["extra"], budget_cap_usd=GT["project"]["budget_cap_usd"])
    assert_matches(env, P1["leveling"])
    leveled = {r["vendor_id"]: r["leveled_total"] for r in env["result"]["bid_tab"]}
    assert (leveled["V-A"], leveled["V-B"], leveled["V-C"]) == (1304700, 1265750, 1329000)
    assert env["result"]["ranking"] == P1["ranking_by_leveled_total"]
    face = sorted(P1["leveling"], key=lambda v: P1["leveling"][v]["printed_total"])
    assert face == P1["ranking_by_face_value"] and [r["vendor_id"] for r in sorted(env["result"]["bid_tab"], key=lambda r: r["printed_total"])] == face
    assert sorted(env["result"]["excluded"], key=lambda e: e["vendor_id"]) == sorted(P1["excluded_from_leveling"], key=lambda e: e["vendor_id"])
    assert env["telemetry"]["llm_calls"] == 0 and env["telemetry"]["cost_usd"] == 0


async def test_vendor_a_arithmetic_discrepancy_is_flagged_with_the_oracle_delta(rig, quotes):
    env = await rig.level([quotes["V-A"], quotes["V-B"], quotes["V-C"]])
    expected = next(h for h in P1["expected_hitl"] if h["trigger_type"] == "VENDOR_ARITHMETIC_DISCREPANCY")
    assert expected["delta_usd"] == 54000 and expected["vendor_id"] == "V-A"
    reasons = [r for r in env["hitl"]["reasons"] if r["trigger_type"] == "VENDOR_ARITHMETIC_DISCREPANCY"]
    assert len(reasons) == 1 and "V-A" in reasons[0]["message"] and "54,000" in reasons[0]["message"]
    assert env["hitl"]["blocking"] is False                                    # auto in-thread clarification, not a stop
    row = next(r for r in env["result"]["bid_tab"] if r["vendor_id"] == "V-A")
    assert (row["arithmetic_ok"], row["arithmetic_delta"]) == (False, expected["delta_usd"])


async def test_phase2_rev_b_supersedes_rev_a_exactly(rig, quotes):
    env = await rig.level([quotes["V-A"], quotes["V-B/B"], quotes["V-C"]], quotes["extra"])
    assert_matches(env, P2["leveling"])
    assert {r["vendor_id"]: r["leveled_total"] for r in env["result"]["bid_tab"]}["V-B"] == 1318350
    assert env["result"]["ranking"] == P2["ranking_by_leveled_total"]
    both = await rig.level([quotes["V-B"], quotes["V-B/B"]])                  # an old revision handed in alongside is ignored
    assert [(r["vendor_id"], r["rev"], r["leveled_total"]) for r in both["result"]["bid_tab"]] == [("V-B", "B", 1318350)]
    df = await T.call_checked(rig.c, SERVER, "diff_revisions", {"old_quote_ref": put_json(rig.store, quotes["V-B"]),
                                                                "new_quote_ref": put_json(rig.store, quotes["V-B/B"])})
    assert df["result"]["line_item_sum_delta_usd"] == SC["vendors"][1]["rev_b"]["line_1_adder"] == (
        P2["leveling"]["V-B"]["line_item_sum"] - P1["leveling"]["V-B"]["line_item_sum"])
    assert {c["path"] for c in df["result"]["changes"]} >= {"line_items[1].amount", "printed_total.amount", "tech.interrupting_rating_kA_480V"}


@pytest.mark.parametrize("vid,docs_by_shape", [
    ("V-A", {"table": lambda: [T.va_quote(shape="table")], "text": lambda: [T.va_quote(shape="text")], "both": lambda: [T.va_quote(shape="both")]}),
    ("V-C", {"text": lambda: [T.vc_scan(shape="text")], "table": lambda: [T.vc_scan(shape="table")], "both": lambda: [T.vc_scan(shape="both")]}),
])
async def test_every_document_shape_levels_to_the_same_exact_total(rig, vid, docs_by_shape):
    for shape, mk in docs_by_shape.items():
        env = await rig.level([await rig.extract(mk(), vid)])
        o = P1["leveling"][vid]
        assert env["result"]["bid_tab"][0]["leveled_total"] == o["leveled_total"] and env["result"]["bid_tab"][0]["line_item_sum"] == o["line_item_sum"], shape


async def test_scope_status_matches_the_oracle_for_every_vendor_and_revision(quotes):
    for key, vid, oracle in [("V-A", "V-A", P1), ("V-B", "V-B", P1), ("V-C", "V-C", P1), ("V-B/B", "V-B", P2)]:
        got = {i: s["status"] for i, s in quotes[key]["result"]["scope"].items()}
        assert got == oracle["leveling"][vid]["scope_status"], key
        assert all(s["citation_ids"] for s in quotes[key]["result"]["scope"].values()), key      # every status is cited


async def test_exclusion_sweep_alone_recalls_every_exclusion_with_the_llm_disabled():
    """No extractor, no line items, no LLM: only the deterministic sweep over every block, footnotes included."""
    docs = {"V-A": [T.va_quote()], "V-B": [T.vb_email(), T.vb_pricing()], "V-C": [T.vc_scan()]}
    expected_excluded = recalled = 0
    for vid, ds in docs.items():
        res = sweep_scope(SourceSet(ds), ITEMS, [])
        want = {i for i, s in P1["leveling"][vid]["scope_status"].items() if s == "EXCLUDED"}
        got = {i for i, s in res.scope.items() if s.status == "EXCLUDED"}
        expected_excluded += len(want)
        recalled += len(want & got)
        assert want <= got, (vid, want - got)                                   # recall: nothing the scenario excludes is missed
        assert got <= want, (vid, got - want)                                   # precision: no inclusion mislabelled as excluded
    assert expected_excluded == 5 and recalled == 5
    # and the same through the real extractor with the sweep as the only scope source
    d = await (TableExtractor().extract(SourceSet(docs["V-A"]), ExtractRequest("V-A", PKG, ITEMS)))
    assert {i for i, s in d.scope.items() if s.status == "EXCLUDED"} == {"freight_to_jobsite", "rigging_offload_set",
                                                                         "seismic_cert_anchoring", "factory_witness_test"}


async def test_no_vendor_manufacturer_or_model_string_is_invented_in_any_output(rig, quotes):
    docs = [T.va_quote(), T.vb_email(), T.vb_pricing(), T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text"), T.vc_scan(),
            T.vx_quote(), T.budget_workbook()]
    corpus = corpus_of(docs)
    lv = await rig.level([quotes["V-A"], quotes["V-B"], quotes["V-C"]], quotes["extra"])
    allow = [PKG, *[v["vendor_id"] for v in SC["vendors"]]]
    for env in (quotes["V-A"], quotes["V-B"], quotes["V-B/B"], quotes["V-C"], quotes["V-X"], lv):
        assert unseen_entities([env["result"], env.get("hitl"), env.get("warnings")], corpus, allow=allow) == []
