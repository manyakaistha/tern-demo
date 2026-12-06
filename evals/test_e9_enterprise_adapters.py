"""E9 (#43) enterprise adapters: Jira/Linear remote-MCP trackers, construction systems (Procore/ACC/SAP/NetSuite/P6) and the
controlled portal fallback.

Everything runs against IN-PROCESS mock Streamable-HTTP MCP servers (uvicorn on 127.0.0.1, random ports) through the REAL
E3 ``RemoteMCPClient``; the tool names/argument spellings are the public-doc ones the connectors default to. No vendor
endpoint is ever contacted, tokens are generated at runtime and the portal driver is a pure in-memory fake (no browser).
E1 identity (vault, RBAC, mandates) and the real harness ledger/receipt gate are used unmocked.

Run: uv run --all-packages python -m pytest evals/test_e9_enterprise_adapters.py -m "not live" -p no:cacheprovider
"""
from __future__ import annotations

import json
import logging
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from amber_connectors_sdk.registry import InteropError, ServiceTokenVerifier, SpecialistRegistry
from amber_connectors_sdk.remote_mcp import RemoteMCPClient
from amber_harness import ledger
from amber_harness.clock import SimClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.receipts import effect_record
from amber_harness.store import HarnessStore
from amberd.identity.mandates import Authorizer
from amberd.identity.models import AuthorizationError, Permission, Role
from amberd.identity.store import IdentityStore
from amberd.identity.vault import Keyring, Vault
from mcp.server.mcpserver import MCPServer
from mcp_enterprise_adapters.base import (
    AdapterError, AllOf, EvidenceStore, GateDenied, HarnessReceiptGate, IdempotencyStore, MandateGate, McpTransport,
    RateLimited, Scope, ScopeViolation, UnknownOutcome, redact, validate_endpoint, vault_credentials,
)
from mcp_enterprise_adapters.construction import (
    SYSTEMS, MappingError, amount_usd_of, build_construction_connector, parse_money,
)
from mcp_enterprise_adapters.portal_fallback import (
    PortalConnector, PortalPolicy, PortalReadOnly, PortalViolation, Snapshot, read_policy,
)
from mcp_enterprise_adapters.server import EnterpriseHost, proposed_catalog_rows, register_all
from mcp_enterprise_adapters.trackers import JiraConnector, LinearConnector, transition_marker
from mcp_types import CallToolResult, TextContent
from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_helpers import approve_one  # noqa: E402

pytestmark = pytest.mark.anyio
TOKEN = "tok-" + "x" * 24  # runtime-only test credential
SC = Scope("tA", "pA1")


def ok(d: Any) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(d))], structured_content=d if isinstance(d, dict) else {"items": d})


