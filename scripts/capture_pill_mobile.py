"""Capture the flowing voice pill mid-speech on the 390x844 Home hero (the 1440 frame comes from
verify_voice_pill_motion.py). Needs a fresh scripts/demo.py UI and a speech WAV
(default var/voice_pill_motion.wav, written by verify_voice_pill_motion.py).

  uv run --no-project --with playwright python scripts/capture_pill_mobile.py --url http://127.0.0.1:5743 --out DIR
"""
import argparse
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument("--url", default="http://127.0.0.1:5743")
ap.add_argument("--out", type=Path, required=True)
ap.add_argument("--audio", type=Path, default=Path("var/voice_pill_motion.wav"))
a = ap.parse_args()
assert urlparse(a.url).hostname in ("127.0.0.1", "localhost")
a.out.mkdir(parents=True, exist_ok=True)
audio = a.audio.resolve()
assert audio.exists(), audio
with sync_playwright() as p:
    b = p.chromium.launch(args=["--no-sandbox", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                f"--use-file-for-fake-audio-capture={audio}"])
    pg = b.new_context(viewport={"width": 390, "height": 844}, permissions=["microphone"]).new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(a.url)
    pill = pg.locator(".hero-voice button.voice-pill")
    expect(pill).to_be_visible(timeout=20000)
    pill.click()
    expect(pill).to_have_attribute("data-state", "listening", timeout=10000)
    pg.wait_for_function("() => { const b = document.querySelector('.hero-voice button.voice-pill'); return b && parseFloat(b.dataset.level || '0') >= 0.08; }", polling="raf", timeout=10000)
    pg.screenshot(path=str(a.out / "home-mid-speech-390.png"))
    assert not errors, errors
    print("captured", a.out / "home-mid-speech-390.png")
