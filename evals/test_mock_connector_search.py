"""The stand-in Gmail MCP server (scripts/mock_connector_mcp.py) searches like Gmail does.

Regression: it used to match the whole query as one substring, so the assistant's natural query
"switchgear quote" found nothing although the inbox holds a "480V Switchgear Package - Updated Quote" email.
Real Gmail ANDs the words; the demo server must too, or the agent looks broken when it is not.
"""
from __future__ import annotations

import importlib.util
import json
import socket
from pathlib import Path

import pytest
from amber_connectors_sdk.remote_mcp import RemoteMCPClient

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mock_connector_mcp", ROOT / "scripts" / "mock_connector_mcp.py")
mock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mock)

EMAIL = {
    "from": "quotes@northwindswitchgear.example",
    "subject": "Re: 480V Switchgear Package - Updated Quote & 14-Week Lead Time",
    "snippet": "Attached is Rev C pricing ($398,400).",
    "body": "Current factory lead time is 14 weeks from drawing approval.",
}


@pytest.mark.parametrize(("query", "expected"), [
    ("switchgear quote", True),            # words anywhere, not one substring (the regression)
    ("SWITCHGEAR Quote", True),            # case-insensitive
    ('"switchgear quote"', False),         # a quoted phrase must appear as written
    ('"updated quote"', True),
    ("from:northwind quote", True),
    ("from:contoso quote", False),
    ('subject:"lead time"', True),
    ("drawing approval", True),            # body is searched
    ("switchgear -northwind", False),      # exclusion
    ("contoso OR northwind", True),
    ("contoso OR apex", False),
    ("in:inbox newer_than:7d switchgear", True),  # unknown operators never cause a false "nothing found"
    ("10:30", False),                      # a colon inside a word is not an operator
    ("", True),
])
def test_gmail_query_semantics(query, expected):
    assert mock.gmail_query_matches(query, EMAIL) is expected


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def gmail():
    srv = mock._RunningServer("gmail", _free_port(), "t0ken")
    srv.start()
    yield f"http://127.0.0.1:{srv.port}/mcp"
    srv.stop()


async def _search(url: str, query: str) -> dict:
    async def token():
        return "t0ken"
    client = RemoteMCPClient("test", [url], credentials=token, timeout_s=10)
    result = await client.call_tool("search_threads", {"query": query})
    return result.structured or json.loads(result.text)


@pytest.mark.anyio
async def test_the_served_tool_finds_the_quote_email_over_mcp_newest_first(gmail):
    found = await _search(gmail, "switchgear quote")
    assert [t["message_id"] for t in found["threads"]] == ["msg_1001"]
    everything = await _search(gmail, "480V switchgear")
    dates = [t["date"] for t in everything["threads"]]
    assert len(dates) >= 3 and dates == sorted(dates, reverse=True)
    assert (await _search(gmail, "from:contoso"))["total"] == 2
    assert (await _search(gmail, "nonexistent-word"))["total"] == 0