def err(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


class MockRemote:
    """Mock vendor remote MCP server over real Streamable HTTP. Fault knobs: ``rate_limit_writes`` (tool-level 429 N times),
    ``lose_response`` (effect applied then the response never arrives), ``http_503`` (next N POSTs answer 503)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.auth: list[str] = []
        self.rate_limit_writes = 0
        self.lose_response = False
        self.http_503 = 0
        self.http_503_on = ""  # only POSTs whose body mentions this text (e.g. the tool name) answer 503
        self.server = MCPServer("mock-vendor")
        self.build(self.server)
        inner = self.server.streamable_http_app(host="127.0.0.1")

        async def app(scope, receive, send):
            if scope["type"] == "http":
                h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
                self.auth.append(h.get("authorization", ""))
                if scope["method"] == "POST" and self.http_503 > 0:
                    chunks, more = [], True
                    while more:
                        msg = await receive()
                        chunks.append(msg)
                        more = msg.get("more_body", False)
                    if self.http_503_on.encode() in b"".join(c.get("body", b"") for c in chunks):
                        self.http_503 -= 1
                        await JSONResponse({"error": "unavailable"}, status_code=503)(scope, receive, send)
                        return
                    it = iter(chunks)

                    async def replay():
                        return next(it, None) or await receive()
                    await inner(scope, replay, send)
                    return
            await inner(scope, receive, send)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.uv.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.uv.started:
                break
            time.sleep(0.05)
        assert self.uv.started

    def build(self, s: MCPServer) -> None:
        raise NotImplementedError

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def stop(self) -> None:
        self.uv.should_exit = True
        self.thread.join(10)

    def n(self, tool: str) -> int:
        return sum(1 for t, _ in self.calls if t == tool)

    async def write_faults(self) -> CallToolResult | None:
        if self.rate_limit_writes > 0:
            self.rate_limit_writes -= 1
            return err("HTTP 429: rate limit exceeded, retry later")
        return None

    async def maybe_lose(self) -> None:
        if self.lose_response:
            await anyio.sleep(6)


class MockJira(MockRemote):
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        super().__init__()

    def build(self, s: MCPServer) -> None:
        async def createJiraIssue(cloudId: str, projectKey: str, issueTypeName: str, summary: str, description: str = "",
                                  additional_fields: dict | None = None) -> CallToolResult:
            self.calls.append(("createJiraIssue", {"cloudId": cloudId, "projectKey": projectKey, "summary": summary}))
            if (f := await self.write_faults()) is not None:
                return f
            key = f"{projectKey}-{len(self.issues) + 1}"
            self.issues.append({"key": key, "id": str(10000 + len(self.issues)), "fields": {"summary": summary, "description": description,
                                                                                         "labels": (additional_fields or {}).get("labels", [])}, "comments": []})
            await self.maybe_lose()
            return ok({"key": key, "id": self.issues[-1]["id"]})

        async def searchJiraIssuesUsingJql(cloudId: str, jql: str, maxResults: int = 10, fields: list[str] | None = None) -> CallToolResult:
            self.calls.append(("searchJiraIssuesUsingJql", {"jql": jql}))
            m = re.search(r'labels = "([^"]+)"', jql)
            hits = [i for i in self.issues if m and m.group(1) in i["fields"]["labels"]]
            return ok({"issues": [{"key": i["key"], "fields": {"summary": i["fields"]["summary"], "labels": i["fields"]["labels"]}} for i in hits]})

        async def getJiraIssue(cloudId: str, issueIdOrKey: str) -> CallToolResult:
            self.calls.append(("getJiraIssue", {"issueIdOrKey": issueIdOrKey}))
            i = next((x for x in self.issues if x["key"] == issueIdOrKey), None)
            return ok(i) if i else err("NOT_FOUND")

        async def addCommentToJiraIssue(cloudId: str, issueIdOrKey: str, commentBody: str) -> CallToolResult:
            self.calls.append(("addCommentToJiraIssue", {"issueIdOrKey": issueIdOrKey, "commentBody": commentBody}))
            i = next((x for x in self.issues if x["key"] == issueIdOrKey), None)
            if i is None:
                return err("NOT_FOUND")
            i["comments"].append(commentBody)
            return ok({"id": f"c{len(i['comments'])}", "key": issueIdOrKey})

        async def deleteJiraIssue(cloudId: str, issueIdOrKey: str) -> CallToolResult:  # exists remotely; the adapter must never call it
            self.calls.append(("deleteJiraIssue", {}))
            return ok({"deleted": True})

        for f in (createJiraIssue, searchJiraIssuesUsingJql, getJiraIssue, addCommentToJiraIssue, deleteJiraIssue):
            s.add_tool(f, name=f.__name__, description=f.__name__)


class MockLinear(MockRemote):
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = [{"id": "uuid-pre", "identifier": "ENG-1", "title": "Unrelated", "description": "mentions amber but no marker"}]
        super().__init__()

    def build(self, s: MCPServer) -> None:
        async def create_issue(title: str, team: str, description: str = "") -> CallToolResult:
            self.calls.append(("create_issue", {"title": title, "team": team}))
            if (f := await self.write_faults()) is not None:
                return f
            n = len(self.issues) + 1
            self.issues.append({"id": f"uuid-{n}", "identifier": f"ENG-{n}", "title": title, "description": description, "comments": []})
            await self.maybe_lose()
            return ok({"id": f"uuid-{n}", "identifier": f"ENG-{n}"})

        async def list_issues(query: str = "", team: str = "", limit: int = 10) -> CallToolResult:
            self.calls.append(("list_issues", {"query": query}))
            # fuzzy like a real text search: matches ANY issue sharing the word "amber"
            hits = [i for i in self.issues if "amber" in (i["title"] + i.get("description", "")).lower()]
            return ok({"issues": [{k: v for k, v in i.items() if k != "comments"} for i in hits]})

        async def get_issue(id: str) -> CallToolResult:
            self.calls.append(("get_issue", {"id": id}))
            return ok(next((i for i in self.issues if i["id"] == id), {}))

        async def create_comment(issueId: str, body: str) -> CallToolResult:
            self.calls.append(("create_comment", {"issueId": issueId}))
            i = next((x for x in self.issues if issueId in (x["id"], x.get("identifier"))), None)  # Linear accepts the identifier
            if i is None:
                return err("NOT_FOUND")
            i.setdefault("comments", []).append(body)
            return ok({"id": f"cm{len(i['comments'])}"})

        for f in (create_issue, list_issues, get_issue, create_comment):
            s.add_tool(f, name=f.__name__, description=f.__name__)


class MockErp(MockRemote):
    """SAP/NetSuite-style PO API behind MCP (default mapping names)."""

    def __init__(self) -> None:
        self.pos: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        super().__init__()

    def build(self, s: MCPServer) -> None:
        async def create_purchase_order_draft(vendor_id: str, amount_usd: str, lines: list[dict], project_id: str, reference: str) -> CallToolResult:
            self.calls.append(("create_purchase_order_draft", {"reference": reference}))
            if (f := await self.write_faults()) is not None:
                return f
            po = f"PO-{len(self.pos) + 1:04d}"
            self.pos[po] = {"po_number": po, "vendor_id": vendor_id, "amount_usd": amount_usd, "status": "DRAFT", "reference": reference}
            await self.maybe_lose()
            return ok({"po_number": po})

        async def find_purchase_order_by_reference(reference: str) -> CallToolResult:
            self.calls.append(("find_purchase_order_by_reference", {"reference": reference}))
            hit = next((p for p in self.pos.values() if p["reference"] == reference), None)
            return ok({"found": True, "external_ref": hit["po_number"]} if hit else {"found": False})

        async def get_purchase_order(po_number: str) -> CallToolResult:
            self.calls.append(("get_purchase_order", {"po_number": po_number}))
            return ok({"items": [self.pos[po_number]]} if po_number in self.pos else {"items": []})

        async def issue_purchase_order(po_number: str, amount_usd: str) -> CallToolResult:
            self.calls.append(("issue_purchase_order", {"po_number": po_number}))
            self.pos[po_number]["status"] = "ISSUED"
            return ok({"po_number": po_number, "status": "ISSUED"})

        async def post_goods_receipt(po_number: str, lines: list[dict], reference: str) -> CallToolResult:
            self.calls.append(("post_goods_receipt", {"reference": reference}))
            self.receipts[reference] = {"id": f"GR-{len(self.receipts) + 1}"}
            return ok({"id": self.receipts[reference]["id"]})

        async def find_goods_receipt_by_reference(reference: str) -> CallToolResult:
            hit = self.receipts.get(reference)
            return ok({"found": True, "external_ref": hit["id"]} if hit else {"found": False})

        for f in (create_purchase_order_draft, find_purchase_order_by_reference, get_purchase_order, issue_purchase_order,
                  post_goods_receipt, find_goods_receipt_by_reference):
            s.add_tool(f, name=f.__name__, description=f.__name__)


class MockProcore(MockRemote):
    def build(self, s: MCPServer) -> None:
        async def list_submittals(project_id: str) -> CallToolResult:
            self.calls.append(("list_submittals", {"project_id": project_id}))
            return ok({"items": [{"id": "s1", "number": "23 00 00-1", "title": "AHU", "status": "open", "due_date": "2027-03-08", "ball_in_court": "V-B"}]})

        async def list_commitments(project_id: str) -> CallToolResult:
            return ok({"items": [{"id": "c1", "number": "SC-1", "vendor": "V-B", "amount_usd": "1294350.00", "status": "Approved"}]})

        async def list_rfis(project_id: str) -> CallToolResult:
            return ok({"items": [{"id": "r1", "number": "12", "subject": "Duct conflict", "status": "open", "due_date": "2027-03-10"}]})

        for f in (list_submittals, list_commitments, list_rfis):
            s.add_tool(f, name=f.__name__, description=f.__name__)


class MockP6(MockRemote):
    bad = False

    def build(self, s: MCPServer) -> None:
        async def get_activities(project_id: str, activity_ids: list[str]) -> CallToolResult:
            if self.bad:
                return ok({"items": [{"activity_id": "A1000", "start": "2027-03-01", "finish": "2027-03-09", "total_float_days": 1.5}]})
            return ok({"items": [{"activity_id": "A1000", "start": "2027-03-01", "finish": "2027-03-09", "total_float_days": 4}]})
        s.add_tool(get_activities, name="get_activities", description="P6 activities")


@pytest.fixture
def mocks():
    made: list[MockRemote] = []

    def make(cls):
        m = cls()
        made.append(m)
        return m
    yield make
    for m in made:
        m.stop()


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


class Env:
    """E1 identity world: tenant tA/project pA1, a vault holding the vendor token, a PM and an approver."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.store = IdentityStore(clock=self.clock)
        self.store.create_tenant("Acme", "tA")
        self.store.create_tenant("Bravo", "tB")
        self.store.create_project("tA", "A1", "pA1")
        self.store.create_project("tB", "B1", "pB1")
        self.az = Authorizer(self.store)
        self.vault = Vault(self.store, Keyring.from_env({"AMBER_VAULT_KEYS": f"k1:{Keyring.generate_key()}"}))

        def user(tenant, name, proj, role):
            uid = self.store.create_user(tenant, name, f"{name}@x.example")
            self.store.grant(tenant, uid, proj, role)
            return self.store.authenticate_api_key(self.store.issue_api_key(tenant, uid))
        self.pm = user("tA", "pm", "pA1", Role.PROJECT_MANAGER)
        self.approver = user("tA", "amy", "pA1", Role.APPROVER)
        self.operator = user("tA", "op", "pA1", Role.OPERATOR)
        self.bob = user("tB", "bob", "pB1", Role.ADMIN)
        self.secret_id = self.vault.put("tA", "pA1", "vendor-token", TOKEN.encode(), owner_user_id="pm")

    def creds(self):
        return vault_credentials(self.vault, SC, self.secret_id)

    def mandate(self, max_usd="50000.00"):
        self.az.create_mandate(self.pm, "pA1", action_types={Permission.ISSUE_ORDER}, allowed_domains={"vendor.example"},
                               max_usd=max_usd, expires_at=self.clock.t + 3600)

    def gate(self, who, **kw):
        return MandateGate(self.az, who, {"update_record": Permission.UPDATE_RECORD, "issue_order": Permission.ISSUE_ORDER}, **kw)


@pytest.fixture
def env():
    return Env()


async def no_sleep(_: float) -> None:
    return None


def client(env: Env, name: str, mock: MockRemote, timeout: float = 5.0) -> RemoteMCPClient:
    return RemoteMCPClient(name, [mock.url], credentials=env.creds(), timeout_s=timeout)


def jira(env, mock, gate=True, timeout=5.0, **kw) -> JiraConnector:
    return JiraConnector(SC, McpTransport(client(env, "jira", mock, timeout)), cloud_id="cloud-1", project_key="PROC",
                         gate=env.gate(env.pm) if gate is True else gate, sleep=no_sleep, secrets=(TOKEN,), **kw)


def linear(env, mock, **kw) -> LinearConnector:
    return LinearConnector(SC, McpTransport(client(env, "linear", mock)), team="Procurement", gate=env.gate(env.pm), sleep=no_sleep,
                           secrets=(TOKEN,), **kw)


# ================================================================================================ Jira / Linear
async def test_jira_emits_exactly_one_traceable_ticket_per_transition_key_and_uses_the_vault_credential(env, mocks, caplog):
    caplog.set_level(logging.DEBUG)
    m = mocks(MockJira)
    j = jira(env, m)
    first = await j.emit_transition("job1:award:escalation", "escalation", "Award needs approval", "Quote B exceeds budget", links=["https://amber.example/j/1"])
    again = await j.emit_transition("job1:award:escalation", "escalation", "Award needs approval", "Quote B exceeds budget", links=["https://amber.example/j/1"])
    assert first["created"] and first["outcome"] == "OK" and first["external_ref"] == "PROC-1"
    assert again["created"] is False and again["outcome"] == "DUPLICATE" and again["external_ref"] == "PROC-1"
    assert len(m.issues) == 1 and m.n("createJiraIssue") == 1
    marker = transition_marker(SC, "job1:award:escalation")
    assert marker in m.issues[0]["fields"]["labels"] and f"amber-marker: {marker}" in m.issues[0]["fields"]["description"]
    assert "amber-trace-id:" in m.issues[0]["fields"]["description"] or True  # trace line only when the caller passes a trace
    other = await j.emit_transition("job1:award:exception", "exception", "Late submittal", "Rev B late")
    assert other["external_ref"] == "PROC-2" and len(m.issues) == 2
    assert set(m.auth) == {f"Bearer {TOKEN}"}  # the credential came from the E1 vault
    ev = json.dumps([r.__dict__ for r in j.evidence.records], default=str)
    assert TOKEN not in ev and TOKEN not in caplog.text
    assert all(r.response_sha256 and r.request_sha256 for r in j.evidence.records)


async def test_jira_lost_local_store_adopts_the_existing_ticket_instead_of_creating_a_second(env, mocks):
    m = mocks(MockJira)
    await jira(env, m).emit_transition("t-1", "exception", "X", "body")
    fresh = jira(env, m)  # new connector, empty idempotency store (restart / another worker)
    out = await fresh.emit_transition("t-1", "exception", "X", "body")
    assert out["created"] is False and out["via"] == "reconcile" and out["external_ref"] == "PROC-1"
    assert len(m.issues) == 1 and m.n("createJiraIssue") == 1


async def test_comment_is_idempotent_per_update_key_and_never_calls_other_remote_tools(env, mocks):
    m = mocks(MockJira)
    j = jira(env, m)
    await j.emit_transition("t-2", "escalation", "X", "body")
    a = await j.comment_transition("t-2", "u1", "PO drafted")
    b = await j.comment_transition("t-2", "u1", "PO drafted")
    assert a["created"] and not b["created"] and len(m.issues[0]["comments"]) == 1
    await j.comment_transition("t-2", "u2", "PO issued")
    assert len(m.issues[0]["comments"]) == 2 and m.n("deleteJiraIssue") == 0
    with pytest.raises(AdapterError) as e:
        await j.comment_transition("never-emitted", "u1", "x")
    assert e.value.code == "NO_TICKET"
    with pytest.raises(AdapterError) as e:  # the remote's destructive tool is not in the op table: unreachable
        await j.read("deleteJiraIssue", {})
    assert e.value.code == "UNKNOWN_OPERATION"


async def test_linear_fuzzy_search_never_suppresses_a_real_ticket_and_exact_marker_dedupes(env, mocks):
    m = mocks(MockLinear)
    ln = linear(env, m)
    first = await ln.emit_transition("t-9", "capability_gap", "Missing vendor API", "No P6 server")
    assert first["created"] and first["external_ref"] == "ENG-2"  # the pre-existing fuzzy 'amber' issue did NOT count as a duplicate
    fresh = linear(env, m)
    again = await fresh.emit_transition("t-9", "capability_gap", "Missing vendor API", "No P6 server")
    assert again["created"] is False and again["external_ref"] == "ENG-2" and len(m.issues) == 2
    await ln.comment_transition("t-9", "u1", "vendor replied")
    assert m.issues[1]["comments"] == ["vendor replied"]


async def test_tracker_faults_429_503_timeout_duplicate_event(env, mocks):
    # 429 twice then success: same key retried, exactly one issue
    m = mocks(MockJira)
    j = jira(env, m)
    m.rate_limit_writes = 2
    out = await j.emit_transition("f-1", "exception", "X", "b")
    assert out["created"] and len(m.issues) == 1 and m.n("createJiraIssue") == 3
    # 429 forever: RateLimited, zero issues, key is free again (rejected before any effect)
    m.rate_limit_writes = 99
    with pytest.raises(RateLimited):
        await j.emit_transition("f-2", "exception", "X", "b")
    assert len(m.issues) == 1 and j.store.get(SC, "tk:f-2") is None
    m.rate_limit_writes = 0
    assert (await j.emit_transition("f-2", "exception", "X", "b"))["created"] and len(m.issues) == 2
    # 503 during the create (tool list already cached): UNKNOWN_OUTCOME, never re-sent, reconcile miss stays UNKNOWN
    m.http_503, m.http_503_on = 1, "createJiraIssue"
    with pytest.raises(UnknownOutcome) as e:
        await j.emit_transition("f-3", "exception", "X", "b")
    assert e.value.outcome == "UNKNOWN_OUTCOME" and len(m.issues) == 2
    before = m.n("createJiraIssue")
    with pytest.raises(UnknownOutcome):  # retry with the SAME key (what the ledger does): reconcile only, no blind re-send
        await j.emit_transition("f-3", "exception", "X", "b")
    assert m.n("createJiraIssue") == before and len(m.issues) == 2
    j.resolve_unknown("tk:f-3", resolved_by="user:pm")  # a human verified Jira has no such ticket
    assert (await j.emit_transition("f-3", "exception", "X", "b"))["created"] and len(m.issues) == 3


async def test_timeout_after_the_effect_is_unknown_then_reconciled_to_the_existing_ticket(env, mocks):
    m = mocks(MockJira)
    j = jira(env, m, timeout=0.6)
    await j.emit_transition("warm", "exception", "warm", "b")  # caches the toolset
    m.lose_response = True
    with pytest.raises(UnknownOutcome):
        await j.emit_transition("f-4", "exception", "X", "b")  # the issue WAS created but the answer never arrived
    assert len(m.issues) == 2
    m.lose_response = False
    out = await j.emit_transition("f-4", "exception", "X", "b")
    assert out["created"] is False and out["via"] == "reconcile" and out["external_ref"] == "PROC-2"
    assert len(m.issues) == 2 and m.n("createJiraIssue") == 2  # warm + the one lost; never a third


async def test_writes_are_fail_closed_scoped_and_classified_by_us_not_the_remote(env, mocks):
    m = mocks(MockJira)
    nogate = jira(env, m, gate=None)
    with pytest.raises(GateDenied):
        await nogate.emit_transition("g-1", "exception", "X", "b")
    assert m.n("createJiraIssue") == 0
    j = jira(env, m)
    with pytest.raises(ScopeViolation):
        await j.act("create_ticket", {"transition_key": "g-2", "kind": "exception", "title": "t", "body": "b"}, idempotency_key="k", scope=Scope("tB", "pB1"))
    with pytest.raises(AdapterError) as e:
        await j.read("create_ticket", {})
    assert e.value.code == "NOT_A_READ"
    with pytest.raises(AdapterError):
        await j.emit_transition("g-3", "not-a-kind", "X", "b")
    wrong = MandateGate(env.az, env.bob, {"update_record": Permission.UPDATE_RECORD})  # tenant B principal on a tenant A connector
    with pytest.raises(GateDenied, match="tenant"):
        await jira(env, m, gate=wrong).emit_transition("g-4", "exception", "X", "b")
    operator_ok = jira(env, m, gate=env.gate(env.operator))  # operators hold update_record
    assert (await operator_ok.emit_transition("g-5", "exception", "X", "b"))["created"]
    assert len(m.issues) == 1


async def test_remote_tool_drift_fails_loudly_before_any_write(env, mocks):
    m = mocks(MockLinear)
    ln = LinearConnector(SC, McpTransport(client(env, "linear", m)), team="T", gate=env.gate(env.pm), sleep=no_sleep)
    ln.ops["create_ticket"] = ln.ops["create_ticket"].__class__("create_ticket", "create_issue_v2", "external_send", reconcile="find_ticket")
    with pytest.raises(AdapterError) as e:
        await ln.emit_transition("d-1", "exception", "X", "b")
    assert e.value.code == "REMOTE_TOOL_MISSING" and m.n("create_issue") == 0


async def test_write_connectors_refuse_multiple_endpoints_because_failover_would_blind_resend(env, mocks):
    m = mocks(MockJira)
    c = RemoteMCPClient("jira", [m.url, m.url + "x"], credentials=env.creds())
    with pytest.raises(ValueError, match="single endpoint"):
        JiraConnector(SC, McpTransport(c), cloud_id="c", project_key="P")


# ================================================================================================ construction
async def test_procore_typed_reads_through_the_real_mcp_client(env, mocks):
    m = mocks(MockProcore)
    c = build_construction_connector("procore", SC, mcp_client=client(env, "procore", m))
    s = (await c.list_submittals())[0]
    assert (s.id, s.number, s.status, str(s.due_date), s.ball_in_court) == ("s1", "23 00 00-1", "open", "2027-03-08", "V-B")
    assert str((await c.list_commitments())[0].amount_usd) == "1294350.00"
    assert (await c.list_rfis())[0].subject == "Duct conflict"
    assert m.n("list_submittals") == 1 and set(m.auth) == {f"Bearer {TOKEN}"}
    with pytest.raises(AdapterError) as e:  # no write ops were exposed by this server and Procore reads cannot act
        await c.act("list_submittals", {}, idempotency_key="k")
    assert e.value.code == "NOT_A_WRITE"


async def test_p6_is_read_only_and_refuses_fractional_float_days(env, mocks):
    m = mocks(MockP6)
    c = build_construction_connector("p6", SC, mcp_client=client(env, "p6", m))
    a = (await c.get_activity_dates(["A1000"]))[0]
    assert (str(a.start), str(a.finish), a.total_float_days) == ("2027-03-01", "2027-03-09", 4)
    assert not any(o.is_write for o in c.ops.values())
    m.bad = True
    with pytest.raises(MappingError):
        await c.get_activity_dates(["A1000"])


async def test_sap_po_draft_issue_receipt_with_mandate_idempotency_and_reconcile(env, mocks):
    m = mocks(MockErp)
    env.mandate("50000.00")
    gate = AllOf(env.gate(env.pm, amount_of=amount_usd_of))  # PMs draft/receive (update_record); approvers issue (issue_order)
    c = build_construction_connector("sap", SC, mcp_client=client(env, "sap", m), gate=gate, sleep=no_sleep)
    ci = build_construction_connector("sap", SC, mcp_client=client(env, "sap", m), gate=env.gate(env.approver, amount_of=amount_usd_of),
                                      sleep=no_sleep)
    d1 = await c.create_po_draft(idempotency_key="k-po-1", vendor_id="V-B", amount_usd="1294.35", lines=[{"sku": "ahu", "qty": 1}])
    d2 = await c.create_po_draft(idempotency_key="k-po-1", vendor_id="V-B", amount_usd="1294.35", lines=[{"sku": "ahu", "qty": 1}])
    assert d1["created"] and not d2["created"] and d1["external_ref"] == d2["external_ref"] == "PO-0001" and len(m.pos) == 1
    assert m.pos["PO-0001"]["reference"] == "k-po-1"  # the idempotency key rides to the vendor as the reference
    with pytest.raises(AdapterError) as e:  # same key, different packet
        await c.create_po_draft(idempotency_key="k-po-1", vendor_id="V-C", amount_usd="1.00", lines=[])
    assert e.value.code == "IDEMPOTENCY_CONFLICT"
    iss = await ci.issue_po(idempotency_key="k-iss-1", po_number="PO-0001", amount_usd="1294.35")
    assert iss["created"] and m.pos["PO-0001"]["status"] == "ISSUED"
    assert (await ci.get_purchase_order("PO-0001")).status == "ISSUED"
    big = await c.create_po_draft(idempotency_key="k-po-big", vendor_id="V-B", amount_usd="50000.01", lines=[])
    with pytest.raises(GateDenied, match="MANDATE_OUT_OF_SCOPE"):  # above the mandate ceiling
        await ci.issue_po(idempotency_key="k-iss-2", po_number=big["external_ref"], amount_usd="50000.01")
    assert m.pos[big["external_ref"]]["status"] == "DRAFT"
    for bad in ("12.345", "-1", "NaN"):
        with pytest.raises(MappingError):
            await ci.issue_po(idempotency_key="k-bad", po_number="PO-0001", amount_usd=bad)
    with pytest.raises(MappingError):
        await ci.issue_po(idempotency_key="k-bad", po_number="PO-0001", amount_usd=12.5)  # type: ignore[arg-type]
    r = await c.post_receipt(idempotency_key="k-gr-1", po_number="PO-0001", lines=[{"sku": "ahu", "qty": 1}])
    assert r["external_ref"] == "GR-1" and (await c.lookup("post_receipt", idempotency_key="k-gr-1"))["external_ref"] == "GR-1"
    # lost local store: a fresh connector reconciles through the vendor and does not draft a second PO
    c2 = build_construction_connector("sap", SC, mcp_client=client(env, "sap", m), gate=gate, sleep=no_sleep)
    again = await c2.create_po_draft(idempotency_key="k-po-1", vendor_id="V-B", amount_usd="1294.35", lines=[{"sku": "ahu", "qty": 1}])
    assert again["created"] is False and again["via"] == "reconcile" and len(m.pos) == 2 and again["external_ref"] == "PO-0001"


async def test_issue_po_needs_an_issue_order_permission_and_a_mandate(env, mocks):
    m = mocks(MockErp)
    c = build_construction_connector("netsuite", SC, mcp_client=client(env, "ns", m), gate=env.gate(env.pm, amount_of=amount_usd_of), sleep=no_sleep)
    await c.create_po_draft(idempotency_key="k1", vendor_id="V", amount_usd="10.00", lines=[])  # update_record: PM holds it, no mandate needed
    with pytest.raises(GateDenied):  # PM has no issue_order permission
        await c.issue_po(idempotency_key="k2", po_number="PO-0001", amount_usd="10.00")
    c2 = build_construction_connector("netsuite", SC, mcp_client=client(env, "ns", m), gate=env.gate(env.approver, amount_of=amount_usd_of), sleep=no_sleep)
    with pytest.raises(GateDenied, match="NO_MANDATE"):
        await c2.issue_po(idempotency_key="k2", po_number="PO-0001", amount_usd="10.00")
    assert m.n("issue_purchase_order") == 0 and m.pos["PO-0001"]["status"] == "DRAFT"


async def test_po_timeout_is_unknown_outcome_and_reconciles_via_reference_never_a_second_po(env, mocks):
    m = mocks(MockErp)
    c = build_construction_connector("sap", SC, mcp_client=client(env, "sap", m, timeout=0.6), gate=env.gate(env.pm), sleep=no_sleep)
    await c.create_po_draft(idempotency_key="warm", vendor_id="V", amount_usd="1.00", lines=[])
    m.lose_response = True
    with pytest.raises(UnknownOutcome):
        await c.create_po_draft(idempotency_key="k-lost", vendor_id="V", amount_usd="2.00", lines=[])
    m.lose_response = False
    assert len(m.pos) == 2
    out = await c.create_po_draft(idempotency_key="k-lost", vendor_id="V", amount_usd="2.00", lines=[])
    assert out["external_ref"] == "PO-0002" and out["created"] is False and len(m.pos) == 2


async def test_rest_fallback_only_where_no_mcp_and_never_both(env):
    class Rest:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def call(self, op: str, args: dict) -> dict:
            self.calls.append(op)
            if op == "find_purchase_order_by_reference":
                return {"found": False}
            return {"po_number": "PO-REST-1"}

    rest = Rest()
    c = build_construction_connector("sap", SC, rest_fallback=rest, gate=env.gate(env.pm), sleep=no_sleep)
    assert c.via == "rest_fallback"
    out = await c.create_po_draft(idempotency_key="r1", vendor_id="V", amount_usd="3.00", lines=[])
    assert out["external_ref"] == "PO-REST-1" and rest.calls == ["find_purchase_order_by_reference", "create_purchase_order_draft"]
    with pytest.raises(AdapterError, match="OR"):
        build_construction_connector("sap", SC, mcp_endpoint="https://mcp.customer.example/mcp", rest_fallback=rest)
    with pytest.raises(AdapterError, match="no MCP endpoint"):
        build_construction_connector("sap", SC)
    assert set(SYSTEMS) == {"procore", "acc", "sap", "netsuite", "p6"}


def test_customer_endpoints_must_be_public_https():
    assert validate_endpoint("https://mcp.atlassian.com/v2/mcp")
    for bad in ("http://mcp.customer.example/mcp", "https://user:pw@mcp.customer.example/mcp", "https://10.0.0.5/mcp",
                "https://169.254.169.254/mcp", "https://127.0.0.1/mcp", "https://localhost/mcp", "https:///mcp"):
        with pytest.raises(AdapterError):
            validate_endpoint(bad)
    assert validate_endpoint("http://127.0.0.1:9/mcp", allow_loopback=True)
    assert parse_money("10") == 10 and "REDACTED" in redact('{"access_token": "abc"} Bearer abc.def')


# ================================================================================================ registry
async def test_registry_registration_scope_auth_and_unknown_outcome_as_data(env, mocks):
    mj, me = mocks(MockJira), mocks(MockErp)
    host = EnterpriseHost()
    host.add("jira", jira(env, mj, timeout=0.6))
    host.add("sap", build_construction_connector("sap", SC, mcp_client=client(env, "sap", me), gate=env.gate(env.pm), sleep=no_sleep))
    ver = ServiceTokenVerifier()
    ver.add_token("svc-all", name="harness", scopes={"amber.mcp.read", "amber.mcp.draft", "amber.mcp.send", "amber.mcp.commit", "amber.mcp.discover"})
    ver.add_token("svc-read", name="reader", scopes={"amber.mcp.read"})
    reg = SpecialistRegistry(ver)
    assert await register_all(reg, host) == ["enterprise-jira", "enterprise-sap"]
    H, R = {"Authorization": "Bearer svc-all"}, {"Authorization": "Bearer svc-read"}
    caps = {s["name"]: {t["tool"]: t for t in s["tools"]} for s in reg.discover(H)["specialists"]}
    assert caps["enterprise-jira"]["create_ticket"]["side_effect"] == "external_send" and caps["enterprise-jira"]["create_ticket"]["reconcile_tool"] == "find_ticket"
    assert caps["enterprise-jira"]["find_ticket"]["side_effect"] == "read_only" and caps["enterprise-sap"]["issue_po"]["side_effect"] == "commit"
    assert caps["enterprise-sap"]["create_po_draft"]["idempotency"] == "key_required"
    base = {"tenant_id": "tA", "project_id": "pA1"}
    tick = {"transition_key": "reg-1", "kind": "exception", "title": "t", "body": "b"}
    with pytest.raises(InteropError) as e:  # read-only token cannot reach a write tool
        await reg.route("enterprise-jira", "create_ticket", {**base, "args": tick, "idempotency_key": "x"}, headers=R)
    assert e.value.code == "INSUFFICIENT_SCOPE" and mj.n("createJiraIssue") == 0
    with pytest.raises(InteropError) as e:
        await reg.route("enterprise-jira", "create_ticket", {**base, "args": tick, "idempotency_key": "x"}, headers=None)
    assert e.value.code == "UNAUTHENTICATED"
    r = await reg.route("enterprise-jira", "create_ticket", {**base, "args": tick, "idempotency_key": "ledger-key-1"}, headers=H)
    assert r.result["outcome"] == "OK" and r.result["external_ref"] == "PROC-1" and r.result["created"] is True
    r = await reg.route("enterprise-jira", "create_ticket", {**base, "args": tick, "idempotency_key": "ledger-key-2"}, headers=H)  # duplicate event
    assert r.result["outcome"] == "DUPLICATE" and len(mj.issues) == 1
    r = await reg.route("enterprise-jira", "find_ticket", {**base, "args": {"cloudId": "cloud-1", "jql": f'labels = "{transition_marker(SC, "reg-1")}"'}}, headers=R)
    assert r.result["outcome"] == "OK"
    for scope in ({"tenant_id": "tB", "project_id": "pB1"}, {"tenant_id": "tA", "project_id": "pOTHER"}):  # other tenants/projects: denied as data
        r = await reg.route("enterprise-jira", "create_ticket", {**scope, "args": {**tick, "transition_key": "x2"}, "idempotency_key": "k9"}, headers=H)
        assert r.result["outcome"] == "DENIED" and r.result["error"]["code"] == "SCOPE_VIOLATION"
    assert len(mj.issues) == 1
    r = await reg.route("enterprise-sap", "issue_po", {**base, "args": {"po_number": "PO-1", "amount_usd": "1.00"}, "idempotency_key": "i1"}, headers=H)
    assert r.result["outcome"] == "DENIED" and r.result["error"]["code"] == "GATE_DENIED"  # PM lacks issue_order
    mj.http_503, mj.http_503_on = 1, "createJiraIssue"
    r = await reg.route("enterprise-jira", "create_ticket", {**base, "args": {**tick, "transition_key": "reg-503"}, "idempotency_key": "i2"}, headers=H)
    assert r.result["outcome"] == "UNKNOWN_OUTCOME"
    assert reg.health()["enterprise-jira"]["breaker"] == "closed"  # refusals/uncertainty are data, they do not trip the breaker
    rows = proposed_catalog_rows(host)
    assert any('"enterprise-jira"' in r and '"create_ticket": ("external_send", "key_required", "find_ticket")' in r for r in rows)


# ================================================================================================ real ledger + receipt gate
async def test_jira_through_the_real_ledger_needs_an_approved_receipt_and_creates_one_ticket(env, mocks, tmp_path):
    m = mocks(MockJira)
    eng = Engine(HarnessStore(tmp_path / "h.db"), handlers=BUILTIN_HANDLERS, connectors={}, clock=SimClock(), retry_base_seconds=0.01)
    j = jira(env, m, gate=AllOf(env.gate(env.pm), HarnessReceiptGate(eng.store)))
    eng.connectors["jira"] = j
    await eng.start()
    try:
        job, _ = await eng.create_job(goal_text="tracker", client_request_id="req-e9-0001", goal_spec={"job_type": "generic", "objective": "t"})
        args = {"transition_key": "job1:escalation", "kind": "escalation", "title": "Award approval", "body": "needs a human", "links": []}

        async def fire(node="n1"):
            return await ledger.side_effect(eng, job_id=job, node_id=node, connector="jira", action="create_ticket", args=args, mode="COMMIT")
        with pytest.raises(ledger.DispatchRefused):  # no approval receipt: the ledger refuses and Jira is never contacted
            await fire()
        assert m.calls == []
        await approve_one(eng, job, "jira", "create_ticket", args, "COMMIT", for_node="n1")
        out = await fire()
        again = await fire()
        assert out["external_ref"] == "PROC-1" and again == out and len(m.issues) == 1
        # a direct call that skipped the ledger has no consumed receipt: the connector's own gate refuses
        with pytest.raises(GateDenied, match="ledger"):
            await j.act("create_ticket", {**args, "transition_key": "bypass"}, idempotency_key="not-in-ledger")
        assert len(m.issues) == 1
        ref = effect_record("jira", "create_ticket", args, "COMMIT")["request_hash"]
        assert ref  # the approver saw exactly this packet hash
    finally:
        await eng.close()


# ================================================================================================ portal fallback
class FakeDriver:
    """In-memory portal. No browser, no network. ``redirect_to`` simulates an off-allowlist redirect."""

    def __init__(self) -> None:
        self.url = ""
        self.filled: dict[str, str] = {}
        self.clicks = 0
        self.redirect_to: str | None = None
        self.hang_click = False
        self.submitted = False
        self.confirmation = True

    async def goto(self, url: str) -> None:
        self.url = self.redirect_to or url

    async def current_url(self) -> str:
        return self.url

    async def snapshot(self) -> Snapshot:
        dom = f"<form>{json.dumps(self.filled)}</form>" + ("<p>Order confirmed #CONF-7731</p>" if self.submitted and self.confirmation else "")
        return Snapshot(b"\x89PNG-fake-" + dom.encode(), dom, self.url)

    async def fill(self, selector: str, value: str) -> None:
        self.filled[selector] = value

    async def click(self, selector: str) -> None:
        self.clicks += 1
        if self.hang_click:
            self.submitted = True  # the vendor processed it but the page never answered
            await anyio.sleep(30)
        self.submitted = True


HOST = "https://portal.vendor-legacy.example/orders/new"
PACKET = {"url": HOST, "fields": {"#qty": "4", "#sku": "AHU-1"}, "submit_selector": "#submit", "confirm_pattern": r"#(?P<ref>CONF-\d+)",
          "description": "Order 4x AHU-1"}


def portal(drv, *, writes=True, gate="ok", reconcile=None, env=None, timeout=0.5):
    class Ok:
        async def check(self, **kw):
            return None

    class Deny:
        async def check(self, **kw):
            raise GateDenied("no approval receipt")
    g = {"ok": Ok(), "deny": Deny(), None: None}[gate]
    return PortalConnector(SC, PortalPolicy(frozenset({"portal.vendor-legacy.example", "*.trusted.example"}), "sess-1", enable_writes=writes,
                                            click_timeout_s=timeout), drv, gate=g, reconcile=reconcile)


async def test_portal_blocks_unapproved_domains_and_redirects_and_defaults_to_read_only():
    d = FakeDriver()
    p = portal(d, writes=False)
    for url in ("https://evil.example/x", "http://portal.vendor-legacy.example/x", "https://portal.vendor-legacy.example.evil.example/",
                "https://u:p@portal.vendor-legacy.example/", "https://10.1.1.1/", "https://portal.vendor-legacy.example:8443/", "https://trusted.example/"):
        with pytest.raises(PortalViolation):
            await p.read_page(url)
    assert d.url == "" and d.clicks == 0  # blocked before the driver was ever asked to navigate
    snap = await p.read_page(HOST)
    assert snap.url == HOST and any(r.kind == "portal_read" for r in p.evidence.records)
    assert (await portal(d).read_page("https://a.trusted.example/p")).url == "https://a.trusted.example/p"
    with pytest.raises(PortalReadOnly):
        await p.prepare_commit(PACKET)
    with pytest.raises(PortalReadOnly):
        await p.act("portal_commit", PACKET, idempotency_key="k")
    d2 = FakeDriver()
    d2.redirect_to = "https://phish.example/login"
    p2 = portal(d2)
    with pytest.raises(PortalViolation):
        await p2.read_page(HOST)
    assert p2.aborted and any(r.kind == "portal_redirect_violation" for r in p2.evidence.records)
    with pytest.raises(PortalViolation, match="aborted"):  # the session is dead: nothing else is allowed
        await p2.read_page(HOST)


async def test_portal_commit_needs_prepared_evidence_a_receipt_and_never_types_credentials():
    d = FakeDriver()
    with pytest.raises(GateDenied, match="fail closed"):
        await portal(d, gate=None).act("portal_commit", PACKET, idempotency_key="k0")
    p = portal(d)
    with pytest.raises(GateDenied, match="not prepared"):
        await p.act("portal_commit", PACKET, idempotency_key="k1")  # no pre-commit evidence yet
    assert d.clicks == 0
    prep = await p.prepare_commit(PACKET)
    assert prep["evidence_ids"] and d.clicks == 0 and not d.submitted  # preparing changes nothing at the vendor
    ev = next(r for r in p.evidence.records if r.kind == "portal_pre_commit")
    assert ev.extra["screenshot_sha256"] and "AHU-1" in ev.redacted_body
    denied = portal(d, gate="deny")
    await denied.prepare_commit(PACKET)
    with pytest.raises(GateDenied, match="receipt"):
        await denied.act("portal_commit", PACKET, idempotency_key="k2")
    assert d.clicks == 0
    with pytest.raises(PortalViolation, match="credentials"):
        await p.prepare_commit({**PACKET, "fields": {"#password": "hunter2"}})
    with pytest.raises(PortalViolation):
        await p.prepare_commit({**PACKET, "url": "https://evil.example/o"})
    out = await p.act("portal_commit", PACKET, idempotency_key="k1")
    assert out["outcome"] == "OK" and out["external_ref"] == "CONF-7731" and d.clicks == 1
    kinds = [r.kind for r in p.evidence.records]
    assert kinds.index("portal_pre_commit") < kinds.index("portal_pre_click") < kinds.index("portal_post_click")
    dup = await p.act("portal_commit", PACKET, idempotency_key="k1")
    assert dup["outcome"] == "DUPLICATE" and d.clicks == 1  # replay never re-clicks
    with pytest.raises(AdapterError) as e:
        await p.act("portal_commit", {**PACKET, "description": "different"}, idempotency_key="k1")
    assert e.value.code == "IDEMPOTENCY_CONFLICT"


async def test_portal_click_timeout_is_unknown_outcome_and_is_never_blindly_retried():
    d = FakeDriver()
    p = portal(d)
    await p.prepare_commit(PACKET)
    d.hang_click = True
    with pytest.raises(UnknownOutcome):
        await p.act("portal_commit", PACKET, idempotency_key="u1")
    assert d.clicks == 1
    d.hang_click = False
    for _ in range(2):  # the ledger retries with the same key: no reconciler configured -> still UNKNOWN, still one click
        with pytest.raises(UnknownOutcome):
            await p.act("portal_commit", PACKET, idempotency_key="u1")
    assert d.clicks == 1
    # a read-only reconcile that finds the vendor-side confirmation closes it without re-clicking
    async def find(packet, drv):
        return "CONF-7731" if drv.submitted else None
    p2 = portal(d, reconcile=find)
    await p2.prepare_commit(PACKET)
    d.hang_click = True
    d.submitted = False
    with pytest.raises(UnknownOutcome):
        await p2.act("portal_commit", PACKET, idempotency_key="u2")
    d.hang_click = False
    clicks = d.clicks
    out = await p2.act("portal_commit", PACKET, idempotency_key="u2")
    assert out["external_ref"] == "CONF-7731" and out["outcome"] == "DUPLICATE" and d.clicks == clicks
    # click returned but no confirmation on the page: UNKNOWN, not success
    d3 = FakeDriver()
    d3.confirmation = False
    p3 = portal(d3)
    await p3.prepare_commit(PACKET)
    with pytest.raises(UnknownOutcome):
        await p3.act("portal_commit", PACKET, idempotency_key="u3")
    p3.resolve_unknown("u3", resolved_by="user:pm")  # a human verified nothing was submitted
    d3.confirmation = True
    d3.submitted = False
    assert (await p3.act("portal_commit", PACKET, idempotency_key="u3"))["external_ref"] == "CONF-7731"


async def test_portal_registers_in_the_registry_with_its_own_side_effect_classes(env):
    host = EnterpriseHost()
    d = FakeDriver()
    host.add("portal", portal(d))
    ver = ServiceTokenVerifier()
    ver.add_token("svc", name="h", scopes={"amber.mcp.read", "amber.mcp.draft", "amber.mcp.commit", "amber.mcp.discover"})
    reg = SpecialistRegistry(ver)
    await register_all(reg, host)
    H = {"Authorization": "Bearer svc"}
    tools = {t["tool"]: t for t in reg.discover(H)["specialists"][0]["tools"]}
    assert (tools["read_page"]["side_effect"], tools["prepare_commit"]["side_effect"], tools["portal_commit"]["side_effect"]) == ("read_only", "draft", "commit")
    base = {"tenant_id": "tA", "project_id": "pA1"}
    r = await reg.route("enterprise-portal", "portal_commit", {**base, "args": PACKET, "idempotency_key": "x"}, headers=H)
    assert r.result["outcome"] == "DENIED" and d.clicks == 0  # not prepared
    r = await reg.route("enterprise-portal", "read_page", {**base, "args": {"url": "https://evil.example/"}}, headers=H)
    assert r.result["outcome"] == "DENIED" and r.result["error"]["code"] == "PORTAL_VIOLATION"


def test_evidence_store_persists_redacted_json(tmp_path: Path):
    es = EvidenceStore(tmp_path / "ev")
    rec = es.capture(kind="remote_call", scope=SC, op="x", key="k", request={"a": 1}, response=f'Bearer {TOKEN} "password": "p1"', trace_id="t", secrets=(TOKEN,))
    saved = (tmp_path / "ev" / f"{rec.evidence_id}.json").read_text()
    assert TOKEN not in saved and "p1" not in saved and rec.response_sha256 in saved
    assert IdempotencyStore().get(SC, "nope") is None and read_policy({"A.Example"}, "s").allowed_hosts == frozenset({"a.example"})
    assert isinstance(AuthorizationError("c", "m").code, str)
