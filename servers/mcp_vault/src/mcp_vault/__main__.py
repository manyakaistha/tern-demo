"""``python -m mcp_vault serve --db vault.db --blob-dir blobs --port 8723`` (env: ``AMBER_VAULT_DB``, ``AMBER_BLOB_DIR``)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_vault.seed import seed_database
from mcp_vault.server import build_server
from mcp_vault.store import VaultStore


async def _serve(a: argparse.Namespace) -> None:
    seed_database(a.db)
    store = VaultStore(a.db, blob_dir=a.blob_dir)
    try:
        await build_server(store).run_streamable_http_async(host=a.host, port=a.port)
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_vault")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "seed"):
        s = sub.add_parser(name)
        s.add_argument("--db", default=os.environ.get("AMBER_VAULT_DB", "var/vault.db"))
        if name == "serve":
            s.add_argument("--blob-dir", default=None)
            s.add_argument("--host", default="127.0.0.1")
            s.add_argument("--port", type=int, default=8723)
    a = p.parse_args(argv)
    if a.cmd == "seed":
        sys.stderr.write(f"seeded={seed_database(a.db)}\n")
        return 0
    asyncio.run(_serve(a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
