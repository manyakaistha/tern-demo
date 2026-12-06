"""e2e: a REAL mcp.Client over Streamable HTTP against a subprocess of the server (ephemeral port, tmp blob dir,
deterministic extractor, no API key in the environment)."""
from __future__ import annotations

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.validate import registry
from amber_specialist_common import testing as T
from amber_specialist_common.blobio import put_json
from mcp import Client
from mcp_bid_leveler.server import SERVER

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]
SC = T.scenario()
ITEMS = SC["scope_items"]


async def test_bid_leveler_over_streamable_http(tmp_path):
    srv = T.ServerProc("mcp_bid_leveler", tmp_path).start()
    try:
        store = BlobStore(srv.blob_dir)
        async with Client(srv.url) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert set(tools) == set(registry()[SERVER]) == {"extract_quote", "level_bids", "diff_revisions"}
            for name, t in tools.items():
                assert t.input_schema == contract_input_schema(SERVER, name), name
                assert t.output_schema == contract_output_schema(SERVER, name), name
            env = {}
            for key, docs in {"A": [T.va_quote()], "B": [T.vb_email(), T.vb_pricing()], "Bb": [T.vb_email(rev="B"), T.vb_pricing(rev="B", shape="text")],
                              "C": [T.vc_scan()]}.items():
                env[key] = await T.call_checked(c, SERVER, "extract_quote", {
                    "parsed_doc_refs": [put_json(store, d) for d in docs], "vendor_id": f"V-{key[0]}",
                    "package_id": SC["project"]["package_id"], "scope_items": ITEMS})
                assert env[key]["status"] == "OK" and env[key]["telemetry"]["llm_calls"] == 0
            lv = await T.call_checked(c, SERVER, "level_bids", {
                "quote_refs": [put_json(store, env[k]) for k in ("A", "B", "C")], "allowances_ref": put_json(store, T.budget_workbook()),
                "scope_items": ITEMS, "budget_cap_usd": SC["project"]["budget_cap_usd"]})
            assert lv["result"]["ranking"][0] == "V-B" and len(lv["result"]["bid_tab"]) == 3
            df = await T.call_checked(c, SERVER, "diff_revisions", {"old_quote_ref": put_json(store, env["B"]),
                                                                    "new_quote_ref": put_json(store, env["Bb"])})
            assert df["result"]["line_item_sum_delta_usd"] == 52600
            await T.call_checked(c, SERVER, "level_bids", {"quote_refs": ["sha256:" + "2" * 64], "allowances_ref": "sha256:" + "3" * 64,
                                                           "scope_items": ITEMS}, expect_error="NOT_FOUND")
            await T.call_checked(c, SERVER, "extract_quote", {"parsed_doc_refs": [], "vendor_id": "V", "package_id": "P",
                                                             "scope_items": ITEMS}, expect_error="INVALID_INPUT")
    finally:
        srv.stop()
