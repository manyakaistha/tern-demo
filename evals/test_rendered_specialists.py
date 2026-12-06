"""Rendered Alpha mail, workbook and PDF fixtures through the real specialist servers."""
from __future__ import annotations

import datetime as dt
import json
import sys
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_specialist_common.blobio import put_json
from amber_specialist_common.testing import ServerProc as SpecialistProc
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, ServerProc, call  # noqa: E402
from test_t05_leveling_oracle import assert_matches  # noqa: E402
from test_t06_compliance_oracle import got_findings, oracle_findings  # noqa: E402

SC = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
GT = json.loads((ROOT / "fixtures/ground_truth.json").read_text())
RENDERED = ROOT / "fixtures/rendered"
pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


async def test_rendered_quotes_level_comply_and_forecast(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    with ExitStack() as processes:
        async with AsyncExitStack() as clients:
            async def start(proc):
                processes.callback(proc.stop)
                proc.start()
                return await clients.enter_async_context(Client(proc.url))

            parser = await start(SpecialistProc("mcp_doc_parser", tmp_path))
            bid = await start(SpecialistProc("mcp_bid_leveler", tmp_path))
            spec = await start(SpecialistProc("mcp_spec_compliance", tmp_path))
            risk = await start(ServerProc("mcp_schedule_risk", tmp_path, ["--blob-dir", str(store.root)]))
            schedule = await start(ServerProc("mcp_schedule", tmp_path, ["--blob-dir", str(store.root),
                                                                         "--db", str(tmp_path / "schedule.db")]))

            async def parse(tool, artifact_id):
                out = await call(parser, "mcp-doc-parser", tool, {"artifact_id": artifact_id})
                return out["result"]

            def source(name):
                return store.put_bytes((RENDERED / name).read_bytes())[0]

            async def mail_refs(name):
                mail = await parse("parse_email", source(name))
                refs = [put_json(store, mail)]
                for a in mail["attachments"]:
                    tool = "parse_xlsx" if a["filename"].endswith(".xlsx") else "parse_document"
                    refs.append(put_json(store, await parse(tool, a["artifact_id"])))
                return refs

            project = SC["project"]
            allowances = put_json(store, await parse("parse_xlsx", source("budget.xlsx")))
            spec_ref = put_json(store, await parse("parse_document", source("spec_26_23_00.pdf")))
            need = (await call(schedule, "mcp-schedule", "need_date", {"package_id": project["package_id"]}))["result"]["need_date"]
            quote_refs, forecasts = {}, {}
            prior = []
            for vendor, rev, name in [
                ("V-A", "A", "email_VA_quote.eml"), ("V-B", "A", "email_VB_quote.eml"),
                ("V-C", "A", "email_VC_quote.eml"), ("V-B", "B", "email_VB_revB.eml"),
            ]:
                refs = await mail_refs(name)
                if vendor == "V-B" and rev == "A":
                    prior = refs[1:]
                if vendor == "V-B" and rev == "B":
                    refs += prior
                q = await call(bid, "mcp-bid-leveler", "extract_quote", {
                    "vendor_id": vendor, "rev": rev, "parsed_doc_refs": refs,
                    "package_id": project["package_id"], "scope_items": SC["scope_items"],
                })
                quote_refs[vendor, rev] = put_json(store, q)
                cv = await call(spec, "mcp-spec-compliance", "check_compliance", {
                    "spec_ref": spec_ref, "quote_ref": quote_refs[vendor, rev],
                })
                phase = GT["phase2_after_rev_b" if rev == "B" else "phase1_rev_a"]
                expected = phase["leveling"][vendor]
                quote = q["result"]
                assert len(quote["line_items"]) == len({line["line"] for line in quote["line_items"]})
                assert {k: v["status"] for k, v in quote["scope"].items()} == expected["scope_status"]
                assert sum(line["amount"] for line in quote["line_items"]) == expected["line_item_sum"]
                assert got_findings(cv) == oracle_findings(phase["compliance_findings"][vendor])
                assert len(cv["result"]["findings"]) == len(SC["spec_requirements"])
                cits = {c["citation_id"]: c for c in cv["citations"]}
                if vendor == "V-B" and rev == "A":
                    assert {r["trigger_type"] for r in cv["hitl"]["reasons"]} == {
                        "CRITICAL_NON_COMPLIANCE", "EVIDENCE_CONFLICT",
                    }
                    rating = next(f for f in cv["result"]["findings"] if f["req_id"] == "R-02")
                    assert cits[rating["spec_citation_id"]]["artifact_id"] == source("spec_26_23_00.pdf")
                    vendor_cits = [cits[c] for c in rating["vendor_citation_ids"]]
                    assert any(c.get("sheet_cell") == "Clarifications!B4" for c in vendor_cits)
                    assert any(c["anchor_type"] == "EMAIL_SPAN" for c in vendor_cits)
                elif rev == "B":
                    ratings = {f["req_id"]: f for f in cv["result"]["findings"]}
                    assert {cits[c]["artifact_id"] for c in ratings["R-02"]["vendor_citation_ids"]} == {
                        source("quote_VB_revB.pdf"), refs[0],
                    }
                    assert {cits[c]["artifact_id"] for c in ratings["R-04"]["vendor_citation_ids"]} == {
                        source("VB_pricing.xlsx"),
                    }

                lead = quote["lead_time"]
                vendor_source = next(v for v in SC["vendors"] if v["vendor_id"] == vendor)
                lead_expected = vendor_source["rev_b" if rev == "B" else "quote"]["lead_time"]
                assert {k: lead[k] for k in lead_expected if k != "raw"} == {
                    k: v for k, v in lead_expected.items() if k != "raw"
                }
                forecast = await call(risk, "mcp-schedule-risk", "forecast_delivery", {
                    "vendor_id": vendor, "lead_time": lead, "award_date": project["planned_award_date"], "need_date": need,
                })
                forecasts[vendor, rev] = forecast["result"]
                if (vendor, rev) != ("V-B", "A"):
                    oracle = GT["schedule_risk"][vendor]
                    for field in ("dates", "weeks_from_award", "float_at_p80_days", "p_on_time"):
                        assert forecast["result"][field] == oracle[field], (vendor, rev, field)

            a = dt.date.fromisoformat(forecasts["V-B", "A"]["dates"]["P80"])
            b = dt.date.fromisoformat(GT["schedule_risk"]["V-B"]["dates"]["P80"])
            assert b - a == dt.timedelta(weeks=2)

            exclusions = [{"vendor_id": "V-D", "reason": "NO_BID"},
                          {"vendor_id": "V-X", "reason": "NOT_PREQUALIFIED"}]
            excluded = [put_json(store, {"vendor_id": e["vendor_id"], "disposition": e["reason"]}) for e in exclusions]
            for phase, rev in [("phase1_rev_a", "A"), ("phase2_after_rev_b", "B")]:
                refs = [quote_refs["V-A", "A"], quote_refs["V-B", "A"], quote_refs["V-C", "A"]]
                if rev == "B":
                    refs.append(quote_refs["V-B", "B"])
                leveled = await call(bid, "mcp-bid-leveler", "level_bids", {
                    "quote_refs": refs + excluded, "allowances_ref": allowances,
                    "scope_items": SC["scope_items"], "budget_cap_usd": project["budget_cap_usd"],
                })
                assert_matches(leveled, GT[phase]["leveling"])
                assert leveled["result"]["ranking"] == GT[phase]["ranking_by_leveled_total"]
                assert leveled["result"]["excluded"] == GT["phase1_rev_a"]["excluded_from_leveling"]
