#!/usr/bin/env python
"""Run several MCP servers in ONE Python process, one thread (and event loop) each (hosted-demo memory saver).

    python scripts/mcp_host.py '[{"module": "mcp_erp", "argv": ["serve", "--db", "erp.db", "--port", "40001"]}, ...]'

Each entry calls the server's own ``main(argv)`` (``<module>.cli`` if it exists, else ``<module>.__main__``), the same
code path as ``python -m <module> <argv>``. A separate interpreter per server costs about 80-110 MB RSS each, almost all
of it the shared import graph (mcp, pydantic, starlette, uvicorn); one interpreter shares it. uvicorn skips signal
handlers off the main thread, so stopping is "terminate this process", exactly like stopping the separate processes.
If any server thread exits or raises, the whole host exits non-zero so the parent sees the failure.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import threading
import traceback


def entry(module: str):
    name = f"{module}.cli" if importlib.util.find_spec(f"{module}.cli") else f"{module}.__main__"
    return importlib.import_module(name).main


def main() -> int:
    specs = json.loads(sys.argv[1])
    mains = [(s["module"], entry(s["module"]), s["argv"]) for s in specs]  # import everything before serving
    failed = threading.Event()

    def run(module, fn, argv):
        try:
            fn(argv)
            sys.stderr.write(f"mcp_host: {module} exited\n")
        except BaseException:  # noqa: BLE001 - report and bring the host down
            sys.stderr.write(f"mcp_host: {module} crashed\n{traceback.format_exc()}")
        failed.set()

    for module, fn, argv in mains:
        threading.Thread(target=run, args=(module, fn, argv), name=module, daemon=True).start()
    sys.stderr.write(f"mcp_host: pid {os.getpid()} serving {', '.join(m for m, _, _ in mains)}\n")
    sys.stderr.flush()
    try:
        failed.wait()
    except KeyboardInterrupt:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
