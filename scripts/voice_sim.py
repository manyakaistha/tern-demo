"""Talk to the assistant without a microphone and keep what it says out loud.

Needs an amberd started with AMBER_VOICE_SIMULATE=1 (and a configured assistant provider). Each utterance goes through
`POST /api/assistant/voice/simulate`: the same turn a transcribed recording would start (voice mode, one thread), and
the reply's spoken summary is rendered by the talkback engine. The script then streams the same text from
`POST /api/assistant/speak`, measuring real time-to-first-byte, and saves that audio.

Usage:
    AMBER_TOKEN=... python scripts/voice_sim.py --url http://127.0.0.1:9140 --out "$(mktemp -d)" \
        "Brief me on what needs attention." "Which job is that?" "confirm"
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_UTTERANCES = [
    "Brief me on what needs attention.",
    "What evidence supports the current requests?",
    "Confirm.",
]
EXT = {"audio/mpeg": "mp3", "audio/wav": "wav"}


def post(url: str, token: str | None, payload: dict, timeout: float = 120):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.urlopen(urllib.request.Request(url, json.dumps(payload).encode(), headers), timeout=timeout)


def duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    try:
        return round(float(out.stdout.strip()), 2)
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("utterances", nargs="*", help="what to say, in order, in one thread")
    ap.add_argument("--url", default="http://127.0.0.1:8700")
    ap.add_argument("--out", required=True, help="directory for the saved audio (created if missing)")
    ap.add_argument("--engine", default="auto", choices=["auto", "elevenlabs", "local"])
    ap.add_argument("--token", default=os.environ.get("AMBER_TOKEN"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    base = args.url.rstrip("/") + "/api/assistant"
    thread_id, failures = None, 0
    for i, said in enumerate(args.utterances or DEFAULT_UTTERANCES, 1):
        print(f"\n[{i}] you:  {said}")
        try:
            with post(base + "/voice/simulate", args.token,
                      {"text": said, "thread_id": thread_id, "engine": args.engine, "speak": False}) as resp:
                turn = json.load(resp)
        except urllib.error.HTTPError as exc:
            print(f"    simulate failed: HTTP {exc.code} {exc.read(300).decode(errors='replace')}")
            failures += 1
            continue
        reply = turn["reply"]
        thread_id = reply.get("thread_id") or thread_id
        spoken = turn["spoken_text"]
        print(f"    tern: {reply.get('summary', '')[:300]}")
        print(f"    spoken: {spoken}   (chat {turn['chat_ms']} ms, thread {thread_id})")
        if not spoken:
            continue
        started = time.perf_counter()
        try:
            with post(base + "/speak", args.token, {"text": spoken, "engine": args.engine}) as resp:
                first = resp.read(1)
                ttfb = round((time.perf_counter() - started) * 1000)
                data = first + resp.read()
                total = round((time.perf_counter() - started) * 1000)
                engine, voice = resp.headers.get("X-Tern-TTS-Engine"), resp.headers.get("X-Tern-TTS-Voice")
                ext = EXT.get(resp.headers.get_content_type(), "bin")
        except urllib.error.HTTPError as exc:
            print(f"    speak: HTTP {exc.code} (the UI would use browser speech)")
            failures += exc.code != 503
            continue
        path = out / f"turn{i}.{ext}"
        path.write_bytes(data)
        print(f"    audio: {path}  engine={engine} voice={voice} bytes={len(data)} "
              f"ttfb={ttfb} ms total={total} ms duration={duration(path)} s")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
