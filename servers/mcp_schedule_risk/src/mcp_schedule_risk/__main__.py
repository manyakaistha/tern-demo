"""``python -m mcp_schedule_risk serve --blob-dir blobs --port 8714`` (env: ``AMBER_BLOB_DIR``, ``AMBER_FIXTURE``). Stateless."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from mcp_schedule_risk.server import build_server


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_schedule_risk")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--blob-dir", default=None)
    s.add_argument("--fixture", default=None)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8714)
    a = p.parse_args(argv)
    asyncio.run(build_server(blob_dir=a.blob_dir, fixture=a.fixture).run_streamable_http_async(host=a.host, port=a.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
