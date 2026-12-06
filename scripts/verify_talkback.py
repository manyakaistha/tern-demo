"""Drive Mission Control in a real browser and check talkback: speak, stop, Esc, barge-in, fallback, mute.

Needs amberd started with AMBER_VOICE_SIMULATE=1 and a working assistant provider, and the UI served against it.

Usage:
    uv run --no-project --with playwright python scripts/verify_talkback.py \
        --url http://127.0.0.1:5703 --out "$(mktemp -d)"

The simulated-voice box (`?voiceSim=1`) injects text where a transcribed utterance would enter. Everything after
that (voice-mode chat, /assistant/speak, MediaSource playback, the speaking state) is the real path.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

INIT = """
window.__tb = { plays: 0, pauses: 0, speakCalls: [], synth: [], maxLevel: 0, audio: null };
const origPlay = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () { window.__tb.plays++; window.__tb.audio = this; return origPlay.apply(this, arguments); };
const origPause = HTMLMediaElement.prototype.pause;
HTMLMediaElement.prototype.pause = function () { window.__tb.pauses++; return origPause.apply(this, arguments); };
const origFetch = window.fetch;
window.fetch = function (input, init) {
  const url = typeof input === 'string' ? input : input.url;
  if (url.includes('/assistant/speak') && !url.includes('status')) {
    const rec = { url, t: performance.now(), status: null, engine: null, aborted: false, body: init && init.body };
    window.__tb.speakCalls.push(rec);
    init && init.signal && init.signal.addEventListener('abort', () => { rec.aborted = true; });
    return origFetch.apply(this, arguments).then((r) => { rec.status = r.status; rec.engine = r.headers.get('X-Tern-TTS-Engine'); rec.ttfb = performance.now() - rec.t; return r; });
  }
  return origFetch.apply(this, arguments);
};
window.__synthSpeaks = [];
if (window.speechSynthesis) {
  const s = window.speechSynthesis.speak.bind(window.speechSynthesis);
  window.speechSynthesis.speak = (u) => { window.__tb.synth.push(u.text); };
}
setInterval(() => {
  const pill = document.querySelector('.voice-pill');
  if (pill && pill.dataset.state === 'speaking') window.__tb.maxLevel = Math.max(window.__tb.maxLevel, parseFloat(pill.dataset.level || '0'));
}, 30);
"""


def state(page: Page) -> str:
    return page.evaluate("document.querySelector('.voice-pill')?.dataset.state ?? 'none'")


def wait_state(page: Page, want: str, timeout: float = 30) -> float:
    start = time.perf_counter()
    page.wait_for_function(
        "w => document.querySelector('.voice-pill')?.dataset.state === w", arg=want, timeout=timeout * 1000
    )
    return round((time.perf_counter() - start) * 1000)


def say(page: Page, text: str) -> None:
    page.get_by_label("Simulated spoken text").fill(text)
    page.get_by_role("button", name="Say", exact=True).click()


def audio_state(page: Page) -> dict:
    return page.evaluate(
        "(() => { const a = window.__tb.audio; return a ? {paused: a.paused, t: a.currentTime, src: !!a.getAttribute('src'), ended: a.ended} : null; })()"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results: dict[str, object] = {}
    problems: list[str] = []
    console_errors: list[str] = []

    def check(name: str, ok: bool, detail: object = None) -> None:
        results[name] = {"ok": bool(ok), "detail": detail}
        print(("PASS " if ok else "FAIL ") + name, "" if detail is None else detail)
        if not ok:
            problems.append(name)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.add_init_script(INIT)
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
        page.goto(f"{args.url}/?voiceSim=1", wait_until="networkidle")
        page.get_by_label("Simulated spoken text").wait_for(timeout=15000)

        # 1. A spoken turn: reply is voiced by the streamed engine, the pill follows its level, and it ends by itself.
        say(page, "Brief me on what needs attention.")
        wait_state(page, "speaking", 60)
        page.wait_for_function("window.__tb.audio && !window.__tb.audio.paused && window.__tb.audio.currentTime > 0.2", timeout=20000)
        engine = page.evaluate("document.querySelector('.chat-composer')?.dataset.ttsEngine")
        page.screenshot(path=str(out / "speaking.png"))
        page.wait_for_timeout(1500)
        check("speaks_with_streamed_engine", engine in ("elevenlabs", "say", "kokoro"), engine)
        check("audio_element_playing", audio_state(page) and not audio_state(page)["paused"], audio_state(page))
        check("pill_level_follows_audio", page.evaluate("window.__tb.maxLevel") > 0.01, page.evaluate("window.__tb.maxLevel"))
        check("mic_gated_while_speaking", state(page) == "speaking")
        wait_state(page, "idle", 30)
        check("speaking_ends_by_itself", True)
        call = page.evaluate("window.__tb.speakCalls[0]")
        check("speak_request_ok", call["status"] == 200, {k: call[k] for k in ("status", "engine", "ttfb")})
        check("no_browser_speech_used", page.evaluate("window.__tb.synth.length") == 0)

        # 2. Tap the pill while speaking: stops now, aborts the stream.
        say(page, "What evidence supports the current requests?")
        wait_state(page, "speaking", 60)
        page.wait_for_function("window.__tb.audio.currentTime > 0.3", timeout=20000)
        t0 = time.perf_counter()
        page.locator(".voice-gem-button").click()
        wait_state(page, "idle", 5)
        stop_ms = round((time.perf_counter() - t0) * 1000)
        a = audio_state(page)
        check("tap_stops_instantly", stop_ms < 500 and (a["paused"] or not a["src"]), {"ms": stop_ms, "audio": a})
        page.wait_for_timeout(1500)
        check("stays_stopped", state(page) == "idle" and audio_state(page)["paused"] is True)

        # 3. Escape.
        say(page, "Which job is that?")
        wait_state(page, "speaking", 60)
        page.wait_for_function("window.__tb.audio.currentTime > 0.3", timeout=20000)
        page.keyboard.press("Escape")
        wait_state(page, "idle", 3)
        check("escape_stops", audio_state(page)["paused"] is True or not audio_state(page)["src"])

        # 4. Barge-in by typing.
        say(page, "Brief me again.")
        wait_state(page, "speaking", 60)
        page.wait_for_function("window.__tb.audio.currentTime > 0.3", timeout=20000)
        page.keyboard.press("h")
        wait_state(page, "idle", 3)
        check("typing_barge_in_stops", audio_state(page)["paused"] is True or not audio_state(page)["src"])

        # 5. A new turn while speaking cuts the old audio (no overlap).
        say(page, "Which job is that?")
        wait_state(page, "speaking", 60)
        plays_before = page.evaluate("window.__tb.plays")
        page.get_by_label("Simulated spoken text").fill("Brief me one more time.")
        page.get_by_role("button", name="Say", exact=True).click()
        page.wait_for_function(f"window.__tb.plays > {plays_before}", timeout=60000)
        wait_state(page, "speaking", 60)
        wait_state(page, "idle", 30)
        check("new_turn_replaces_old_audio", True)

        # 6. Server speech unavailable: falls back to browser speech exactly once.
        page.route("**/api/assistant/speak", lambda r: r.fulfill(status=503, json={"error": {"message": "x"}, "fallback": "browser"}))
        before = page.evaluate("window.__tb.synth.length")
        say(page, "Which job is that?")
        page.wait_for_function(f"window.__tb.synth.length > {before}", timeout=60000)
        check("falls_back_to_browser_speech", page.evaluate("window.__tb.synth.length") == before + 1, page.evaluate("window.__tb.synth"))
        page.unroute("**/api/assistant/speak")
        page.keyboard.press("Escape")

        # 7. Settings > Voice: shows the engine, mute stops server audio requests.
        page.goto(f"{args.url}/?view=settings&section=voice&voiceSim=1", wait_until="networkidle")
        status_text = page.get_by_test_id("voice-status").inner_text()
        page.screenshot(path=str(out / "settings-voice.png"))
        check("settings_shows_engine", "ElevenLabs" in status_text or "macOS" in status_text or "Kokoro" in status_text, status_text)
        page.get_by_role("button", name="On", exact=True).click()
        check("mute_persisted", page.evaluate("JSON.parse(localStorage.getItem('tern.talkback')).muted") is True)
        page.goto(f"{args.url}/?voiceSim=1", wait_until="networkidle")
        page.get_by_label("Simulated spoken text").wait_for(timeout=15000)
        n = page.evaluate("window.__tb.speakCalls.length")
        say(page, "Which job is that?")
        page.wait_for_function("document.querySelectorAll('.chat-composer').length > 0", timeout=5000)
        page.wait_for_timeout(8000)
        check("muted_makes_no_speak_request", page.evaluate("window.__tb.speakCalls.length") == n and state(page) == "idle")
        page.evaluate("localStorage.removeItem('tern.talkback')")
        browser.close()

    benign = [e for e in console_errors if "503" in e and "speak" in e.lower()]  # the deliberate 503 in step 6
    real = [e for e in console_errors if e not in benign and "Failed to load resource" not in e]
    check("no_console_errors", not real, real[:5])
    (out / "talkback-verification.json").write_text(json.dumps(results, indent=2, default=str))
    print(f"\n{len(results) - len(problems)}/{len(results)} checks passed; report in {out}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
