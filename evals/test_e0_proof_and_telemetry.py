"""E0 (#34): proof-export ownership (C-06), logical-action identity (C-07), trace correlation, honest cost reporting.

Non-live. Builds a real harness.db from the contract schema plus real-shaped mail.db / erp.db files that TWO jobs share
(as scripts/demo.py does), then runs the real ``build_proof`` / ``write_proof`` / ``build_trace_bundle`` / ``cost_report``.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from amber_harness.proof_export import build_proof, write_proof
from amber_harness.telemetry import (
    Pricing,
    build_trace_bundle,
    cost_report,
)
from amber_schemas.validate import contract_text

CHASE_TO = ["a@sub.example", "b@sub.example", "c@sub.example", "d@sub.example", "e@sub.example"]


class World:
    def __init__(self, d: Path) -> None:
        self.d = d
        self.harness, self.mail, self.erp = d / "harness.db", d / "mail.db", d / "erp.db"
        h = sqlite3.connect(self.harness)
        h.executescript(contract_text("harness.sql"))
        h.close()
        with sqlite3.connect(self.mail) as c:
            c.execute("CREATE TABLE mail_messages(message_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, direction TEXT,"
                      " to_addrs TEXT, subject TEXT, delivered INTEGER DEFAULT 1, created_at TEXT DEFAULT '2026-01-01')")
        with sqlite3.connect(self.erp) as c:
            c.execute("CREATE TABLE purchase_orders(po_number TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, vendor_id TEXT,"
                      " amount_usd INTEGER, status TEXT, created_at TEXT DEFAULT '2026-01-01')")

    def job(self, job_id: str) -> None:
        with sqlite3.connect(self.harness) as c:
            c.execute("INSERT INTO jobs(job_id, goal_text, goal_spec) VALUES (?,?,?)", (job_id, "goal", "{}"))
            c.execute("INSERT INTO event_log(job_id,event_type,node_id,payload,plan_version) VALUES (?,?,?,?,1)",
                      (job_id, "JOB_CREATED", None, "{}"))

    def send(self, job_id: str, node: str, to: list[str], key: str, *, ledgered: bool = True, status: str = "COMMITTED",
             action: str = "send_email", subject: str = "Chase") -> str:
        """One provider mail row, and (unless ``ledgered`` is False) its ledger row + approval/receipt chain."""
        ref = f"<{key}@mail>"
        with sqlite3.connect(self.mail) as c:
            c.execute("INSERT INTO mail_messages(message_id,idempotency_key,direction,to_addrs,subject) VALUES (?,?,?,?,?)",
                      (ref, key, "OUTBOUND", json.dumps(to), subject))
        if ledgered:
            self._ledger(job_id, node, "email", action, key, ref, status)
        return ref

    def po(self, job_id: str, vendor: str, key: str, *, ledgered: bool = True) -> str:
        ref = f"PO-{key}"
        with sqlite3.connect(self.erp) as c:
            c.execute("INSERT INTO purchase_orders(po_number,idempotency_key,vendor_id,amount_usd,status) VALUES (?,?,?,?,?)",
                      (ref, key, vendor, 1000, "DRAFT"))
        if ledgered:
            self._ledger(job_id, "po_draft", "erp", "create_po_draft", key, ref, "COMMITTED")
        return ref

    def _ledger(self, job_id: str, node: str, connector: str, action: str, key: str, ref: str, status: str) -> None:
        with sqlite3.connect(self.harness) as c:
            c.execute("PRAGMA foreign_keys=OFF")
            hitl, appr = f"hitl_{key}", f"approve:{node}"
            rh = f"rh_{key}"
            c.execute("INSERT OR IGNORE INTO hitl_requests(hitl_id,job_id,node_id,trigger_type,severity,status,title,question,"
                      "options,proposed_diff,citation_ids,decision_nonce,resolved_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (hitl, job_id, appr, "IRREVERSIBLE_ACTION", "HIGH", "APPROVED", f"Approve {node}", "?", "[]",
                       json.dumps({"effects": [{"node_id": node, "connector": connector, "action": action, "request_hash": rh}]}),
                       "[]", "n", "tester"))
            c.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,mode,status,"
                      "external_ref,committed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, job_id, node, connector, action, rh, "COMMIT", status, ref, "2026-01-01T00:00:00Z"))
            if status == "COMMITTED":
                c.execute("INSERT INTO dispatch_receipts(receipt_id,job_id,hitl_id,approval_node_id,effect_node_id,request_hash,"
                          "packet_hash,evidence_revision,approver,expires_at,status,consumed_idem_key,consumed_at)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (f"rcpt_{key}", job_id, hitl, appr, node, rh, "p", "e", "tester", "2027-01-01", "CONSUMED", key,
                           "2026-01-01T00:00:00Z"))
            c.execute("INSERT INTO event_log(job_id,event_type,node_id,payload,plan_version) VALUES (?,?,?,?,1)",
                      (job_id, "NODE_SUCCEEDED", node, "{}"))

    def proof(self, job_id: str) -> dict[str, Any]:
        return build_proof(self.harness, job_id, mail_db=self.mail, erp_db=self.erp)


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def two_jobs(w: World) -> None:
    """job_1 chases five distinct recipients and drafts a PO; job_2 sends one RFQ and drafts its own PO; shared files."""
    w.job("job_1")
    w.job("job_2")
    for i, to in enumerate(CHASE_TO):
        w.send("job_1", "chase", [to], f"k1_{i}")
    w.po("job_1", "V-A", "po1")
    w.send("job_2", "rfq_send:V-B", ["vb@vendor.example"], "k2_0", subject="RFQ")
    w.po("job_2", "V-B", "po2")


# ---- C-06 -------------------------------------------------------------------------------------------------------------
def test_c06_two_jobs_sharing_provider_dbs_have_no_false_orphans(w: World) -> None:
    two_jobs(w)
    p1, p2 = w.proof("job_1"), w.proof("job_2")
    assert p1["checks"]["provider_rows_without_ledger_row"] == 0
    assert p2["checks"]["provider_rows_without_ledger_row"] == 0
    assert p1["ownership"]["counts"] == {"owned_by_target_job": 6, "owned_by_other_job": 2, "unledgered_orphan": 0}
    assert p2["ownership"]["counts"] == {"owned_by_target_job": 2, "owned_by_other_job": 6, "unledgered_orphan": 0}
    assert {r["job_id"] for r in p1["ownership"]["owned_by_other_job"]} == {"job_2"}


def test_c06_genuinely_unledgered_rows_still_fail_loudly(w: World) -> None:
    two_jobs(w)
    w.send("job_1", "chase", ["ghost@x.example"], "ghost_mail", ledgered=False)
    w.po("job_1", "V-Z", "ghost_po", ledgered=False)
    for job in ("job_1", "job_2"):  # an orphan is an orphan from either job's point of view
        p = w.proof(job)
        assert p["checks"]["provider_rows_without_ledger_row"] == 2
        assert {r["ref"] for r in p["ownership"]["unledgered_orphan"]} == {"<ghost_mail@mail>", "PO-ghost_po"}


def test_c06_uncommitted_ledger_row_does_not_launder_an_orphan(w: World) -> None:
    two_jobs(w)
    w.send("job_2", "rfq_send:V-C", ["vc@vendor.example"], "prep_only", status="PREPARED")
    assert w.proof("job_1")["checks"]["provider_rows_without_ledger_row"] == 1


# ---- C-07 -------------------------------------------------------------------------------------------------------------
def test_c07_five_chases_to_five_recipients_are_not_duplicates(w: World) -> None:
    two_jobs(w)
    p = w.proof("job_1")
    assert p["checks"]["repeated_logical_sends"] == 0
    chase = [a for a in p["logical_actions"] if a["phase"] == "chase"]
    assert sorted(a["party"][0] for a in chase) == sorted(CHASE_TO) and all(a["count"] == 1 for a in chase)


def test_c07_same_recipient_under_new_idempotency_key_is_a_duplicate(w: World) -> None:
    two_jobs(w)
    w.send("job_1", "chase", [CHASE_TO[2].upper()], "k1_dup")  # same recipient (case-insensitive), different key
    p = w.proof("job_1")
    assert p["checks"]["repeated_logical_sends"] == 1
    dup = [a for a in p["logical_actions"] if a["count"] > 1]
    assert len(dup) == 1 and dup[0]["party"] == [CHASE_TO[2]] and dup[0]["count"] == 2
    assert w.proof("job_2")["checks"]["repeated_logical_sends"] == 0  # another job's duplicate is not job_2's


def test_c07_checks_keep_their_legacy_shape(w: World) -> None:
    two_jobs(w)
    assert set(w.proof("job_2")["checks"]) == {
        "repeated_logical_sends", "committed_effects_without_consumed_receipt", "committed_effects_without_provider_row",
        "provider_rows_without_ledger_row", "receipts_minted", "receipts_consumed", "approvals_reopened_after_receipt_expiry"}


# ---- Feature 66 -------------------------------------------------------------------------------------------------------
def test_trace_bundle_joins_every_committed_effect(w: World) -> None:
    two_jobs(w)
    with sqlite3.connect(w.harness) as c:  # a specialist call + node span on the PO node
        c.execute("INSERT INTO telemetry_spans(span_id,trace_id,node_id,span_kind,name,started_at) VALUES"
                  " ('span_n','job_1','po_draft','NODE','po_draft','2026-01-01'),"
                  " ('span_m','job_1','po_draft','MCP_CALL','mcp-x/tool','2026-01-01')")
    b = build_trace_bundle(w.harness, "job_1")
    assert b["trace_id"] == "job_1" and b["counts"]["committed_effects"] == 6
    assert b["counts"]["incomplete_committed_effects"] == 0
    po = next(x for x in b["chains"] if x["node_id"] == "po_draft")
    assert (po["correlation_id"], po["approval_receipt_id"], po["approval_ticket_id"], po["provider_effect_id"]) == (
        "po1", "rcpt_po1", "hitl_po1", "PO-po1")
    assert [x["specialist_call_id"] for x in po["specialist_calls"]] == ["span_m"] and po["node_span_ids"] == ["span_n"]
    assert all(x["trace_id"] == "job_1" for x in b["chains"])
    with sqlite3.connect(w.harness) as c:  # works on a plain connection too
        assert build_trace_bundle(c, "job_1")["counts"] == b["counts"]


def test_trace_bundle_flags_a_chain_missing_its_receipt(w: World) -> None:
    two_jobs(w)
    with sqlite3.connect(w.harness) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("UPDATE dispatch_receipts SET consumed_idem_key=NULL, status='ACTIVE' WHERE consumed_idem_key='po1'")
    b = build_trace_bundle(w.harness, "job_1")
    bad = [x for x in b["chains"] if not x["complete"]]
    assert [x["correlation_id"] for x in bad] == ["po1"] and "receipt" in bad[0]["missing"]
    assert b["counts"]["incomplete_committed_effects"] == 1


def test_trace_bundle_is_in_proof_export_output(w: World, tmp_path: Path) -> None:
    two_jobs(w)
    j, m = write_proof(w.proof("job_1"), tmp_path / "out")
    data = json.loads(j.read_text())
    assert data["trace"]["counts"]["committed_effects"] == 6 and data["cost"]["total"]["status"] == "UNAVAILABLE"
    assert "## Trace" in m.read_text() and "## Cost" in m.read_text()


def test_unknown_job_raises(w: World) -> None:
    with pytest.raises(KeyError):
        build_trace_bundle(w.harness, "job_nope")


# ---- Feature 67 -------------------------------------------------------------------------------------------------------
PRICING = Pricing("test-v1", {"claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.1}})


def span(w: World, sid: str, kind: str = "LLM", model: str | None = "claude-sonnet-5-5", cost: float = 0.0,
         tokens: tuple[int, int] = (1000, 100), **attrs: Any) -> None:
    with sqlite3.connect(w.harness) as c:
        c.execute("INSERT INTO telemetry_spans(span_id,trace_id,span_kind,name,model,input_tokens,output_tokens,cost_usd,"
                  "started_at,attrs) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (sid, "job_1", kind, "x", model, tokens[0], tokens[1], cost, "2026-01-01", json.dumps(attrs)))


def report(w: World) -> dict[str, Any]:
    with sqlite3.connect(w.harness) as c:
        return cost_report(c, "job_1", pricing=PRICING)


def test_cost_no_usage_is_unavailable_not_zero(w: World) -> None:
    w.job("job_1")
    t = report(w)["total"]
    assert t["status"] == "UNAVAILABLE" and t["cost_usd"] is None and t["runs"] == 0 and "no LLM usage" in t["reason"]


def test_cost_priced_live_call_is_measured_with_pricing_version(w: World) -> None:
    w.job("job_1")
    span(w, "s1", cost=0.003, pricing_version="test-v1")
    r = report(w)
    assert r["total"]["status"] == "MEASURED" and r["total"]["cost_usd"] == 0.003
    assert r["models"][0]["model"] == "claude-sonnet-5-5" and r["models"][0]["pricing_versions"] == ["test-v1"]


def test_cost_unpriced_model_is_unavailable_and_taints_the_total(w: World) -> None:
    w.job("job_1")
    span(w, "s1", cost=0.003, pricing_version="test-v1")
    span(w, "s2", model="mystery-model", cost_unavailable=True)
    r = report(w)
    by = {m["model"]: m for m in r["models"]}
    assert by["mystery-model"]["status"] == "UNAVAILABLE" and by["mystery-model"]["cost_usd"] is None
    assert "pricing table" in by["mystery-model"]["reason"]
    assert r["total"]["status"] == "UNAVAILABLE" and r["total"]["cost_usd"] is None
    assert r["total"]["priced_subset_usd"] == 0.003


def test_cost_replay_run_is_inconclusive_never_zero_measured(w: World) -> None:
    w.job("job_1")
    span(w, "s1", cost=0.0, pricing_version="test-v1", replay=True)
    r = report(w)
    assert r["total"]["status"] == "INCONCLUSIVE" and r["total"]["cost_usd"] is None
    assert r["models"][0]["status"] == "INCONCLUSIVE" and "replay" in r["models"][0]["reason"]


def test_cost_subscription_is_estimate_and_missing_pricing_version_is_unavailable(w: World) -> None:
    w.job("job_1")
    span(w, "s1", cost=0.5, pricing_version="test-v1", cost_basis="SUBSCRIPTION (imputed at list API price)")
    assert report(w)["total"]["status"] == "ESTIMATE"
    span(w, "s2", model="claude-haiku-5-5", cost=0.0)  # tokens but no pricing version / cost basis recorded on the span
    with sqlite3.connect(w.harness) as c:
        r = cost_report(c, "job_1")  # no pricing table supplied either
    assert {m["model"]: m["status"] for m in r["models"]}["claude-haiku-5-5"] == "UNAVAILABLE"


def test_cost_specialist_usage_on_mcp_spans_is_counted(w: World) -> None:
    w.job("job_1")
    span(w, "m1", kind="MCP_CALL", model=None, tokens=(0, 0),
         specialist_usage={"llm_calls": 2, "models": ["claude-sonnet-5-5"], "input_tokens": 500, "output_tokens": 50,
                           "pricing_version": "test-v1", "cost_usd": 0.002})
    span(w, "m2", kind="MCP_CALL", model=None, tokens=(0, 0),
         specialist_usage={"llm_calls": 1, "models": ["m-unpriced"], "input_tokens": 5, "output_tokens": 5,
                           "cost_unavailable": True})
    r = report(w)
    by = {m["model"]: m for m in r["models"]}
    assert by["claude-sonnet-5-5"]["runs"] == 2 and by["claude-sonnet-5-5"]["status"] == "MEASURED"
    assert by["m-unpriced"]["status"] == "UNAVAILABLE" and r["total"]["status"] == "UNAVAILABLE"
