#!/usr/bin/env python
"""Talk to a running Tern the way Amber does: over MCP, with a bearer token.

Start the demo with a token you know, then call it from another terminal:

    uv run --all-packages python scripts/demo.py --fresh --token demo-token
    uv run --all-packages python scripts/amber_client.py --token demo-token
    uv run --all-packages python scripts/amber_client.py --token demo-token --job <job_id> --report award_packet

With no --job it lists the server's capabilities and every job (job ids come from the REST list at /api/jobs).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.request

REPORTS = ("bid_tab", "compliance_matrix", "risk_register", "award_packet", "status_report")


def rest_jobs(base: str, token: str) -> list[dict]:
    req = urllib.request.Request(f"{base}/api/jobs", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        body = json.load(r)
    return body.get("jobs", body) if isinstance(body, dict) else body


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8700", help="amberd base URL (default %(default)s)")
    ap.add_argument("--token", default=os.environ.get("AMBER_TOKEN", ""), help="bearer token (default $AMBER_TOKEN)")
    ap.add_argument("--job", help="job id: print get_job_state for it")
    ap.add_argument("--report", choices=REPORTS, help="with --job: also print get_verified_report of this kind")
    args = ap.parse_args()
    if not args.token:
        ap.error("pass --token (start the demo with --token so you know it) or set AMBER_TOKEN")

    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {args.token}", "amber-mcp-protocol": "amber.mcp.v1"}

    async def call(c: Client, tool: str, payload: dict) -> dict:
        r = await c.call_tool(tool, payload, read_timeout_seconds=30)
        out = r.structured_content or {}
        if out.get("error"):
            raise SystemExit(f"{tool} failed: {json.dumps(out['error'])}")
        return out.get("result", out)

    async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
        async with Client(streamable_http_client(args.url.rstrip("/") + "/mcp", http_client=http)) as c:
            tools = sorted(t.name for t in (await c.list_tools()).tools)
            print(f"amber-computer MCP at {args.url}/mcp: {len(tools)} tools")
            print("  " + ", ".join(tools))
            if not args.job:
                caps = await call(c, "list_capabilities", {})
                print("job templates: " + ", ".join(j["job_type"] for j in caps.get("job_templates", [])))
                print(f"servers pinned: {len(caps.get('servers', []))}")
                for j in rest_jobs(args.url.rstrip("/"), args.token):
                    print(f"job {j.get('job_id')}  {j.get('status', ''):<14} {j.get('goal_text', '')}")
                return 0
            state = await call(c, "get_job_state", {"job_id": args.job, "include": ["hitl", "economics"]})
            print(json.dumps(state, indent=2, default=str))
            if args.report:
                rep = await call(c, "get_verified_report", {"job_id": args.job, "report_kind": args.report})
                print(json.dumps(rep, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
