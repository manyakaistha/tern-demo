"""Wave 2 release gate through amberd and the standalone Streamable HTTP servers."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from contextlib import ExitStack
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
import yaml
from amber_connectors_sdk.blobs import BlobStore
from amber_harness.outbound import PROCUREMENT_SERVERS, ContractMismatch, McpEndpoint
from amber_specialist_common.testing import ServerProc as SpecialistProc
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_connectors_harness import ROOT, link_or_copy, ServerProc, assert_contract_schemas, call, rows  # noqa: E402

SC = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
GT = json.loads((ROOT / "fixtures/ground_truth.json").read_text())
PROJECT = SC["project"]
RENDERED = ROOT / "fixtures/rendered"
AMBERD = "amber-computer"
pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


# The specialist launcher is hermetic (it drops AMBER_* and ANTHROPIC_API_KEY). T-17 live runs opt in explicitly.
LIVE_SPECIALIST_VARS = ("AMBER_QUOTE_EXTRACTOR", "AMBER_SPEC_EXTRACTOR", "AMBER_PARAM_MAPPER", "AMBER_LLM_MODEL",
                        "AMBER_LLM_REPLAY_DIR", "AMBER_LLM_RECORD", "AMBER_GROQ_BASE_URL", "AMBER_OPENAI_BASE_URL",
                        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY",
                        # subscription CLI providers (claude_code / codex_cli): model, effort, isolated CODEX_HOME, cap, timeout
                        "AMBER_CLAUDE_MODEL", "AMBER_CODEX_MODEL", "AMBER_CODEX_EFFORT", "AMBER_CODEX_HOME",
                        "AMBER_CLI_LLM_CONCURRENCY", "AMBER_CLI_LLM_TIMEOUT_S")


def live_specialist_env() -> dict[str, str]:
    if os.environ.get("AMBER_E2E_LIVE") != "1":
        return {}
    return {k: os.environ[k] for k in LIVE_SPECIALIST_VARS if k in os.environ}


class World:
    def __init__(self, path, cleanup):
        self.path, self.cleanup = path, cleanup
        self.blobs = path / "blobs"
        self.harness, self.mail, self.erp = [path / f"{name}.db" for name in ("harness", "mail", "erp")]
        self.urls = {}

    def start(self, proc):
        self.cleanup.callback(proc.stop)
        proc.start()
        return proc.url

    def start_specialists(self, *, tampered=False, doc_parser=None):
        for server in sorted(PROCUREMENT_SERVERS, key=lambda name: (name == "mcp-email", name)):
            module = server.replace("-", "_")
            if server == "mcp-doc-parser" and doc_parser is not None:
                proc = doc_parser  # a caller-supplied variant of the doc parser (R-35 slow specialist)
            elif server == "mcp-doc-parser" and tampered:
                proc = ServerProc("test_wave2_procurement_e2e", self.path, ["--blob-dir", str(self.blobs)],
                                  env={"PYTHONPATH": str(ROOT / "evals")})
            elif server in {"mcp-doc-parser", "mcp-bid-leveler", "mcp-spec-compliance"}:
                proc = SpecialistProc(module, self.path, env=live_specialist_env())
            else:
                args = ["--blob-dir", str(self.blobs)]
                if server in {"mcp-email", "mcp-erp", "mcp-schedule"}:
                    db_name = "mail" if server == "mcp-email" else server.removeprefix("mcp-")
                    args += ["--db", str(self.path / f"{db_name}.db")]
                if server == "mcp-email":
                    args += ["--erp-db", str(self.erp)]
                proc = ServerProc(module, self.path, args)
            self.urls[server] = self.start(proc)

    def start_amberd(self):
        config = self.path / "config"
        config.mkdir()
        link_or_copy(config / "templates", ROOT / "config/templates")
        link_or_copy(config / "pricing.yaml", ROOT / "config/pricing.yaml")
        servers = yaml.safe_load((ROOT / "config/servers.yaml").read_text())
        for row in servers["servers"]:
            if row["server"] in self.urls:
                row.update(url=self.urls[row["server"]], enabled=True)
        (config / "servers.yaml").write_text(yaml.safe_dump(servers))
        proc = ServerProc("amberd.cli", self.path, [
            "--db", str(self.harness), "--blob-dir", str(self.blobs), "--config", str(config),
            "--retry-base-seconds", "0.02",
        ])
        self.amberd_proc = proc  # kept so a test can SIGKILL and restart the same daemon
        return self.start(proc)

    def node_output(self, job, node):
        [(ref,)] = rows(self.harness, "SELECT output_ref FROM dag_nodes WHERE job_id=? AND node_id=?", job, node)
        return json.loads(BlobStore(self.blobs).get(ref))


def artifact(logical_name, data, kind, mime_type, revision="A", **meta):
    return {"logical_name": logical_name, "kind": kind, "mime_type": mime_type,
            "content_b64": base64.b64encode(data).decode(), "revision": revision, "meta": meta}


async def start_job(c, *, request_id="alpha-wave2", pool=("V-A", "V-B", "V-C", "V-D")):
    return (await call(c, AMBERD, "create_procurement_job", {
        "goal_text": "Procure the Alpha 480V main switchgear package",
        "client_request_id": request_id,
        "goal_overrides": {
            "job_type": "procure_package", "objective": PROJECT["description"],
            "package_id": PROJECT["package_id"], "spec_section": PROJECT["spec_section"],
            "budget_cap_usd": PROJECT["budget_cap_usd"], "vendor_pool": list(pool),
        },
    }))["result"]["job_id"]


async def submit_context(c, job):
    item_aliases = SC["entity_aliases"][f"EQ:{PROJECT['package_id']}"]
    settings = {"scope_items": SC["scope_items"], "award_date": PROJECT["planned_award_date"],
                "budget_code": PROJECT["budget_code"],
                "erp_item_id": next(a["alias"] for a in item_aliases if a["source_system"] == "erp")}
    args = {"job_id": job, "event_kind": "document_uploaded", "dedupe_key": "alpha-context",
            "payload": {"kind": "procurement_context", "artifacts": [
                artifact("procurement_context", json.dumps(settings).encode(), "SOURCE_EMAIL", "application/json"),
                artifact("specification", (RENDERED / "spec_26_23_00.pdf").read_bytes(), "SOURCE_PDF", "application/pdf"),
                artifact("allowances", (RENDERED / "budget.xlsx").read_bytes(), "SOURCE_XLSX",
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ]}}
    return await call(c, AMBERD, "submit_external_event", args)


async def receive(c, job, vendor, filename, *, rev="A", **meta):
    raw = (RENDERED / filename).read_bytes()
    headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    return (await call(c, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "vendor_email", "dedupe_key": f"email:{headers['Message-ID']}",
        "payload": {"vendor_id": vendor, "kind": "vendor_response", "message_id": headers["Message-ID"],
                    "artifacts": [artifact(f"quote:{vendor}", raw, "SOURCE_EMAIL", "message/rfc822", rev, **meta)]},
    }))["result"]


async def until_state(c, job, predicate, *, world):
    deadline = asyncio.get_running_loop().time() + float(os.environ.get("AMBER_E2E_STATE_TIMEOUT_S", "40"))
    while True:
        state = (await call(c, AMBERD, "get_job_state", {"job_id": job}))["result"]
        if predicate(state):
            return state
        if state["status"] == "FAILED" or asyncio.get_running_loop().time() > deadline:
            nodes = rows(world.harness, "SELECT node_id,status,last_error FROM dag_nodes WHERE job_id=?", job)
            raise AssertionError((state, nodes))
        await asyncio.sleep(0.1)


ESCALATION = "Escalation:"
ESCALATIONS: dict[str, list[dict]] = {}  # job -> specialist escalation tickets this driver resolved, in the order seen


async def ticket(c, world, job, title):
    """Wait for the ticket titled ``title``. An intervening specialist escalation (R-22) blocks the award, so the
    driver acknowledges it as ``script:`` and records it in ``ESCALATIONS[job]``. Leave the requested ticket open."""
    while True:
        state = await until_state(
            c, job, lambda x: any(t["title"].startswith((title, ESCALATION)) for t in x["open_hitl"]), world=world)
        for t in state["open_hitl"]:
            if t["title"].startswith(ESCALATION) and not t["title"].startswith(title):
                ESCALATIONS.setdefault(job, []).append(t)
                await approve(c, t)
        if hit := next((t for t in state["open_hitl"] if t["title"].startswith(title)), None):
            return hit


async def approve(c, t, error=None):
    return await call(c, AMBERD, "resolve_hitl_approval", {
        "hitl_id": t["hitl_id"], "decision_nonce": t["decision_nonce"], "decision": "approve",
        "resolved_by": "script:alpha-reviewer",
    }, error=error)


async def test_alpha_award_flips_on_rendered_rev_b(tmp_path):
    with ExitStack() as cleanup:
        world = World(tmp_path, cleanup)
        world.start_specialists()
        amberd = world.start_amberd()

        async with Client(amberd) as c, Client(world.urls["mcp-erp"]) as erp:
            await assert_contract_schemas(c, AMBERD)
            caps = (await call(c, AMBERD, "list_capabilities", {}))["result"]
            assert {r["server"] for r in caps["servers"] if r["healthy"]} == PROCUREMENT_SERVERS
            assert any(t["job_type"] == "procure_package" for t in caps["job_templates"])
            directory = (await call(erp, "mcp-erp", "list_vendors", {"prequalified_only": True}))["result"]["vendors"]
            expected_recipients = sorted([row["rfq_email"]] for row in directory)
            assert {v["vendor_id"] for v in directory} == {"V-A", "V-B", "V-C", "V-D"}
            job = await start_job(c)
            await submit_context(c, job)
            await approve(c, await ticket(c, world, job, "Approve RFQs"))
            for vendor, name in (("V-A", "email_VA_quote.eml"), ("V-B", "email_VB_quote.eml"), ("V-C", "email_VC_quote.eml")):
                await receive(c, job, vendor, name)
            assert (await receive(c, job, "V-B", "email_VB_quote_redelivery.eml"))["duplicate"]
            await receive(c, job, "V-X", "email_VX_unsolicited.eml")
            await receive(c, job, "V-D", "email_VD_nobid.eml", disposition="NO_BID")

            provisional = await ticket(c, world, job, "Approve V-C Rev A")
            p1 = GT["provisional_recommendation_before_rev_b"]
            rec = world.node_output(job, "recommend")
            assert rec["recommended_vendor"] == p1["recommended_vendor"]
            assert rec["recommended_total_usd"] == p1["leveled_total_usd"]
            assert rec["verdicts"][0]["reasons"] == ["critical_non_compliance:R-02"]
            assert world.node_output(job, "schedule_risk:V-A")["schedule"]["dates"]["P80"] == GT["schedule_risk"]["V-A"]["dates"]["P80"]
            assert world.node_output(job, "level_bids")["result"]["excluded"] == [{"vendor_id": "V-D", "reason": "NO_BID"}]
            assert not rows(world.erp, "SELECT po_number FROM purchase_orders")
            # R-22: V-A's $54k discrepancy (an OK envelope's hitl block) reached a person, with citations, BEFORE the award
            # ticket; no vendor vanished from the verdicts; the escalation ticket proposes no effects.
            [disc] = [t for t in ESCALATIONS[job] if t["trigger_type"] == "VENDOR_ARITHMETIC_DISCREPANCY"]
            assert "V-A" in disc["title"] and "54,000" in disc["question"] and disc["citation_ids"]
            assert sorted(v["vendor_id"] for v in rec["verdicts"]) == ["V-A", "V-B", "V-C", "V-D"]
            assert next(v for v in rec["verdicts"] if v["vendor_id"] == "V-D")["reasons"] == ["excluded:NO_BID"]
            assert any(e["trigger_type"] == "VENDOR_ARITHMETIC_DISCREPANCY" and e["blocking"] and e["hitl_id"] == disc["hitl_id"]
                       for e in rec["escalations"])
            order = dict(rows(world.harness, "SELECT json_extract(payload,'$.hitl_id'), seq FROM event_log"
                                             " WHERE event_type='HITL_OPENED' AND job_id=?", job))
            assert order[disc["hitl_id"]] < order[provisional["hitl_id"]]
            assert rows(world.harness, "SELECT proposed_diff LIKE '%\"effects\"%' FROM hitl_requests WHERE hitl_id=?",
                        disc["hitl_id"]) == [(0,)]
            assert rows(world.harness, "SELECT resolved_by FROM hitl_requests WHERE hitl_id=?", disc["hitl_id"]) == [
                ("script:alpha-reviewer",)]

            rev = await receive(c, job, "V-B", "email_VB_revB.eml", rev="B")
            assert "quote:V-B" in rev["invalidated_nodes"]
            assert not {"quote:V-A", "quote:V-C", "rfq_send:V-B"} & set(rev["invalidated_nodes"])
            assert len(rev["superseded_artifacts"]) == 1
            await approve(c, provisional, error="STALE_NONCE")
            assert not rows(world.erp, "SELECT po_number FROM purchase_orders")

            updated = await ticket(c, world, job, "Approve V-B Rev B")
            assert updated["decision_nonce"] != provisional["decision_nonce"]
            rec = world.node_output(job, "recommend")
            assert all(rec[k] == GT["recommendation"][k] for k in (
                "recommended_vendor", "recommended_total_usd", "cheapest_leveled_vendor",
                "premium_vs_cheapest_usd", "pct_of_budget_cap",
            ))
            assert rec["recommended_rev"] == "B"
            assert world.node_output(job, "schedule_risk:V-B")["schedule"]["dates"]["P80"] == GT["schedule_risk"]["V-B"]["dates"]["P80"]
            await approve(c, updated)
            await until_state(c, job, lambda x: x["status"] == "SUCCEEDED", world=world)

            # A caller-supplied vendor ID outside the ERP directory cannot turn into an address.
            unknown = await start_job(c, request_id="alpha-unknown-vendor", pool=("V-X",))
            await approve(c, await ticket(c, world, unknown, "Approve RFQs"))
            await until_state(c, unknown, lambda x: x["node_counts"].get("FAILED") == 1, world=world)
            [(error,)] = rows(world.harness, "SELECT last_error FROM dag_nodes WHERE job_id=? AND node_id='rfq_send:V-X'", unknown)
            assert "is not an ACTIVE prequalified ERP vendor" in error

        assert sorted(json.loads(recips) for (recips,) in rows(world.mail, "SELECT to_addrs FROM mail_messages")) == expected_recipients
        # R-10: the PO carries V-B's QUOTED price. The leveled total (the comparison oracle) is quote + owner adders.
        VB_QUOTE_PRICE, OWNER_ADDERS = 1_294_350, 24_000
        assert GT["recommendation"]["recommended_total_usd"] == 1_318_350 == VB_QUOTE_PRICE + OWNER_ADDERS
        assert rows(world.erp, "SELECT vendor_id,amount_usd,status,issued_at FROM purchase_orders") == [
            ("V-B", VB_QUOTE_PRICE, "DRAFT", None),
        ]
        [(terms,)] = rows(world.erp, "SELECT terms FROM purchase_orders")
        po_terms = json.loads(terms)
        assert po_terms["quote_rev"] == "B" and po_terms["lead_time"]["raw"] and po_terms["printed_total_usd"] == VB_QUOTE_PRICE
        # the award ticket showed all three figures, the exact PO effect, and the award citations (R-29/R-10/R-15)
        [(diff, cids)] = rows(world.harness, "SELECT proposed_diff, citation_ids FROM hitl_requests WHERE hitl_id=?",
                              updated["hitl_id"])
        packet = json.loads(diff)
        assert packet["pricing"] == {"vendor_price_usd": VB_QUOTE_PRICE, "owner_adders_usd": OWNER_ADDERS,
                                     "leveled_total_usd": 1_318_350}
        [po_effect] = packet["effects"]
        assert (po_effect["amount_usd"], po_effect["terms"]) == (VB_QUOTE_PRICE, po_terms) and po_effect["mode"] == "DRAFT"
        assert json.loads(cids) and all(c.startswith("cit_") for c in json.loads(cids))
        # every RFQ ticket carries to/subject/body for its sends; one consumed receipt per effect (4 RFQs + 1 PO)
        [(rfq_diff,)] = rows(world.harness, "SELECT proposed_diff FROM hitl_requests WHERE title LIKE 'Approve RFQs%'"
                                            " AND proposed_diff LIKE '%to_addrs%'")
        rfq_effects = json.loads(rfq_diff)["effects"]
        assert sorted(e["to_addrs"] for e in rfq_effects) == expected_recipients
        assert all(e["subject"] and e["body"] and e["request_hash"] for e in rfq_effects)
        assert rows(world.harness, "SELECT COUNT(*), SUM(status='CONSUMED') FROM dispatch_receipts") == [(5, 5)]
        assert rows(world.harness, "SELECT COUNT(*) FROM dispatch_receipts r JOIN idempotency_ledger l"
                                   " ON l.idem_key=r.consumed_idem_key AND l.request_hash=r.request_hash") == [(5,)]
        assert rows(world.erp, "SELECT hitl_approval_id FROM po_approvals") == [(updated["hitl_id"],)]
        assert rows(world.harness, "SELECT action,status,COUNT(*) FROM idempotency_ledger GROUP BY action,status ORDER BY action,status") == [
            ("create_po_draft", "COMMITTED", 1), ("send_email", "COMMITTED", 4),
        ]
        assert rows(world.harness, "SELECT status FROM hitl_requests WHERE hitl_id=?", provisional["hitl_id"]) == [("SUPERSEDED",)]


async def test_amberd_parks_work_for_a_tampered_mcp_schema(tmp_path):
    with ExitStack() as cleanup:
        world = World(tmp_path, cleanup)
        world.start_specialists(tampered=True)
        amberd = world.start_amberd()
        endpoint = McpEndpoint("mcp-doc-parser", world.urls["mcp-doc-parser"])
        with pytest.raises(ContractMismatch, match=r"parse_document inputSchema"):
            await endpoint.call("parse_document", {"artifact_id": "sha256:" + "0" * 64})
        async with Client(amberd) as c:
            caps = (await call(c, AMBERD, "list_capabilities", {}))["result"]
            assert {r["server"] for r in caps["servers"] if r["healthy"]} == PROCUREMENT_SERVERS - {"mcp-doc-parser"}
            job = await start_job(c, request_id="alpha-pin-mismatch")
            await submit_context(c, job)
            await ticket(c, world, job, "Specialist unavailable: mcp-doc-parser")
            assert not rows(world.harness, "SELECT output_ref FROM dag_nodes WHERE node_id='spec' AND output_ref IS NOT NULL")
        assert "parse_document inputSchema differs from the contract" in (tmp_path / "amberd.cli.log").read_text()


if __name__ == "__main__":
    from mcp_doc_parser.server import build_server

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve"])
    parser.add_argument("--blob-dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    server = build_server(args.blob_dir)
    server._tool_manager.get_tool("parse_document").parameters["description"] = "Unpinned tool schema"
    asyncio.run(server.run_streamable_http_async(host="127.0.0.1", port=args.port))
