#!/usr/bin/env python
"""Replay a recorded live reliability demo in a fresh world, with subscription CLIs blocked on cache misses."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from live_model_runs import API_KEY_VARS, DROPPED_VARS, MatrixRow, run_demo, scoped_env


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--recording", type=Path, required=True, help="existing replay directory; read only")
    ap.add_argument("--out", type=Path, required=True, help="new output directory; must not exist")
    ap.add_argument("--state-timeout-s", type=float, default=45)
    args = ap.parse_args()
    entries = sorted(args.recording.glob("*.json"))
    if not entries:
        ap.error("recording has no replay entries")
    recordings = [json.loads(path.read_text()) for path in entries]
    identities = {(entry["provider"], entry["model"]) for entry in recordings}
    if len(identities) != 1:
        ap.error("recording must contain exactly one provider and model")
    provider, model = identities.pop()
    if provider not in {"codex_cli", "claude_code"}:
        ap.error("recording must use a subscription CLI provider")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    replay = out / "replay"
    replay.mkdir()
    for entry in entries:
        shutil.copy2(entry, replay / entry.name)
    # A cache miss must never turn an offline verification into a fresh model call.
    blocked = out / "blocked-cli"
    blocked.mkdir()
    for name in ("codex", "claude"):
        path = blocked / name
        path.write_text(f"#!{sys.executable}\nimport sys\n"
                        "print('Replay-only: no recorded response; live CLI blocked', file=sys.stderr)\n"
                        "sys.exit(91)\n")
        path.chmod(0o755)
    env = {key: None for key in (*API_KEY_VARS, *DROPPED_VARS, "AMBER_LLM_RECORD", "AMBER_CLI_CWD_ROOT")}
    env.update({"AMBER_E2E_LIVE": "1", "AMBER_LLM_REPLAY_DIR": str(replay), "AMBER_LLM_PROVIDERS": provider,
                "AMBER_QUOTE_EXTRACTOR": provider, "AMBER_SPEC_EXTRACTOR": provider, "AMBER_PARAM_MAPPER": provider,
                "AMBER_CODEX_MODEL": model, "AMBER_CLAUDE_MODEL": model, "AMBER_CODEX_EFFORT": "low",
                "AMBER_CODEX_HOME": str(out / "blocked-home"), "AMBER_CLI_USAGE_LOG": str(out / "replay_usage.jsonl"),
                "AMBER_E2E_STATE_TIMEOUT_S": str(args.state_timeout_s),
                "PATH": str(blocked) + os.pathsep + os.environ.get("PATH", "")})
    with scoped_env(env):
        result = run_demo(MatrixRow(provider, model, "low" if provider == "codex_cli" else None), out)
    if (db := out / "demo/harness.db").exists():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            result["failed_nodes"] = [dict(zip(("node_id", "error"), row)) for row in conn.execute(
                "SELECT node_id,last_error FROM dag_nodes WHERE status='FAILED'")]
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"output_dir": str(out), **result}, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
