"""Browser check for Settings -> Model connections, with fake CLIs (no real CLI, no real key).

Starts the real daemon (fake ``claude``/``codex`` on PATH only, from ``evals/test_model_connections.World``) and
``vite preview`` of the built app, then in headless Chromium at 1440x900: chat shows the connect link, open
Settings -> Model connections, pick Claude CLI, Test, Use for chat, send a chat message the fake CLI answers.
Screenshots go to ``--out`` (default ``artifacts/model-connections``).

    (cd apps/mission_control && npm run build)
    uv run --all-packages --with playwright python scripts/capture_model_connections.py
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))
from test_model_connections import CHAT_REPLY, World, free_port  # noqa: E402


def wait_http(url: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"{url} did not come up")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts" / "model-connections")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="amber-mc-capture-") as tmp:
        world = World(Path(tmp))
        with world.daemon() as http:
            api = str(http.base_url).rstrip("/")
            ui_port = free_port()
            ui_log = (Path(tmp) / "vite.log").open("w")
            ui = subprocess.Popen(["npx", "vite", "preview", "--port", str(ui_port), "--strictPort", "--host", "127.0.0.1"],
                                  cwd=ROOT / "apps" / "mission_control", env={**os.environ, "VITE_AMBERD_URL": api},
                                  stdout=ui_log, stderr=ui_log)
            try:
                base = f"http://127.0.0.1:{ui_port}"
                wait_http(base)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    shot = lambda name: page.screenshot(path=str(args.out / name))  # noqa: E731

                    page.goto(base + "/?view=chat")
                    link = page.get_by_test_id("connect-model-link").first
                    expect(link).to_be_visible(timeout=15000)
                    shot("01-chat-not-connected.png")

                    link.click()
                    card = page.get_by_test_id("mc-card-claude_cli")
                    expect(card).to_be_visible(timeout=15000)
                    shot("02-model-connections.png")

                    page.get_by_test_id("mc-model-claude_cli").select_option("claude-haiku-5-5")
                    card.get_by_role("button", name="Test connection").click()
                    result = page.get_by_test_id("mc-test-result-claude_cli")
                    expect(result).to_contain_text("Connection works", timeout=30000)
                    expect(result).to_contain_text("Tokens")
                    shot("03-claude-cli-tested.png")

                    card.get_by_role("button", name="Use for chat").click()
                    expect(card).to_contain_text("In use for chat", timeout=15000)
                    shot("04-claude-cli-in-use.png")

                    # No reload: back to chat through the nav, as a user would. The switch must apply in place.
                    page.get_by_role("button", name="Ask Tern").first.click()
                    box = page.get_by_label("Message Tern")
                    expect(box).to_be_visible(timeout=15000)
                    box.fill("Hello, which model are you?")
                    send = page.get_by_role("button", name="Send message")
                    expect(send).to_be_enabled(timeout=15000)
                    send.click()
                    expect(page.get_by_text(CHAT_REPLY["text"]).first).to_be_visible(timeout=60000)
                    shot("05-chat-answered-by-claude-cli.png")
                    browser.close()
            finally:
                ui.terminate()
                ui.wait(timeout=10)
                ui_log.close()
        calls = world.calls(world.claude_log)
        spans = world.spans()
        print(f"claude CLI calls: {[c['model'] for c in calls]}")
        print(f"spans: {[(s['name'], s['attrs'].get('basis')) for s in spans]}")
        print(f"screenshots: {sorted(p.name for p in args.out.glob('*.png'))}")


if __name__ == "__main__":
    main()
