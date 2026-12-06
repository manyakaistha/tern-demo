"""FAKE `claude` / `codex` CLI for tests (never the real binaries). Invoked as ``fake_cli.py <claude|codex> <args...>``.

Behaviour is chosen by env: FAKE_CLI_DIR (where call records go), FAKE_CLI_MODE = ok | sleep | limit | error | badjson,
FAKE_CLI_SLEEP (seconds to hold the call open). Emits recorded-shape JSON (claude) / JSONL (codex).
"""
import json
import os
import sys
import time
from pathlib import Path

name, args = sys.argv[1], sys.argv[2:]
d = Path(os.environ["FAKE_CLI_DIR"])
mode = os.environ.get("FAKE_CLI_MODE", "ok")
t0 = time.time()
rec = {"name": name, "args": args, "cwd": os.getcwd(), "cwd_listing": sorted(os.listdir(".")),
       "codex_home": os.environ.get("CODEX_HOME"),
       "scrubbed_vars_present": [k for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                                              "OPENAI_API_KEY", "CODEX_API_KEY", "GROQ_API_KEY") if k in os.environ],
       "path_kept": "PATH" in os.environ}
try:
    rec["stdin"] = sys.stdin.read()  # closed stdin => immediate EOF; an inherited stdin would block here
except (OSError, ValueError):
    rec["stdin"] = ""
if "--output-schema" in args:
    rec["schema_file"] = Path(args[args.index("--output-schema") + 1]).read_text()
(d / f"call-{os.getpid()}.json").write_text(json.dumps(rec))
with open(d / "events.log", "a") as f:
    f.write(f"S {os.getpid()} {t0}\n")

if mode == "sleep":
    while True:  # heartbeat so the test can prove the process died
        (d / "heartbeat").write_text(str(time.time()))
        time.sleep(0.05)
time.sleep(float(os.environ.get("FAKE_CLI_SLEEP", "0")))
with open(d / "events.log", "a") as f:
    f.write(f"E {os.getpid()} {time.time()}\n")


def emit(obj):
    sys.stdout.write((obj if isinstance(obj, str) else json.dumps(obj)) + chr(10))


PAYLOAD = {"vendor": "ACME", "total_usd": 1234}
LIMIT_MSG = os.environ.get("FAKE_CLI_LIMIT_MSG", "You've hit your usage limit. try again at 3:24 PM")
if name == "claude":
    if mode == "limit":
        emit({"type": "result", "subtype": "success", "is_error": True, "result": LIMIT_MSG, "usage": {}})
        sys.exit(1)
    if mode == "badschema":
        emit({"type": "result", "subtype": "success", "is_error": False,
              "structured_output": {"vendor": 7}, "usage": {"input_tokens": 1, "output_tokens": 1}})
        sys.exit(0)
    if mode == "badjson":
        emit("not json")
        sys.exit(0)
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "", "structured_output": PAYLOAD,
          "total_cost_usd": 0.00036,
          "usage": {"input_tokens": 1500, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50,
                    "output_tokens": 40}})
else:
    ev = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}]
    if mode == "limit":
        ev += [{"type": "error", "message": LIMIT_MSG}, {"type": "turn.failed", "error": {"message": LIMIT_MSG}}]
    elif mode == "error":
        ev += [{"type": "turn.failed", "error": {"message": "model exploded"}}]
    else:
        ev += [{"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "thinking"}},
               {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": json.dumps(PAYLOAD)}},
               {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 30,
                                                    "reasoning_output_tokens": 5}}]
    for e in ev:
        emit(e)
    sys.exit(1 if mode in ("limit", "error") else 0)
