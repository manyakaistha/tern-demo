"""One command that proves the blueprint's executable parts are consistent.

    pip install -r requirements-verify.txt
    python tools/verify_blueprint.py

Checks:
  1. harness.sql builds on SQLite and enforces its invariants (dedupe, idempotency, CHECKs, FKs, view)
  2. all JSON Schemas are valid Draft 2020-12; ground-truth-derived envelopes validate; bad ones are rejected
  3. fixtures/ground_truth.json is reproducible from fixtures/scenario_alpha.json
  4. kill -9 prototype: exactly one email in both crash windows
  5. inbound MCP smoke on the real SDK (structuredContent + idempotent create)
  6. cost estimator runs
  7. IMPLEMENTATION_BLUEPRINT.md covers every required section of the brief
  8. every tool named in blueprint section 5 has in/out schemas in the registry, and vice versa
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parents[1]
PY = [sys.executable, "-I"]
results: list[tuple[str, bool, str]] = []


def check(name):
    def deco(fn):
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except Exception as e:  # noqa: BLE001
            results.append((name, False, f"{type(e).__name__}: {e}"))
        return fn
    return deco


def expect_integrity_error(con, sql, args=()):
    try:
        con.execute(sql, args)
    except sqlite3.IntegrityError:
        return
    raise AssertionError(f"expected IntegrityError for: {sql[:70]}")


@check("1. harness.sql builds + enforces invariants")
def _ddl():
    con = sqlite3.connect(":memory:", isolation_level=None)
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript((ROOT / "schemas/harness.sql").read_text(encoding="utf-8"))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"jobs", "dag_nodes", "dag_edges", "checkpoints", "event_log", "idempotency_ledger", "artifacts",
                "citations", "hitl_requests", "telemetry_spans", "waits", "entities", "entity_aliases", "node_reads"}
    assert required <= tables, required - tables
    con.execute("INSERT INTO jobs(job_id,client_request_id,goal_text,goal_spec) VALUES ('j1','r1','g','{}')")
    expect_integrity_error(con, "INSERT INTO jobs(job_id,client_request_id,goal_text,goal_spec) VALUES ('j2','r1','g','{}')")  # idempotent create
    expect_integrity_error(con, "INSERT INTO jobs(job_id,goal_text,goal_spec,status) VALUES ('j3','g','{}','BOGUS')")         # CHECK
    expect_integrity_error(con, "INSERT INTO jobs(job_id,goal_text,goal_spec) VALUES ('j4','g','not json')")                 # json_valid
    con.execute("INSERT INTO event_log(job_id,event_type,payload,dedupe_key,plan_version) VALUES ('j1','EXTERNAL_EVENT_RECEIVED','{}','email:<m1@x>',1)")
    expect_integrity_error(con, "INSERT INTO event_log(job_id,event_type,payload,dedupe_key,plan_version) VALUES ('j1','EXTERNAL_EVENT_RECEIVED','{}','email:<m1@x>',1)")  # webhook dedupe
    expect_integrity_error(con, "INSERT INTO event_log(job_id,event_type,payload,plan_version) VALUES ('nope','X','{}',1)")   # FK
    con.execute("INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status) VALUES ('k','j1','n','email','send_rfq','h','PREPARED')")
    expect_integrity_error(con, "INSERT INTO idempotency_ledger(idem_key,job_id,node_id,connector,action,request_hash,status) VALUES ('k','j1','n','email','send_rfq','h','PREPARED')")
    con.execute("INSERT INTO dag_nodes(job_id,node_id,node_type,plan_version) VALUES ('j1','a','t',1),('j1','b','t',1)")
    con.execute("INSERT INTO dag_edges(job_id,from_node,to_node) VALUES ('j1','a','b')")
    expect_integrity_error(con, "INSERT INTO dag_edges(job_id,from_node,to_node) VALUES ('j1','a','zzz')")
    con.execute("INSERT INTO telemetry_spans(span_id,trace_id,span_kind,name,model,input_tokens,output_tokens,cost_usd,started_at) VALUES ('s1','j1','LLM','m','claude-sonnet-5-5',1000,200,0.004,'t'),('s2','j1','LLM','m','claude-haiku-5-5',500,50,0.0001,'t')")
    econ = con.execute("SELECT llm_calls, input_tokens, cost_usd FROM v_job_economics WHERE job_id='j1'").fetchone()
    assert econ == (2, 1500, 0.0041), econ
    # connectors.sql: sandbox systems of record
    erp = sqlite3.connect(":memory:", isolation_level=None)
    erp.execute("PRAGMA foreign_keys=ON")
    erp.executescript((ROOT / "schemas/connectors.sql").read_text(encoding="utf-8"))
    erp.execute("INSERT INTO vendors(vendor_id,legal_name,prequalified,rfq_email) VALUES ('V-B','Tarnhollow Power Systems (SYNTHETIC)',1,'bids@tarnhollow.example')")
    erp.execute("INSERT INTO budget_lines VALUES ('26-2300-002','480V main swgr',1450000,0)")
    erp.execute("INSERT INTO equipment_items VALUES ('EQ-26-2300-002','SWG-480V-DC02','480V main switchgear','26 23 00','26-2300-002')")
    erp.execute("INSERT INTO purchase_orders(po_number,idempotency_key,vendor_id,erp_item_id,budget_code,amount_usd) VALUES ('PO-1','k1','V-B','EQ-26-2300-002','26-2300-002',1318350)")
    expect_integrity_error(erp, "INSERT INTO purchase_orders(po_number,idempotency_key,vendor_id,erp_item_id,budget_code,amount_usd) VALUES ('PO-2','k1','V-B','EQ-26-2300-002','26-2300-002',1318350)")  # no duplicate PO
    erp.execute("INSERT INTO mail_messages(message_id,idempotency_key,thread_id,direction,from_addr,to_addrs,subject,body_text) VALUES ('<m1@a>','k1','t1','OUTBOUND','amber@gc.example','[\"bids@tarnhollow.example\"]','RFQ','x')")
    expect_integrity_error(erp, "INSERT INTO mail_messages(message_id,idempotency_key,thread_id,direction,from_addr,to_addrs,subject,body_text) VALUES ('<m2@a>','k1','t1','OUTBOUND','amber@gc.example','[\"bids@tarnhollow.example\"]','RFQ','x')")  # no duplicate email
    ctables = [r[0] for r in erp.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return f"harness {len(tables)} tables + connectors {len(ctables)} tables; 9 constraint violations correctly rejected; economics view = {econ}"


def cid(s: str) -> str:
    return "cit_" + hashlib.sha256(s.encode()).hexdigest()[:16]


def art(s: str) -> str:
    return "sha256:" + hashlib.sha256(s.encode()).hexdigest()


@check("2. JSON Schemas valid + ground truth fits contracts + negatives rejected")
def _schemas():
    env = json.loads((ROOT / "schemas/envelope.schema.json").read_text(encoding="utf-8"))
    tools = json.loads((ROOT / "schemas/tools.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(env)
    Draft202012Validator.check_schema(tools)
    gt = json.loads((ROOT / "fixtures/ground_truth.json").read_text(encoding="utf-8"))

    def sub(name):  # validator for one $def of tools.schema.json
        return Draft202012Validator({"$schema": tools["$schema"], "$defs": tools["$defs"], "$ref": f"#/$defs/{name}"})

    # Build the level_bids result an agent should return after Rev B, straight from ground truth
    lev = gt["phase2_after_rev_b"]["leveling"]
    bid_tab = []
    for vid, r in lev.items():
        bid_tab.append({"vendor_id": vid, "rev": r["rev"], "line_item_sum": r["line_item_sum"], "printed_total": r["printed_total"],
                        "arithmetic_ok": r["arithmetic_discrepancy"] == 0, "arithmetic_delta": r["arithmetic_discrepancy"],
                        "adders": [{"scope_item": k, "amount": v, "reason": "EXCLUDED", "citation_ids": [cid(f"{vid}:{k}:excl"), cid(f"allow:{k}")]} for k, v in r["adders"].items()],
                        "leveled_total": r["leveled_total"]})
    result = {"bid_tab": bid_tab, "ranking": gt["phase2_after_rev_b"]["ranking_by_leveled_total"],
              "excluded": gt["phase1_rev_a"]["excluded_from_leveling"]}
    sub("level_bids_out").validate(result)
    citations = [{"citation_id": cid("V-A:freight_to_jobsite:excl"), "artifact_id": art("quote:V-A:revA"), "logical_name": "quote:V-A rev A",
                  "anchor_type": "PDF_SPAN", "page": 14, "bbox": [72.0, 688.4, 540.0, 702.1],
                  "quoted_text": "Prices FOB factory; freight, offloading and rigging by others", "verified": True, "verifier": "exact"},
                 {"citation_id": cid("allow:freight_to_jobsite"), "artifact_id": art("budget.xlsx"), "anchor_type": "XLSX_CELL",
                  "sheet_cell": "Leveling Allowances!C4", "quoted_text": "38500", "verified": True, "verifier": "cell_value"}]
    envelope = {"schema_version": "amber.envelope/1.0", "status": "OK", "result": result, "citations": citations,
                "confidence": {"score": 0.93, "band": "HIGH", "method": "rule_composite",
                               "components": {"extraction": 0.97, "citation_coverage": 1.0, "arithmetic": 1.0, "cross_source_agreement": 0.9}},
                "hitl": {"required": False},
                "telemetry": {"latency_ms": 41, "llm_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                "provenance": {"server": "mcp-bid-leveler", "tool": "level_bids", "tool_version": "0.1.0", "input_fingerprint": "0" * 64}}
    Draft202012Validator(env).validate(envelope)

    # forecast + compliance + create-job contracts against ground truth
    for vid, s in gt["schedule_risk"].items():
        sub("forecast_delivery_out").validate({"vendor_id": vid, "dates": s["dates"], "weeks_from_award": s["weeks_from_award"],
                                               "p_on_time": s["p_on_time"], "float_at_p80_days": s["float_at_p80_days"],
                                               "drivers": [{"factor": "manufacturing", "spearman_rho": 0.8}]})
    f = gt["phase1_rev_a"]["compliance_findings"]["V-B"][0]
    sub("check_compliance_out").validate({"vendor_id": "V-B", "verdict": "NON_COMPLIANT", "findings": [{
        "req_id": f["req_id"], "clause": f["clause"], "param": f["param"], "required": f["required"], "offered": f["offered"],
        "verdict": f["severity"], "spec_citation_id": cid("spec:R-02"), "vendor_citation_ids": [cid("V-B:kaic")]}]})
    sub("create_procurement_job_in").validate({"goal_text": "Get the 480V switchgear package ordered by 2027-03-15", "client_request_id": "req-0001-alpha"})

    # negatives: each must be rejected
    negatives = {
        "missing citations[]": ({k: v for k, v in envelope.items() if k != "citations"}, Draft202012Validator(env)),
        "PDF_SPAN without bbox": ({**envelope, "citations": [{**citations[0], "bbox": None} if False else {k: v for k, v in citations[0].items() if k != "bbox"}]}, Draft202012Validator(env)),
        "hitl.required without reasons": ({**envelope, "hitl": {"required": True}}, Draft202012Validator(env)),
        "confidence > 1": ({**envelope, "confidence": {**envelope["confidence"], "score": 1.2}}, Draft202012Validator(env)),
        "float money in bid_tab": ({**result, "bid_tab": [{**bid_tab[0], "leveled_total": 1304700.5}]}, sub("level_bids_out")),
        "unknown scope reason": ({**result, "bid_tab": [{**bid_tab[0], "adders": [{"scope_item": "x", "amount": 1, "reason": "GUESSED", "citation_ids": []}]}]}, sub("level_bids_out")),
    }
    rejected = []
    for label, (inst, v) in negatives.items():
        try:
            v.validate(inst)
        except ValidationError:
            rejected.append(label)
            continue
        raise AssertionError(f"negative case accepted: {label}")
    return f"2 schema files valid; 7 positive instances from ground truth OK; {len(rejected)}/{len(negatives)} negatives rejected"


def run(args, name):
    p = subprocess.run(PY + args, capture_output=True, text=True, cwd=ROOT, timeout=180)
    if p.returncode != 0:
        raise AssertionError(f"{name} exit {p.returncode}: {(p.stdout + p.stderr)[-600:]}")
    return p.stdout.strip().splitlines()


@check("3. ground truth reproducible")
def _gt():
    return run(["tools/compute_ground_truth.py", "--check"], "ground truth")[-1]


@check("4. kill -9 => exactly one email (both crash windows)")
def _kill9():
    out = run(["tools/proto_idempotent_send.py"], "kill9")
    assert all(l.startswith("PASS") for l in out), out
    return f"{len(out)} crash windows PASS"


@check("5. inbound MCP smoke: codegen models -> MCPServer -> envelope validated (mcp 2.3.0)")
def _mcp():
    out = run(["tools/smoke_inbound_mcp.py"], "mcp smoke")
    assert out[-1].startswith("PASS"), out
    return "generated AmberEnvelope via structuredContent validates against both schema files; idempotent create; if/then gap caught by jsonschema"


@check("6. cost estimator runs")
def _cost():
    out = run(["tools/estimate_cost.py"], "cost")
    return [l for l in out if l.startswith("ESTIMATED LLM")][0]


REQUIRED_SECTIONS = [
    # Phase 1
    "Hackathon facts", "Flagship workflow", "Edge-case", "Failure-mode",
    # Phase 2A
    "Goal-to-DAG Planner", "Execution Engine", "Idempotent Side-Effect Ledger", "Memory & Artifact Graph",
    "Citation", "HITL", "Observability",
    # Phase 2B
    "Inbound MCP Server", "mcp-doc-parser", "mcp-bid-leveler", "mcp-spec-compliance", "mcp-schedule-risk",
    "Email", "ERP", "Document Vault", "Schedule", "Team Comms", "Vendor Intelligence", "Portability",
    # Phase 3
    "Judge Stress Test", "MVP", "Stretch", "Cut",
    # Phase 4
    "Directory Structure", "Database Schema", "JSON Schemas", "Model Routing", "Fixture Pack", "Chaos Eval",
    "Day-by-Day", "Demo Script", "Slide Deck",
]


@check("7. blueprint covers every required section")
def _coverage():
    bp = (ROOT / "IMPLEMENTATION_BLUEPRINT.md").read_text(encoding="utf-8")
    heads = "\n".join(l for l in bp.splitlines() if l.startswith("#"))
    missing = [s for s in REQUIRED_SECTIONS if s.lower() not in heads.lower()]
    assert not missing, f"missing headings: {missing}"
    return f"{len(REQUIRED_SECTIONS)} required headings present; {len(bp.splitlines())} lines"


@check("8. every tool in blueprint section 5 has an in/out schema (and vice versa)")
def _registry():
    import re
    tools = json.loads((ROOT / "schemas/tools.schema.json").read_text(encoding="utf-8"))
    reg = {s: t for s, t in tools["x-tool-registry"].items() if not s.startswith("_")}
    defs = tools["$defs"]
    n = 0
    for server, ts in reg.items():
        for tool, io in ts.items():
            for side in ("in", "out"):
                ref = io[side].split("/")[-1]
                assert ref in defs, f"{server}.{tool}.{side} -> missing $def {ref}"
            n += 1
    bp = (ROOT / "IMPLEMENTATION_BLUEPRINT.md").read_text(encoding="utf-8")
    s5 = bp[bp.index("## 5. Connectors"):bp.index("### 5.4")]
    all_tools = {t for ts in reg.values() for t in ts}
    # first-column tool names of the 5.1/5.2 tables
    named = set(re.findall(r"^\| `([a-z_]+)` \|", s5, flags=re.M))
    # MCP-tool column of the 5.3 connector table
    s53 = s5[s5.index("### 5.3"):]
    rows = re.findall(r"^\| \*\*[^|]+\| ([^|]+)\|", s53, flags=re.M)
    assert len(rows) == 6, f"expected 6 connector rows in 5.3, got {len(rows)}"
    for row in rows:
        named |= set(re.findall(r"`([a-z_]+)`", row.split("(")[0]))
    missing_schema = sorted(named - all_tools)
    undocumented = sorted(all_tools - set(re.findall(r"`([a-z_]+)`", s5)))
    assert not missing_schema, f"named in blueprint but no schema: {missing_schema}"
    assert not undocumented, f"in registry but not in blueprint section 5: {undocumented}"
    return f"{n} tools across {len(reg)} servers; all refs resolve; blueprint section 5 and registry agree ({len(named)} names checked)"


if __name__ == "__main__":
    w = max(len(n) for n, _, _ in results)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:{w}}  {detail}")
    sys.exit(0 if all(ok for _, ok, _ in results) else 1)
