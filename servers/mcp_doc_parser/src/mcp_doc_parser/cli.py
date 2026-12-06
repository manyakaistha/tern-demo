"""``mcp-doc-parser serve --port N`` (Streamable HTTP) or ``--transport stdio``. Logs go to stderr only."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .server import build_server


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp-doc-parser")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8711)
    p.add_argument("--transport", choices=["http", "stdio"], default="http")
    p.add_argument("--blob-dir", default=None, help="BlobStore root (default: $AMBER_BLOB_DIR or var/blobs)")
    a = p.parse_args(argv)
    server = build_server(a.blob_dir)
    if a.transport == "stdio":
        asyncio.run(server.run_stdio_async())
    else:
        asyncio.run(server.run_streamable_http_async(host=a.host, port=a.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
