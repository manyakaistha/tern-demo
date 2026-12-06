"""``python -m mcp_vendor_intel serve --erp-db erp.db --blob-dir blobs --port 8726`` (env: ``AMBER_ERP_DB``, ``AMBER_BLOB_DIR``)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from mcp_vendor_intel.server import build_server
from mcp_vendor_intel.store import VendorIntel


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mcp_vendor_intel")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--erp-db", default=os.environ.get("AMBER_ERP_DB", "var/erp.db"))
    s.add_argument("--blob-dir", default=None)
    s.add_argument("--registry", default=None)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8726)
    a = p.parse_args(argv)
    intel = VendorIntel(a.erp_db, blob_dir=a.blob_dir, registry_path=a.registry)
    asyncio.run(build_server(intel).run_streamable_http_async(host=a.host, port=a.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
