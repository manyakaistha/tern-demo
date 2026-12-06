"""``python -m mcp_spec_compliance --port N``: standalone Streamable HTTP server (logs go to stderr, E-47)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from mcp_spec_compliance.server import build_server


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    p = argparse.ArgumentParser(prog="mcp-spec-compliance")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8713)
    p.add_argument("--transport", choices=["http", "stdio"], default="http")
    a = p.parse_args(argv)
    server = build_server()
    if a.transport == "stdio":
        asyncio.run(server.run_stdio_async())
    else:
        asyncio.run(server.run_streamable_http_async(host=a.host, port=a.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
