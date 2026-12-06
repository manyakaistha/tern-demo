"""Smoke test of the inbound MCP contract on the real SDK (mcp==2.3.0, MCPServer).

Proves the whole contract chain end to end:
  schemas/*.json --datamodel-codegen--> Pydantic models --MCPServer--> outputSchema + structuredContent
  --jsonschema--> validates against envelope.schema.json AND tools.schema.json (*_out of the tool)
Plus:
- create_procurement_job is idempotent on client_request_id (same job_id, created=False)
- state lives in SQLite created from schemas/harness.sql, not in the MCP session
- tools are async: MCPServer runs SYNC tools via anyio.to_thread, and a sqlite3 connection
  is bound to its creating thread ("objects created in a thread can only be used in that same thread")
- generated Pydantic models do NOT enforce the envelope's if/then citation rules, so the
  boundary validator (jsonschema) is mandatory; asserted below.
Seed of apps/amberd inbound server. Run: python tools/smoke_inbound_mcp.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from mcp import Client
from mcp.server import MCPServer

ROOT = Path(__file__).resolve().parents[1]
GEN = Path(tempfile.mkdtemp(prefix="amber_gen_"))
# packages/amber_schemas/base.py in the product. MCPServer serializes tool results with
# model_dump(mode="json", by_alias=True) and NO exclude_none, so unset optional fields would
# reach the client as nulls that the JSON Schema forbids. The base class drops them.
(GEN / "amber_base.py").write_text(
    "from pydantic import BaseModel, model_serializer\n"
    "class AmberBase(BaseModel):\n"
    "    @model_serializer(mode='wrap')\n"
    "    def _drop_none(self, handler):\n"
    "        data = handler(self)\n"
    "        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data\n")
for name in ("envelope", "tools"):
    subprocess.run([sys.executable, "-m", "datamodel_code_generator", "--input", str(ROOT / f"schemas/{name}.schema.json"),
                    "--input-file-type", "jsonschema", "--output-model-type", "pydantic_v2.BaseModel",
                    "--base-class", "amber_base.AmberBase",
                    "--output", str(GEN / f"{name}_models.py")], check=True, capture_output=True)
sys.path.insert(0, str(GEN))
import envelope_models as E  # noqa: E402
import tools_models as T  # noqa: E402

ENV_SCHEMA = json.loads((ROOT / "schemas/envelope.schema.json").read_text())
TOOLS_SCHEMA = json.loads((ROOT / "schemas/tools.schema.json").read_text())


def result_validator(defname: str) -> Draft202012Validator:
    return Draft202012Validator({"$schema": TOOLS_SCHEMA["$schema"], "$defs": TOOLS_SCHEMA["$defs"], "$ref": f"#/$defs/{defname}"})


DB = GEN / "harness.db"
con = sqlite3.connect(DB, isolation_level=None)
con.executescript((ROOT / "schemas/harness.sql").read_text())

server = MCPServer(name="amber-computer", version="0.1.0",
                   instructions="Long-horizon construction procurement jobs. Create a job, then poll get_job_state; resolve HITL tickets with resolve_hitl_approval.")


def envelope(tool: str, result_model, t0: float, fingerprint_src: str) -> E.AmberEnvelope:
    return E.AmberEnvelope(
        schema_version="amber.envelope/1.0", status="OK",
        result=result_model.model_dump(mode="json", exclude_none=True),
        citations=[],
        confidence=E.Confidence(score=1.0, band="HIGH", method="deterministic", components=E.Components(arithmetic=1.0)),
        hitl=E.HitlTrigger(required=False),
        telemetry=E.CostTelemetry(latency_ms=int((time.perf_counter() - t0) * 1000), llm_calls=0, input_tokens=0, output_tokens=0, cost_usd=0.0),
        provenance=E.Provenance(server="amber-computer", tool=tool, tool_version="0.1.0",
                                input_fingerprint=hashlib.sha256(fingerprint_src.encode()).hexdigest()),
    )


def _ulid() -> str:  # stand-in; product uses python-ulid
    return uuid.uuid4().hex[:26].upper()


@server.tool()
async def create_procurement_job(goal_text: str, client_request_id: str) -> E.AmberEnvelope:
    """Create (or return the existing) long-running procurement job. Idempotent on client_request_id."""
    t0 = time.perf_counter()
    goal = {"job_type": "procure_package", "objective": goal_text}
    row = con.execute("SELECT job_id, status FROM jobs WHERE tenant_id='default' AND client_request_id=?", (client_request_id,)).fetchone()
    if row:
        out = T.CreateProcurementJobOut(job_id=row[0], created=False, status=row[1], goal_spec=goal, state_uri=f"amber://jobs/{row[0]}")
    else:
        job_id = "job_" + _ulid()
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO jobs(job_id, client_request_id, goal_text, goal_spec) VALUES (?,?,?,?)",
                    (job_id, client_request_id, goal_text, json.dumps(goal)))
        con.execute("INSERT INTO event_log(job_id,event_type,payload,dedupe_key,plan_version) VALUES (?,?,?,?,0)",
                    (job_id, "JOB_CREATED", json.dumps({"goal_text": goal_text}), f"create:{client_request_id}"))
        con.execute("COMMIT")
        out = T.CreateProcurementJobOut(job_id=job_id, created=True, status="PLANNING", goal_spec=goal, state_uri=f"amber://jobs/{job_id}")
    return envelope("create_procurement_job", out, t0, client_request_id)


@server.tool()
async def get_job_state(job_id: str) -> E.AmberEnvelope:
    """Folded job state (status, plan version, open HITL tickets)."""
    t0 = time.perf_counter()
    j = con.execute("SELECT status, plan_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    seq = con.execute("SELECT COALESCE(MAX(seq),0) FROM event_log WHERE job_id=?", (job_id,)).fetchone()[0]
    out = T.GetJobStateOut(job_id=job_id, status=j[0], plan_version=j[1], node_counts={}, open_hitl=[], last_event_seq=seq)
    return envelope("get_job_state", out, t0, job_id)


async def main() -> int:
    env_v = Draft202012Validator(ENV_SCHEMA)
    async with Client(server) as client:
        tools = await client.list_tools()
        by_name = {t.name: t for t in tools.tools}
        assert {"create_procurement_job", "get_job_state"} <= set(by_name), by_name.keys()
        osch = by_name["create_procurement_job"].output_schema
        assert osch and {"citations", "confidence", "hitl", "telemetry", "provenance"} <= set(osch.get("properties", {})), osch
        args = {"goal_text": "Get the 480V switchgear package for Project Alpha ordered by 2027-03-15", "client_request_id": "req-0001-alpha"}
        r1 = await client.call_tool("create_procurement_job", args, read_timeout_seconds=30)
        r2 = await client.call_tool("create_procurement_job", args, read_timeout_seconds=30)
        assert not r1.is_error and not r2.is_error, (r1.content, r2.content)
        s1, s2 = r1.structured_content, r2.structured_content
        for s in (s1, s2):
            env_v.validate(s)                                      # universal envelope contract
            result_validator("create_procurement_job_out").validate(s["result"])  # tool-specific result contract
        assert s1["result"]["created"] is True and s2["result"]["created"] is False
        assert s1["result"]["job_id"] == s2["result"]["job_id"]
        st = await client.call_tool("get_job_state", {"job_id": s1["result"]["job_id"]})
        env_v.validate(st.structured_content)
        result_validator("get_job_state_out").validate(st.structured_content["result"])
        assert st.structured_content["result"]["last_event_seq"] >= 1
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    # Generated Pydantic accepts a PDF_SPAN citation without bbox; the jsonschema boundary must reject it.
    bad = E.Citation(citation_id="cit_" + "0" * 16, artifact_id="sha256:" + "0" * 64, anchor_type="PDF_SPAN", quoted_text="x", verified=True)
    try:
        env_v.validate({**s1, "citations": [bad.model_dump(mode="json", exclude_none=True)]})
        raise AssertionError("boundary validator accepted PDF_SPAN without page/bbox")
    except ValidationError:
        pass
    print("PASS inbound MCP smoke:", json.dumps({
        "tools": sorted(by_name), "job_id": s1["result"]["job_id"], "second_created": s2["result"]["created"],
        "envelope_valid": True, "result_valid": ["create_procurement_job_out", "get_job_state_out"],
        "codegen_models": ["AmberEnvelope", "CreateProcurementJobOut", "GetJobStateOut"],
        "pydantic_misses_if_then_rule_jsonschema_catches_it": True}))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
