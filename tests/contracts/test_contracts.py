"""Slice 1 contract tests: promoted contracts, codegen base class, boundary validator."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from amber_schemas import validate as V
from amber_schemas.envelope import build_envelope, build_error_envelope
from amber_schemas.models import envelope as E
from amber_schemas.models import tools as T
from amber_schemas.testing import unexpected_nulls

ROOT = Path(__file__).resolve().parents[2]
BLUEPRINT = ROOT / "kaya-track01-blueprint"
CONTRACTS = ROOT / "packages/amber_schemas/src/amber_schemas/contracts"


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.mark.parametrize("name", ["harness.sql", "connectors.sql"])
def test_promoted_contract_is_byte_identical_to_blueprint(name):
    assert sha(CONTRACTS / name) == sha(BLUEPRINT / "schemas" / name), f"{name} drifted from the frozen blueprint"


def test_envelope_contract_adds_only_optional_usage_breakdowns_and_cache_write_1h_tokens():
    bp = json.loads((BLUEPRINT / "schemas/envelope.schema.json").read_text())
    pk = json.loads((CONTRACTS / "envelope.schema.json").read_text())
    props = pk["$defs"]["cost_telemetry"]["properties"]
    assert props.pop("cache_write_1h_tokens") == {"type": "integer", "minimum": 0}
    for key in ("by_model", "recorded_by_model"):
        assert props.pop(key) == {"$ref": "#/$defs/model_token_counts"}
    assert pk["$defs"].pop("model_token_counts") == {
        "type": "object", "additionalProperties": {
            "type": "object", "additionalProperties": {"type": "integer", "minimum": 0}}}
    assert pk == bp
    telemetry = E.CostTelemetry(latency_ms=1, llm_calls=1, input_tokens=2, output_tokens=133,
                                cache_write_tokens=1172, cache_write_1h_tokens=1172, cost_usd=0.0003011,
                                by_model={"claude-haiku-5-5": {"input_tokens": 2}},
                                recorded_by_model={"claude-haiku-5-5": {"output_tokens": 133}})
    env = build_envelope(server="amber-computer", tool="list_capabilities", tool_version="t", input_obj={},
                         result={"job_templates": [], "servers": []})
    env["telemetry"] = telemetry.model_dump(mode="json", by_alias=True)
    V.validate_boundary("amber-computer", "list_capabilities", env)
    env["telemetry"]["cache_write_1h_tokens"] = -1
    with pytest.raises(V.ContractViolation):
        V.validate_boundary("amber-computer", "list_capabilities", env)
    env["telemetry"]["cache_write_1h_tokens"] = 1172
    env["telemetry"]["by_model"]["claude-haiku-5-5"]["input_tokens"] = -1
    with pytest.raises(V.ContractViolation):
        V.validate_boundary("amber-computer", "list_capabilities", env)


# Enterprise tools (#36 Gmail ingest, #40 PO lifecycle) live only in the packaged contract: the frozen blueprint
# (IMPLEMENTATION_BLUEPRINT.md section 5 and its verifier check 8) does not name them, so its tools.schema.json copy
# stays as frozen and the packaged copy is a strictly additive superset with exactly this extension set.
CONTRACT_EXTENSIONS = {
    "mcp-erp": {"issue_po", "record_supplier_ack", "amend_po", "record_delivery", "resolve_po_exception", "get_po"},
    "mcp-gmail": {"gmail_list_messages", "gmail_get_message", "gmail_sync_status", "gmail_list_quarantine",
                  "gmail_assign_quarantine", "gmail_project_history"},
}


def test_promoted_tools_contract_is_the_frozen_blueprint_plus_only_the_declared_extensions():
    bp = json.loads((BLUEPRINT / "schemas/tools.schema.json").read_text(encoding="utf-8"))
    pk = json.loads((CONTRACTS / "tools.schema.json").read_text(encoding="utf-8"))
    assert set(pk) == set(bp)
    for key in set(bp) - {"$defs", "x-tool-registry"}:
        assert pk[key] == bp[key], f"top-level {key} drifted from the frozen blueprint"
    for name, d in bp["$defs"].items():
        assert pk["$defs"].get(name) == d, f"$defs/{name} drifted from the frozen blueprint"
    bp_reg, pk_reg = bp["x-tool-registry"], pk["x-tool-registry"]
    for server, tools in bp_reg.items():
        if not isinstance(tools, dict):
            assert pk_reg[server] == tools
            continue
        for tool, io in tools.items():
            assert pk_reg[server].get(tool) == io, f"{server}.{tool} drifted from the frozen blueprint"
    extra = {s: set(t) - set(bp_reg.get(s, {})) for s, t in pk_reg.items() if isinstance(t, dict)}
    assert {s: t for s, t in extra.items() if t} == CONTRACT_EXTENSIONS
    added_defs = set(pk["$defs"]) - set(bp["$defs"])
    used = {io[side].split("/")[-1] for s, ts in CONTRACT_EXTENSIONS.items() for t in ts
            for io in [pk_reg[s][t]] for side in ("in", "out")}
    assert used <= set(pk["$defs"]), f"extension tools reference missing defs: {sorted(used - set(pk['$defs']))}"
    assert added_defs, "extensions add their own $defs"


@pytest.mark.parametrize("name", ["scenario_alpha.json", "ground_truth.json"])
def test_fixture_copy_is_byte_identical_to_blueprint(name):
    assert sha(ROOT / "fixtures" / name) == sha(BLUEPRINT / "fixtures" / name)


def test_packaged_contract_text_is_what_runtime_reads():
    assert V.contract_text("harness.sql") == (CONTRACTS / "harness.sql").read_text()


def test_ddl_builds_and_enforces_invariants():
    c = sqlite3.connect(":memory:")
    c.executescript(V.contract_text("harness.sql"))
    c.executescript(V.contract_text("connectors.sql"))
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    for t in ["jobs", "event_log", "dag_nodes", "dag_edges", "node_reads", "waits", "checkpoints",
              "idempotency_ledger", "artifacts", "hitl_requests", "telemetry_spans", "mail_messages", "purchase_orders"]:
        assert t in tables
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("INSERT INTO jobs(job_id, client_request_id, goal_text, goal_spec) VALUES ('j1','r1','g','{}')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO jobs(job_id, client_request_id, goal_text, goal_spec) VALUES ('j2','r1','g','{}')")
    c.execute("INSERT INTO event_log(job_id,event_type,payload,dedupe_key,plan_version) VALUES ('j1','X','{}','d',0)")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO event_log(job_id,event_type,payload,dedupe_key,plan_version) VALUES ('j1','X','{}','d',0)")


def test_registry_is_61_tools_on_12_servers_and_every_ref_resolves():
    reg = V.registry()
    assert len(reg) == 12  # + mcp-gmail (E2, #36)
    assert sum(len(t) for t in reg.values()) == 61  # 48 frozen + mcp-erp list_project_parties (Wave 3, #11) + 6 mcp-gmail tools (E2, #36) + 6 mcp-erp PO lifecycle tools (E6, #40)
    defs = V.tools_schema()["$defs"]
    for server, tools in reg.items():
        for tool in tools:
            i, o = V.tool_def_names(server, tool)
            assert i in defs and o in defs, (server, tool)
            assert len(V.contract_hash(server, tool)) == 64
    assert V.contract_hash("amber-computer", "get_job_state") != V.contract_hash("amber-computer", "cancel_job")


def test_every_generated_model_inherits_amber_base():
    from amber_schemas.base import AmberBase
    for mod in (E, T):
        for name, obj in vars(mod).items():
            if isinstance(obj, type) and issubclass(obj, __import__("pydantic").BaseModel) and obj.__module__ == mod.__name__:
                if "RootModel" in [b.__name__ for b in obj.__mro__]:
                    continue
                assert issubclass(obj, AmberBase), name


def test_amber_base_drops_optional_none_but_keeps_required_nullable():
    out = T.ReplayAuditTraceOut(events=[T.Event(seq=1, event_type="JOB_CREATED", actor="system", created_at="t")],
                                next_seq=None).model_dump(mode="json", by_alias=True)
    assert out == {"events": [{"seq": 1, "event_type": "JOB_CREATED", "actor": "system", "created_at": "t"}], "next_seq": None}
    V.validate_tool_result("amber-computer", "replay_audit_trace", out)
    assert unexpected_nulls(out) == []  # next_seq is declared nullable
    env = build_envelope(server="amber-computer", tool="replay_audit_trace", tool_version="t", input_obj={}, result=out)
    assert "warnings" not in env and "error" not in env and "job_id" not in env["provenance"]
    assert unexpected_nulls(env) == []


def test_pydantic_misses_if_then_anchor_rule_but_boundary_catches_it():
    env = build_envelope(server="amber-computer", tool="list_capabilities", tool_version="t", input_obj={},
                         result={"job_templates": [], "servers": []})
    bad = E.Citation(citation_id="cit_" + "0" * 16, artifact_id="sha256:" + "0" * 64, anchor_type="PDF_SPAN",
                     quoted_text="x", verified=True)  # Pydantic accepts: no page/bbox
    with pytest.raises(V.ContractViolation):
        V.validate_boundary("amber-computer", "list_capabilities",
                            {**env, "citations": [bad.model_dump(mode="json", by_alias=True)]})


def test_boundary_rejects_wrong_result_and_enforces_error_rule():
    with pytest.raises(V.ContractViolation):
        build_envelope(server="amber-computer", tool="get_job_state", tool_version="t", input_obj={}, result={"nope": 1})
    err = build_error_envelope(server="amber-computer", tool="resolve_hitl_approval", tool_version="t", input_obj={},
                               code="STALE_NONCE", message="superseded")
    assert err["status"] == "ERROR" and err["result"] == {} and err["error"]["code"] == "STALE_NONCE"
    with pytest.raises(V.ContractViolation):
        V.validate_boundary("amber-computer", "resolve_hitl_approval", {**err, "result": {"hitl_id": "x"}})
    with pytest.raises(V.ContractViolation):
        V.validate_boundary("amber-computer", "get_job_state", err)  # provenance mismatch


def test_input_contract_and_integer_money():
    V.validate_tool_input("amber-computer", "create_procurement_job",
                          {"goal_text": "Get the switchgear ordered", "client_request_id": "req-00000001"})
    with pytest.raises(V.ContractViolation):
        V.validate_tool_input("amber-computer", "create_procurement_job", {"goal_text": "x", "client_request_id": "short"})
    with pytest.raises(V.ContractViolation):
        V.validate_tool_input("amber-computer", "create_procurement_job",
                              {"goal_text": "Get the switchgear ordered", "client_request_id": "req-00000001",
                               "goal_overrides": {"job_type": "procure_package", "objective": "o", "budget_cap_usd": 1450000.5}})


def test_unexpected_null_detector_flags_optional_nulls():
    assert unexpected_nulls({"a": {"b": None}, "next_seq": None}) == ["/a/b"]
    assert json.dumps(sorted(["next_seq", "node_id"])) and {"next_seq", "node_id"} <= set(
        __import__("amber_schemas.testing", fromlist=["x"]).nullable_property_names())
