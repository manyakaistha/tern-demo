"""``python -m mcp_erp serve --db erp.db --blob-dir blobs --port 8722`` | ``python -m mcp_erp seed --db erp.db``.

Env fallbacks: ``AMBER_ERP_DB``, ``AMBER_BLOB_DIR``, ``AMBER_FIXTURE``. ``serve`` seeds an EMPTY db and never reseeds an
existing one (a restart keeps every PO). Logs go to stderr only (stdout belongs to stdio transports).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_erp.seed import seed_database
from mcp_erp.server import build_server
from mcp_erp.store import ErpStore


async def _serve(a: argparse.Namespace) -> None:
    seed_database(a.db, a.fixture)
    store = ErpStore(a.db, blob_dir=a.blob_dir)
    try:
        await build_server(store, enable_lifecycle=a.enable_lifecycle).run_streamable_http_async(host=a.host, port=a.port)
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_erp")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "seed"):
        s = sub.add_parser(name)
        s.add_argument("--db", default=os.environ.get("AMBER_ERP_DB", "var/erp.db"))
        s.add_argument("--fixture", default=None)
        if name == "serve":
            s.add_argument("--blob-dir", default=None)
            s.add_argument("--host", default="127.0.0.1")
            s.add_argument("--port", type=int, default=8722)
            s.add_argument("--enable-lifecycle", action="store_true",
                           help="register the E6 PO lifecycle tools (engine-facing endpoint only; needs the tool contract)")
    a = p.parse_args(argv)
    if a.cmd == "seed":
        sys.stderr.write(f"seeded={seed_database(a.db, a.fixture)}\n")
        return 0
    asyncio.run(_serve(a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
