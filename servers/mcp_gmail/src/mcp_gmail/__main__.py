"""``python -m mcp_gmail serve|sync``.

``serve``  MCP (Streamable HTTP) over the durable store. Never contacts Google.
``sync``   one pass of ``MailboxIngestor.sync_all`` (owner-gate use only; automated tests use mocks). Needs
           ``AMBER_GMAIL_TOKEN_KEY`` (Fernet key); MCP mailboxes use ``AMBER_GMAIL_MCP_ENDPOINTS`` (default: Google's
           /mcp/v1 then /mcp/v1self). The optional REST fallback additionally needs ``AMBER_GMAIL_CLIENT_ID`` and
           ``AMBER_GMAIL_REDIRECT_URI`` (``AMBER_GMAIL_CLIENT_SECRET`` optional); ``AMBER_GMAIL_CORRELATION_SECRET`` is optional.
Env fallback for the store path: ``AMBER_GMAIL_DB``. Logs go to stderr only.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_gmail.oauth import OAuthConfig, OAuthFlow, TokenCipher
from mcp_gmail.remote_client import DEFAULT_ENDPOINTS, RemoteGmailClient, SealedCredentials
from mcp_gmail.server import build_server
from mcp_gmail.store import GmailStore
from mcp_gmail.sync import GmailClient, IngestConfig, MailboxIngestor
from mcp_gmail.transport import UrllibTransport


def _ingestor(store: GmailStore, transport: object) -> MailboxIngestor:
    """MCP mailboxes (primary) use the remote Gmail MCP server with sealed, host-injected credentials; REST mailboxes
    (optional fallback) need the OAuth env below."""
    cipher = TokenCipher(os.environ["AMBER_GMAIL_TOKEN_KEY"].encode())
    secret = os.environ.get("AMBER_GMAIL_CORRELATION_SECRET")
    creds = SealedCredentials(store, cipher)
    endpoints = tuple(os.environ.get("AMBER_GMAIL_MCP_ENDPOINTS", ",".join(DEFAULT_ENDPOINTS)).split(","))
    flow = None
    if os.environ.get("AMBER_GMAIL_CLIENT_ID"):
        cfg = OAuthConfig(client_id=os.environ["AMBER_GMAIL_CLIENT_ID"], client_secret=os.environ.get("AMBER_GMAIL_CLIENT_SECRET"),
                          redirect_uri=os.environ["AMBER_GMAIL_REDIRECT_URI"])
        flow = OAuthFlow(store, cfg, transport, cipher)  # type: ignore[arg-type]

    def factory(conn: object) -> object:
        if conn["source"] == "MCP":  # type: ignore[index]
            return RemoteGmailClient(store, conn["mailbox_id"], creds, endpoints=endpoints)  # type: ignore[index]
        return GmailClient(transport, flow, conn["mailbox_id"])  # type: ignore[arg-type,index]
    return MailboxIngestor(store, flow, transport, config=IngestConfig(correlation_secret=secret.encode() if secret else None),  # type: ignore[arg-type]
                           source_factory=factory)  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_gmail")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "sync"):
        s = sub.add_parser(name)
        s.add_argument("--db", default=os.environ.get("AMBER_GMAIL_DB", "var/gmail.db"))
        if name == "serve":
            s.add_argument("--host", default="127.0.0.1")
            s.add_argument("--port", type=int, default=8731)
    a = p.parse_args(argv)
    store = GmailStore(a.db)
    try:
        ing = _ingestor(store, UrllibTransport())
        if a.cmd == "serve":
            asyncio.run(build_server(ing).run_streamable_http_async(host=a.host, port=a.port))
        else:
            for rep in ing.sync_all():
                logging.getLogger("mcp_gmail").warning("sync %s", rep)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
