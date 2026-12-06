"""``python -m mcp_email serve --db mail.db --erp-db erp.db --blob-dir blobs --chaos-file chaos.json --port 8721``.

Env fallbacks: ``AMBER_MAIL_DB``, ``AMBER_ERP_DB`` (recipient validation; if unset the policy is open and a warning is
logged), ``AMBER_BLOB_DIR``, ``AMBER_EMAIL_CHAOS_FILE``. Logs go to stderr only.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_email.server import build_server
from mcp_email.store import EmailStore


async def _serve(a: argparse.Namespace) -> None:
    store = EmailStore(a.db, blob_dir=a.blob_dir, erp_db=a.erp_db, chaos_file=a.chaos_file)
    try:
        await build_server(store).run_streamable_http_async(host=a.host, port=a.port)
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_email")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--db", default=os.environ.get("AMBER_MAIL_DB", "var/mail.db"))
    s.add_argument("--erp-db", default=os.environ.get("AMBER_ERP_DB"))
    s.add_argument("--blob-dir", default=None)
    s.add_argument("--chaos-file", default=os.environ.get("AMBER_EMAIL_CHAOS_FILE"))
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8721)
    asyncio.run(_serve(p.parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
