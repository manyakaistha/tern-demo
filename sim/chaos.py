"""Chaos injection for a RUNNING ``mcp-email`` server process (and a real SIGKILL helper).

``EmailChaos`` writes the control file the server consumes (``--chaos-file`` / ``AMBER_EMAIL_CHAOS_FILE``): each
``send_email`` first consumes one unit and answers like a 503 (``UPSTREAM_ERROR``, ``retryable=true``) with NO row written.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from amber_connectors_sdk.proc import hard_kill


class EmailChaos:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def inject_503(self, n: int = 1) -> None:
        self.path.write_text(json.dumps({"fail_next": int(n)}))

    def remaining(self) -> int:
        try:
            return int(json.loads(self.path.read_text()).get("fail_next", 0))
        except (OSError, ValueError):
            return 0

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def kill9(proc: subprocess.Popen | int) -> None:
    """SIGKILL (no cleanup handlers run), the crash model every restart test uses."""
    pid = proc.pid if isinstance(proc, subprocess.Popen) else int(proc)
    hard_kill(pid)
    if isinstance(proc, subprocess.Popen):
        proc.wait(10)
