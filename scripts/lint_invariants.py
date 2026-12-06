"""Static invariant lint (part of ``make verify``).

1. No built-in answers: runtime code (packages/, apps/, servers/) must never reference the
   ground-truth oracle (blueprint section 11.1). Only evals/ and tests/ may.
2. No stdout logging in server code (E-47): ``print(`` is banned in runtime code except in
   files that opt out with ``# lint: allow-print`` (CLIs that print to a terminal).
3. Every MCP tool registered by runtime code goes through ``amber_connectors_sdk.tools``
   (which asserts the handler is ``async``); bare ``@server.tool()`` decorators are banned (E-46).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIRS = ["packages", "apps", "servers"]
ORACLE = re.compile(r"ground_truth|_anchors\.json|fixtures/variants|compute_ground_truth")
BARE_TOOL = re.compile(r"@\w+\.tool\(")


def main() -> int:
    failures: list[str] = []
    scanned = 0
    for d in RUNTIME_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or p.suffix not in {".py", ".yaml", ".yml", ".json", ".toml", ".sql", ".sh"}:
                continue
            if {".venv", "__pycache__", "node_modules", "dist"} & set(p.parts):
                continue
            scanned += 1
            text = p.read_text(errors="replace")
            rel = p.relative_to(ROOT)
            for i, line in enumerate(text.splitlines(), 1):
                if ORACLE.search(line):
                    failures.append(f"{rel}:{i}: oracle reference in runtime code: {line.strip()}")
                if p.suffix == ".py" and "lint: allow-print" not in text and re.match(r"\s*print\(", line):
                    failures.append(f"{rel}:{i}: print() in runtime code (log to stderr instead)")
                if p.suffix == ".py" and BARE_TOOL.search(line):
                    failures.append(f"{rel}:{i}: bare @x.tool() decorator; use amber_connectors_sdk.tools.register_tool")
    for f in failures:
        print("FAIL", f)
    if failures:
        return 1
    print(f"OK lint: {scanned} runtime files; no oracle refs, no stdout prints, no bare tool decorators")
    return 0


if __name__ == "__main__":
    sys.exit(main())
