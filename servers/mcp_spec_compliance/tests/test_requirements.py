"""extract_requirements: typed, cited, severity per section 5.2, cached per spec revision."""
from __future__ import annotations

import pytest
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp import Client
from mcp_spec_compliance.requirements import ClauseRequirementsExtractor
from mcp_spec_compliance.server import SERVER, build_server

pytestmark = pytest.mark.anyio
SC = T.scenario()


async def test_requirements_are_typed_cited_and_severity_follows_the_rules(client, store):
    spec = T.spec_doc()
    env = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, spec)})
    r = env["result"]
    assert (r["spec_section"], r["revision"], r["changed_since_previous"]) == ("26 23 00", "A", [])
    by = {x["param"]: x for x in r["requirements"]}
    assert [x["req_id"] for x in r["requirements"]] == [f"R-{i:02d}" for i in range(1, 11)]
    assert (by["interrupting_rating_kA_480V"]["op"], by["interrupting_rating_kA_480V"]["value"], by["interrupting_rating_kA_480V"]["unit"]) == (">=", 100, "kA")
    assert (by["main_bus_ampacity_A"]["op"], by["main_bus_ampacity_A"]["value"]) == (">=", 5000)
    assert (by["warranty_months"]["op"], by["warranty_months"]["value"]) == (">=", 24)
    assert (by["bus_material"]["op"], by["bus_material"]["value"]) == ("==", "copper")
    assert by["breaker_type"]["value"] == "drawout ANSI power circuit breaker, LSIG trip"
    critical = {p for p, x in by.items() if x["critical"]}
    assert critical == {"standard", "interrupting_rating_kA_480V", "main_bus_ampacity_A", "bus_material", "breaker_type",
                        "arc_flash_mitigation", "seismic_certification"}
    cits = {c["citation_id"]: c for c in env["citations"]}
    for x in r["requirements"]:
        c = cits[x["citation_id"]]
        assert c["verified"] and c["anchor_type"] == "PDF_SPAN" and c["artifact_id"] == spec["artifact_id"]
        assert x["clause"] in c["quoted_text"]
    assert env["confidence"]["method"] == "deterministic" and env["telemetry"]["llm_calls"] == 0


class Counting(ClauseRequirementsExtractor):
    calls = 0

    async def extract(self, src):
        type(self).calls += 1
        return await super().extract(src)


async def test_requirements_are_cached_per_spec_revision_and_diffed_on_addendum(store):
    Counting.calls = 0
    rev_a, rev_b = T.spec_doc(revision="A"), T.spec_doc(revision="B")
    for r in rev_b["blocks"]:
        if "Interrupting rating" in r["text"]:
            r["text"] = r["text"].replace("100 kA", "120 kA")
    async with Client(build_server(store=store, requirements_extractor=Counting())) as c:
        first = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": put_json(store, rev_a)})
        again = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": put_json(store, rev_a)})
        assert Counting.calls == 1 and again["result"] == first["result"]
        assert [w["code"] for w in again["warnings"]] == ["CACHE_HIT"]
        prev = put_json(store, first)
        second = await T.call_checked(c, SERVER, "extract_requirements", {"spec_ref": put_json(store, rev_b), "previous_requirements_ref": prev})
    assert Counting.calls == 2 and second["result"]["revision"] == "B"
    assert second["result"]["changed_since_previous"] == ["R-02"]
    assert next(x for x in second["result"]["requirements"] if x["req_id"] == "R-02")["value"] == 120


async def test_unmapped_clause_lines_are_reported_and_bad_refs_are_typed_errors(client, store):
    doc = T.Doc("odd_spec").block(1, "SECTION 26 23 00 Rev C").block(1, "2.1.A Standard: UL 1558 / ANSI C37.20.1 [R-01]").block(
        1, "2.9.Z Gasket colour: purple").block(1, "General notes without a clause number").build()
    env = await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, doc)})
    assert [r["req_id"] for r in env["result"]["requirements"]] == ["R-01"] and env["result"]["revision"] == "C"
    assert [w["code"] for w in env["warnings"]] == ["CLAUSE_NOT_MAPPED"] and "purple" in env["warnings"][0]["message"]
    await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": "sha256:" + "9" * 64}, expect_error="NOT_FOUND")
    await T.call_checked(client, SERVER, "extract_requirements", {"spec_ref": put_json(store, {"x": 1})}, expect_error="INVALID_INPUT")
