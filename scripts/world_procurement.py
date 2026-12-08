"""Demo-world helpers (started servers, amberd calls, the Alpha fixtures), taken from the main repo's
test_wave2_procurement_e2e.py without its tests. The hosted demo imports these; it does not run pytest."""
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

import yaml
from amber_connectors_sdk.blobs import BlobStore
from amber_harness.outbound import PROCUREMENT_SERVERS, ContractMismatch, McpEndpoint
from amber_specialist_common.testing import ServerProc as SpecialistProc
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from world_harness import ROOT, link_or_copy, ServerProc, assert_contract_schemas, call, rows  # noqa: E402

SC = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
GT = json.loads((ROOT / "fixtures/ground_truth.json").read_text())
PROJECT = SC["project"]
RENDERED = ROOT / "fixtures/rendered"
AMBERD = "amber-computer"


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
    deadline = asyncio.get_running_loop().time() + float(os.environ.get("TERN_STATE_TIMEOUT_S", "40"))  # demo.py scrubs AMBER_* in replay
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


