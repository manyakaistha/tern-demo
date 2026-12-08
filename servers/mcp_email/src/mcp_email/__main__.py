"""``python -m mcp_email serve --db mail.db --erp-db erp.db --blob-dir blobs --chaos-file chaos.json --port 8721``.

``--account-file`` switches to the live IMAP/SMTP backend (``mcp_email.live``; see docs/production/LIVE_MAIL.md).
Env fallbacks: ``AMBER_MAIL_DB``, ``AMBER_ERP_DB`` (recipient validation; if unset the policy is open and a warning is
logged), ``AMBER_BLOB_DIR``, ``AMBER_EMAIL_CHAOS_FILE``. Logs go to stderr only.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_email.live import LiveAccount
from mcp_email.server import build_server
from mcp_email.store import EmailStore


async def _serve(a: argparse.Namespace) -> None:
    if a.account_file and a.chaos_file and not a.allow_chaos_with_live:
        raise SystemExit("refusing --chaos-file together with --account-file (a chaos file can SIGKILL a server holding real "
                         "credentials); pass --allow-chaos-with-live only in verification runs")
    account = LiveAccount.from_file(a.account_file) if a.account_file else None
    store = EmailStore(a.db, blob_dir=a.blob_dir, erp_db=a.erp_db, chaos_file=a.chaos_file, account=account)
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
    s.add_argument("--account-file", default=None, help="key=value file (host, user, password, ...): use a REAL IMAP/SMTP "
                   "mailbox over TLS instead of the sandbox mail.db; credentials are read from this file only")
    s.add_argument("--allow-chaos-with-live", action="store_true",
                   help="TESTS ONLY: permit --chaos-file together with --account-file (the chaos file can SIGKILL a server "
                        "that holds real credentials; verify_live_mail.py is the only intended user)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8721)
    asyncio.run(_serve(p.parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
