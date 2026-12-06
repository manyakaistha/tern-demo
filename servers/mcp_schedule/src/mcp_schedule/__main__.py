"""``python -m mcp_schedule serve --db schedule.db --blob-dir blobs --port 8724`` (env: ``AMBER_SCHEDULE_DB``, ``AMBER_BLOB_DIR``,
``AMBER_FIXTURE``). ``serve`` seeds an EMPTY db and never reseeds an existing one."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_schedule.seed import seed_database
from mcp_schedule.server import build_server
from mcp_schedule.store import ScheduleStore


async def _serve(a: argparse.Namespace) -> None:
    seed_database(a.db, a.fixture)
    store = ScheduleStore(a.db, blob_dir=a.blob_dir)
    try:
        await build_server(store).run_streamable_http_async(host=a.host, port=a.port)
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_schedule")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "seed"):
        s = sub.add_parser(name)
        s.add_argument("--db", default=os.environ.get("AMBER_SCHEDULE_DB", "var/schedule.db"))
        s.add_argument("--fixture", default=None)
        if name == "serve":
            s.add_argument("--blob-dir", default=None)
            s.add_argument("--host", default="127.0.0.1")
            s.add_argument("--port", type=int, default=8724)
    a = p.parse_args(argv)
    if a.cmd == "seed":
        sys.stderr.write(f"seeded={seed_database(a.db, a.fixture)}\n")
        return 0
    asyncio.run(_serve(a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
