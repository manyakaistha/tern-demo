"""Standalone loopback mock of remote MCP connector servers (Slack and Gmail).

Used to demo and test the Connectors settings page and RemoteMCPClient without any external network calls.
Binds 127.0.0.1 only and serves Streamable HTTP MCP at ``/mcp`` gated by ``Authorization: Bearer <token>``.

Examples:
    uv run --all-packages python scripts/mock_connector_mcp.py --kind slack --port 9101 --token demo-slack-token
    uv run --all-packages python scripts/mock_connector_mcp.py --kind gmail --port 9102 --token demo-gmail-token
    uv run --all-packages python scripts/mock_connector_mcp.py --kind all --port 9101 --token demo-token
"""
from __future__ import annotations

import argparse
import json
import secrets
import signal
import sys
import threading
import time
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations


class _BearerGate:
    """ASGI middleware: require ``Authorization: Bearer <token>``, else return HTTP 401."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", ())}
        auth = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")
        if not auth.startswith("Bearer ") or not secrets.compare_digest(auth.removeprefix("Bearer "), self.token):
            body = json.dumps({"error": "Unauthorized"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _normalize_channel(channel: str) -> str:
    ch = channel.strip()
    return ch if ch.startswith("#") else f"#{ch}"


def build_slack_server() -> MCPServer:
    """Build an in-memory Slack-like MCPServer with deterministic construction-procurement data."""
    channels: dict[str, dict[str, Any]] = {
        "#alpha-dc02-procurement": {
            "topic": "DC02 electrical & switchgear procurement",
            "messages": [
                {
                    "ts": "1765000100.000100",
                    "user": "maya.chen",
                    "text": "Northwind Switchgear confirmed 480V main-tie-main lineup lead time is 14 weeks EXW.",
                },
                {
                    "ts": "1765000420.000200",
                    "user": "david.ortiz",
                    "text": "Contoso Electric submitted revision B quote at $412,500 including factory witness test.",
                },
                {
                    "ts": "1765000890.000300",
                    "user": "priya.nair",
                    "text": "Need UL 891 compliance sheet uploaded before Friday's bid leveling review.",
                },
                {
                    "ts": "1765001200.000400",
                    "user": "maya.chen",
                    "text": "PO-DC02-480V-019 is staged pending structural pad sign-off from site ops.",
                },
            ],
        },
        "#site-ops": {
            "topic": "Alpha DC02 field coordination and rigging",
            "messages": [
                {
                    "ts": "1765000250.000100",
                    "user": "leo.kim",
                    "text": "Electrical room B concrete housekeeping pads cured and passed 4000 psi break test.",
                },
                {
                    "ts": "1765000610.000200",
                    "user": "sarah.jenkins",
                    "text": "Crane pick window reserved for Tuesday 06:00-10:00 at north loading bay.",
                },
                {
                    "ts": "1765000950.000300",
                    "user": "leo.kim",
                    "text": "Conduit stub-ups verified against Rev 4 slab drawing; zero clashes reported.",
                },
            ],
        },
        "#vendor-escalations": {
            "topic": "Expediting & factory test holds",
            "messages": [
                {
                    "ts": "1765000300.000100",
                    "user": "priya.nair",
                    "text": "Awaiting breaker trip-unit coordination curve from Northwind engineering.",
                },
                {
                    "ts": "1765000740.000200",
                    "user": "david.ortiz",
                    "text": "Contoso confirmed copper busbar plating stock is allocated for Lot 7.",
                },
                {
                    "ts": "1765001100.000300",
                    "user": "sarah.jenkins",
                    "text": "Hold freight release until rigging crew confirms dock plate clearance.",
                },
            ],
        },
    }
    seq = [0]

    server = MCPServer("mock-slack-mcp", version="0.1.0")

    @server.tool(
        description="List available Slack channels with topic and message count.",
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_channels() -> dict[str, Any]:
        return {
            "channels": [
                {
                    "name": name,
                    "topic": info["topic"],
                    "message_count": len(info["messages"]),
                }
                for name, info in channels.items()
            ]
        }

    @server.tool(
        description="Read recent messages from a Slack channel.",
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def read_channel(channel: str, limit: int = 20) -> dict[str, Any]:
        ch = _normalize_channel(channel)
        if ch not in channels:
            return {"ok": False, "error": f"channel_not_found: {ch}"}
        n = max(1, min(limit, 100))
        msgs = channels[ch]["messages"][-n:]
        return {"ok": True, "channel": ch, "messages": msgs}

    @server.tool(
        description="Post a message to a Slack channel.",
        annotations=ToolAnnotations(readOnlyHint=False),
    )
    async def post_message(channel: str, text: str) -> dict[str, Any]:
        ch = _normalize_channel(channel)
        if ch not in channels:
            channels[ch] = {"topic": "Ad-hoc channel", "messages": []}
        seq[0] += 1
        ts = f"{1765002000 + seq[0]}.{seq[0]:06d}"
        channels[ch]["messages"].append({"ts": ts, "user": "tern-agent", "text": text})
        return {"ok": True, "channel": ch, "ts": ts}

    return server


# Gmail search operators this mock understands. Like Gmail, every term must match (AND); unknown operators such as
# in:, is:, label:, newer_than: are accepted and ignored so a realistic query never returns a false "nothing found".
_GMAIL_FIELDS = {"from": ("from",), "to": ("to",), "subject": ("subject",)}
_GMAIL_IGNORED = {"in", "is", "label", "category", "has", "newer_than", "older_than", "after", "before", "filename"}


def _gmail_tokens(query: str) -> list[str]:
    """Split a Gmail query into terms, keeping "quoted phrases" and field:"quoted values" whole."""
    tokens, buf, quoted = [], "", False
    for ch in query:
        if ch == '"':
            quoted = not quoted
            buf += ch
        elif ch.isspace() and not quoted:
            if buf:
                tokens.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        tokens.append(buf)
    return tokens


def _gmail_term(token: str, message: dict[str, Any]) -> bool:
    field, _, value = token.partition(":") if ":" in token and not token.startswith('"') else ("", "", token)
    field = field.lower()
    if field in _GMAIL_IGNORED:
        return True
    keys = _GMAIL_FIELDS.get(field)
    if keys is None:  # not an operator: a plain word (a colon inside a word, e.g. "10:30", is part of it)
        keys, value = ("from", "to", "subject", "snippet", "body"), token
    needle = value.strip('"').lower()
    return not needle or any(needle in str(message.get(k, "")).lower() for k in keys)


def gmail_query_matches(query: str, message: dict[str, Any]) -> bool:
    """Gmail-style match: all terms must match (case-insensitive) across from/to/subject/snippet/body.
    Supports "exact phrases", from:/to:/subject:, -exclusions and `a OR b` (OR binds the terms on either side)."""
    tokens = _gmail_tokens(query.strip())
    clauses: list[list[str]] = []
    joining = False
    for tok in tokens:
        if tok == "OR" and clauses:
            joining = True
            continue
        if joining:
            clauses[-1].append(tok)
            joining = False
        else:
            clauses.append([tok])
    for alternatives in clauses:
        hit = False
        for tok in alternatives:
            negate = tok.startswith("-") and len(tok) > 1
            matched = _gmail_term(tok[1:] if negate else tok, message)
            if matched != negate:
                hit = True
                break
        if not hit:
            return False
    return True


def build_gmail_server() -> MCPServer:
    """Build an in-memory Gmail-like MCPServer with deterministic 480V switchgear vendor emails."""
    messages: list[dict[str, str]] = [
        {
            "message_id": "msg_1001",
            "thread_id": "thr_101",
            "from": "quotes@northwindswitchgear.example",
            "to": "procurement@alphadc02.example",
            "subject": "Re: 480V Switchgear Package - Updated Quote & 14-Week Lead Time",
            "date": "2026-12-01T14:20:00Z",
            "snippet": "Attached is Rev C pricing ($398,400) for the 4000A 480V main-tie-main lineup with UL 891 listing.",
            "body": (
                "Hello Procurement Team,\n\n"
                "Attached is Rev C pricing ($398,400) for the 4000A 480V main-tie-main switchgear package "
                "with UL 891 listing. Current factory lead time is 14 weeks from drawing approval.\n\n"
                "Regards,\nNorthwind Switchgear Sales"
            ),
        },
        {
            "message_id": "msg_1002",
            "thread_id": "thr_102",
            "from": "bids@contosoelectric.example",
            "to": "procurement@alphadc02.example",
            "subject": "Contoso Electric Proposal: DC02 480V Switchgear Lineup (Rev B)",
            "date": "2026-12-02T09:45:00Z",
            "snippet": "Rev B lump sum is $412,500 including NETA acceptance testing and arc-flash relay programming.",
            "body": (
                "Hi Team,\n\n"
                "Our Rev B lump sum for the DC02 480V switchgear package is $412,500, including factory "
                "witness testing, NETA acceptance testing, and arc-flash relay programming.\n\n"
                "Best,\nContoso Electric"
            ),
        },
        {
            "message_id": "msg_1003",
            "thread_id": "thr_101",
            "from": "engineering@northwindswitchgear.example",
            "to": "procurement@alphadc02.example",
            "subject": "Northwind Switchgear Submittal: Breaker Coordination & Bus Bracing",
            "date": "2026-12-03T16:10:00Z",
            "snippet": "65kAIC short-circuit bracing certificate and trip-unit time-current curves are ready for review.",
            "body": (
                "Team,\n\n"
                "Please find the 65kAIC short-circuit bus bracing certificate and electronic trip-unit "
                "time-current coordination curves for the 480V switchgear package.\n\n"
                "Thanks,\nNorthwind Engineering"
            ),
        },
        {
            "message_id": "msg_1004",
            "thread_id": "thr_103",
            "from": "logistics@contosoelectric.example",
            "to": "procurement@alphadc02.example",
            "subject": "Freight & Rigging Dimensions for 480V Switchgear Sections",
            "date": "2026-12-04T11:30:00Z",
            "snippet": "Lineup ships in 3 split sections; heaviest shipping split is 4,850 lbs requiring flatbed tarped.",
            "body": (
                "Hello,\n\n"
                "For your site-ops rigging plan: the 480V switchgear ships in 3 split sections. "
                "Heaviest split is 4,850 lbs, 90 in H x 36 in W x 60 in D.\n\n"
                "Contoso Logistics"
            ),
        },
        {
            "message_id": "msg_1005",
            "thread_id": "thr_104",
            "from": "compliance@apexinspect.example",
            "to": "procurement@alphadc02.example",
            "subject": "Witness Test Slot Hold - 480V Switchgear Factory Inspection",
            "date": "2026-12-05T15:05:00Z",
            "snippet": "Holding January 19 witness test slot for the 480V switchgear package pending PO number.",
            "body": (
                "Hi,\n\n"
                "We are holding the January 19 factory witness test slot for the DC02 480V switchgear package. "
                "Please reply with the finalized PO number by Monday.\n\n"
                "Apex Inspection Services"
            ),
        },
    ]
    sent_messages: list[dict[str, str]] = []
    sent_seq = [0]

    server = MCPServer("mock-gmail-mcp", version="0.1.0")

    @server.tool(
        description=(
            "Search Gmail threads with Gmail search syntax: every word must appear (subject, sender or body); "
            "supports \"exact phrases\", from:, subject:, OR and -word. Newest first."
        ),
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def search_threads(query: str = "", limit: int = 10) -> dict[str, Any]:
        n = max(1, min(limit, 50))
        matched = sorted((m for m in messages if gmail_query_matches(query, m)), key=lambda m: m["date"], reverse=True)
        results = [
            {
                "message_id": m["message_id"],
                "thread_id": m["thread_id"],
                "from": m["from"],
                "subject": m["subject"],
                "date": m["date"],
                "snippet": m["snippet"],
            }
            for m in matched[:n]
        ]
        return {"threads": results, "total": len(matched)}

    @server.tool(
        description="Get the full contents of a Gmail message by message_id.",
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def get_message(message_id: str) -> dict[str, Any]:
        for m in messages:
            if m["message_id"] == message_id:
                return {"ok": True, "message": m}
        for m in sent_messages:
            if m["message_id"] == message_id:
                return {"ok": True, "message": m}
        return {"ok": False, "error": f"message_not_found: {message_id}"}

    @server.tool(
        description="Send an email message via Gmail.",
        annotations=ToolAnnotations(readOnlyHint=False),
    )
    async def send_message(to: str, subject: str, body: str) -> dict[str, Any]:
        sent_seq[0] += 1
        message_id = f"msg_sent_{sent_seq[0]:04d}"
        sent_messages.append({
            "message_id": message_id,
            "thread_id": f"thr_sent_{sent_seq[0]:04d}",
            "from": "procurement@alphadc02.example",
            "to": to,
            "subject": subject,
            "date": "2026-12-07T12:00:00Z",
            "snippet": body[:120],
            "body": body,
        })
        return {"ok": True, "message_id": message_id}

    return server


class _RunningServer:
    """Runs a single uvicorn server on 127.0.0.1 in a daemon thread."""

    def __init__(self, kind: str, port: int, token: str) -> None:
        self.kind = kind
        self.port = port
        self.token = token
        mcp_server = build_slack_server() if kind == "slack" else build_gmail_server()
        inner = mcp_server.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            host="127.0.0.1",
        )
        app = _BearerGate(inner, token)
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError(f"MOCK {self.kind} MCP failed to start on 127.0.0.1:{self.port}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"MOCK {self.kind} MCP timed out starting on 127.0.0.1:{self.port}")
            time.sleep(0.02)
        print(f"MOCK {self.kind} MCP ready: url=http://127.0.0.1:{self.port}/mcp token={self.token}", flush=True)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run loopback mock MCP connector servers (Slack / Gmail).")
    parser.add_argument("--kind", choices=("slack", "gmail", "all"), default="all", help="Which mock server to run.")
    parser.add_argument("--port", type=int, default=9101, help="Port for server (for --kind all: slack on port, gmail on port+1).")
    parser.add_argument("--token", default="demo-token", help="Expected Bearer token.")
    args = parser.parse_args(argv)

    if args.kind == "all":
        specs = [("slack", args.port, args.token), ("gmail", args.port + 1, args.token)]
    else:
        specs = [(args.kind, args.port, args.token)]

    running = [_RunningServer(kind, port, token) for kind, port, token in specs]
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        for srv in running:
            srv.start()
        while not stop_event.is_set():
            stop_event.wait(timeout=0.5)
    finally:
        for srv in running:
            srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
