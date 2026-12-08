"""Connector / Unrestricted-mode routes behind IdentityAuth: tenant-scoped allowlist, least privilege, no callback bypass."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_e1_enterprise_auth import hdr
from test_e8_workspace_api import iso  # noqa: F401  (fixture)

pytestmark = pytest.mark.anyio

W = "/api/workspace"


async def call(iso, method, path, who=None, project=None, json=None):
    headers = hdr(who[1]) if who else {}
    if project:
        headers["X-Amber-Project"] = project
    return await iso.http.request(method, path, headers=headers, json=json)


async def test_autonomy_get_for_members_put_only_for_approvers_and_admins(iso):
    i = iso.ids
    for who in (i.alice, i.amy, i.audrey, i.pm, i.root_a):
        assert (await call(iso, "GET", "/api/assistant/autonomy", who)).status_code != 403, who
    for who in (i.alice, i.audrey):  # operator / auditor cannot lift approvals
        assert (await call(iso, "PUT", "/api/assistant/autonomy", who, json={"unrestricted": False})).status_code == 403, who
    for who in (i.amy, i.pm, i.root_a):  # roles holding APPROVE_ACTION
        assert (await call(iso, "PUT", "/api/assistant/autonomy", who, json={"unrestricted": False})).status_code != 403, who
    assert (await call(iso, "PUT", "/api/assistant/autonomy", i.amy, json={"unrestricted": True})).status_code == 422  # needs acknowledge


async def test_connector_reads_allowed_and_project_filtered(iso):
    i = iso.ids
    for who in (i.alice, i.root_a):
        r = await call(iso, "GET", f"{W}/connectors", who)
        assert r.status_code == 200 and "catalog" in r.json()
    assert (await call(iso, "GET", f"{W}/mcp/tools", i.alice, "pA1")).status_code != 403
    assert (await call(iso, "GET", f"{W}/mcp/tools", i.alice, "pB1")).status_code == 404  # other tenant's project
    assert (await call(iso, "GET", f"{W}/mcp/tools", i.alice)).status_code == 404  # no project header


async def test_connection_mutations_are_admin_or_writer_scoped(iso):
    from test_e3_remote_mcp import GOOD, MockMCP
    i = iso.ids
    mock = MockMCP().start()
    try:
        created = await iso.http.post(f"{W}/mcp/connections", json={"url": mock.url, "credential": GOOD},
                                      headers={**hdr(i.root_a[1]), "X-Amber-Project": "pA1"})
        assert created.status_code == 201, created.text
        await _mutations(iso, created.json()["connection_id"])
    finally:
        mock.stop()


async def _mutations(iso, cid):
    i = iso.ids
    assert (await call(iso, "DELETE", f"{W}/mcp/connections/{cid}", i.alice)).status_code == 403
    assert (await call(iso, "DELETE", f"{W}/mcp/connections/{cid}", i.pm)).status_code == 403
    assert (await call(iso, "DELETE", f"{W}/mcp/connections/{cid}", i.bob)).status_code == 404
    # call: needs a write-capable role in the connection's project; auditors are read-only
    assert (await call(iso, "POST", f"{W}/mcp/connections/{cid}/call", i.audrey, json={"tool": "t"})).status_code == 403
    assert (await call(iso, "POST", f"{W}/mcp/connections/{cid}/call", i.bob, json={"tool": "t"})).status_code == 404
    assert (await call(iso, "POST", f"{W}/mcp/connections/{cid}/call", i.alice, json={"tool": "t"})).status_code != 403
    # oauth start is admin-only and needs a project in the caller's tenant
    start = f"{W}/connectors/notion/oauth/start"
    assert (await call(iso, "POST", start, i.alice, "pA1", {})).status_code == 403
    assert (await call(iso, "POST", start, i.root_a, "pB1", {})).status_code == 404
    assert (await call(iso, "POST", start, i.root_a, "pA1", {})).status_code != 403
    assert (await call(iso, "DELETE", f"{W}/mcp/connections/{cid}", i.root_a)).status_code == 200


async def test_unauthenticated_requests_get_401_and_callback_exemption_is_exact(iso):
    for method, path in (("GET", "/api/assistant/autonomy"), ("PUT", "/api/assistant/autonomy"), ("GET", f"{W}/connectors"),
                         ("GET", f"{W}/mcp/tools"), ("DELETE", f"{W}/mcp/connections/c-1"),
                         ("POST", f"{W}/mcp/connections/c-1/call"), ("POST", f"{W}/connectors/notion/oauth/start"),
                         ("GET", f"{W}/connectors/oauth/callback/"), ("GET", f"{W}/connectors/oauth/callback/x"),
                         ("POST", f"{W}/connectors/oauth/callback"), ("GET", f"{W}/connectors/oauth/callbackx")):
        assert (await call(iso, method, path)).status_code == 401, (method, path)
    # the exact GET callback carries no bearer: it reaches the handler (state is the credential), not a 401
    assert (await call(iso, "GET", f"{W}/connectors/oauth/callback")).status_code != 401
    # an authenticated tenant principal still cannot reach look-alike paths
    for path in (f"{W}/connectors/oauth/callback/", f"{W}/connectors/oauth/callback/x"):
        assert (await call(iso, "GET", path, iso.ids.root_a)).status_code == 403, path
