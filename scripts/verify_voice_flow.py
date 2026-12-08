#!/usr/bin/env python
"""Drive Tern's real voice flow in Chrome: "Talk to Tern" -> speak -> pending-send -> chat -> spoken reply.

Regression check for the pending-send window (keyboard-finished voice messages used to hang on "Sending…"
forever because focus moved onto the strip paused the countdown). Every scenario uses a fresh browser with a fake
microphone that plays --wav once, the real /api/assistant/transcribe (local Whisper), the real voice-mode chat, and
the real /api/assistant/speak talkback (no autoplay override: the mic click is the only user gesture).

Scenarios:
  A   click mic, speak, press Enter        -> sends within ~3 s, reply, pill speaking -> idle
  B   click mic, speak, click mic          -> same
  C   hover the strip during pending-send  -> "Paused ·", nothing sends; move away -> sends ~2 s later
  D1  Enter on the focused strip           -> sends at once
  D2  click Send                           -> sends at once
  E1  Escape / E2 Cancel                   -> discarded, nothing sent
  E3  Edit                                 -> text in the composer, nothing sent

Needs an OpenAI-compatible assistant endpoint for Tern's chat (e.g. the Claude bridge on :8791), then:

    uv run --all-packages --with "playwright==1.57.0" --with faster-whisper \
        python scripts/verify_voice_flow.py --wav path/to/question.wav --out var/voice-fix-evidence

By default the script starts the stack itself (MCP servers, amberd :8700, demo control :8710, Vite :5173) with
AMBER_TRANSCRIPTION_PROVIDER=local and the router pointed at --assistant-base-url, and tears it down at the end.
Pass --url to drive an already running UI instead. Exit code 1 if any scenario fails.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import wave
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "evals"))

from playwright.sync_api import Page, sync_playwright  # noqa: E402

ALL = ["A", "B", "C", "D1", "D2", "E1", "E2", "E3"]
POOL_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR")

INIT_JS = r"""
(() => {
  const vf = (window.__vf = { states: [], plays: [], synth: [] });
  const watch = () => {
    let last = null;
    const record = () => {
      const s = document.querySelector('.voice-pill')?.dataset.state ?? null;
      if (s !== last) { last = s; vf.states.push({ t: Date.now(), state: s }); }
    };
    new MutationObserver(record).observe(document.documentElement,
      { subtree: true, childList: true, attributes: true, attributeFilter: ['data-state'] });
    record();
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch); else watch();
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    const entry = { t: Date.now(), ok: null, error: null };
    vf.plays.push(entry);
    const p = play.call(this);
    p.then(() => { entry.ok = true; }, (e) => { entry.ok = false; entry.error = String(e && e.name || e); });
    return p;
  };
  if (window.speechSynthesis) {
    const speak = window.speechSynthesis.speak.bind(window.speechSynthesis);
    window.speechSynthesis.speak = (u) => { vf.synth.push({ t: Date.now(), chars: (u.text || '').length }); return speak(u); };
  }
})();
"""


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


# ------------------------------------------------------------------------------------------------ stack
def start_stack(args, cleanup: ExitStack) -> str:
    """Start the real stack like scripts/demo.py (no seeded job), Tern's chat on the OpenAI-compatible router."""
    from demo import Demo, make_handler, port_free, start_ui
    from seed_alpha import SeedWorld

    for port in (8700, 8710, 5173):
        if not port_free(port):
            raise SystemExit(f"port {port} is busy: stop the other stack first (or pass --url)")
    for key in [k for k in os.environ if k.startswith("AMBER_") or k == "ANTHROPIC_API_KEY" or k in POOL_VARS]:
        del os.environ[key]  # the stack never sees provider keys or the Claude Pool settings
    os.environ.update({
        "AMBER_ASSISTANT_PROVIDER": "router", "AMBER_LLM_PROVIDERS": "openai",
        "OPENAI_API_KEY": "local-claude-bridge", "AMBER_OPENAI_BASE_URL": args.assistant_base_url,
        "AMBER_OPENAI_MODEL": args.assistant_model, "AMBER_TRANSCRIPTION_PROVIDER": "local",
    })
    data = Path(tempfile.mkdtemp(prefix="voice-flow-"))
    log(f"stack data dir {data}")
    token = secrets.token_urlsafe(24)
    world = SeedWorld(data, cleanup, token, amberd_port=8700, economics_dir=data / "economics")
    world.clock_file = data / "clock.json"
    world.clock_file.write_text('{"offset_seconds": 0}')
    world.start_specialists()
    world.start_extra_servers()
    demo = Demo(world, SimpleNamespace(manual_rev_b=True, live=False, finish=False), token)
    demo.amberd_url = world.start_amberd().removesuffix("/mcp")
    log(f"amberd up at {demo.amberd_url}")
    server = ThreadingHTTPServer(("127.0.0.1", 8710), make_handler(demo))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cleanup.callback(server.server_close)
    cleanup.callback(server.shutdown)
    start_ui(SimpleNamespace(ui="dev", ui_port=5173, demo_port=8710), token, demo.amberd_url, data, cleanup)
    log("ui up at http://127.0.0.1:5173")
    return "http://127.0.0.1:5173"


# ------------------------------------------------------------------------------------------------ driver
class Run:
    def __init__(self, page: Page, out: Path, name: str):
        self.page, self.out, self.name = page, out, name
        self.net: list[dict] = []
        self.reqs: list = []
        self.checks: list[dict] = []
        self.ok = True
        page.on("request", self._req)
        page.on("response", self._resp)
        page.on("requestfailed", lambda r: self._mark(r, failed=r.failure))

    def _path(self, url: str) -> str | None:
        i = url.find("/api/assistant/")
        return url[i:].split("?")[0] if i >= 0 else None

    def _req(self, r) -> None:
        p = self._path(r.url)
        if p and r.method == "POST":
            self.reqs.append(r)
            self.net.append({"t": time.time(), "path": p, "id": len(self.reqs) - 1})

    def _mark(self, r, **kw) -> None:
        for e in self.net:
            if e["id"] < len(self.reqs) and self.reqs[e["id"]] is r:
                e.update(kw)

    def _resp(self, resp) -> None:
        r = resp.request
        if self._path(r.url) and r.method == "POST":
            self._mark(r, status=resp.status, t_resp=time.time(), content_type=resp.headers.get("content-type"),
                       engine=resp.headers.get("x-tern-tts-engine"))

    def sent(self, path: str) -> list[dict]:
        return [e for e in self.net if e["path"] == f"/api/assistant/{path}"]

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        log(f"  [{self.name}] {'PASS' if ok else 'FAIL'} {name}{' — ' + detail if detail else ''}")
        self.ok &= bool(ok)
        return bool(ok)

    def shot(self, label: str) -> None:
        self.page.screenshot(path=str(self.out / f"{label}.png"))

    def state(self) -> str | None:
        return self.page.evaluate("() => document.querySelector('.voice-pill')?.dataset.state ?? null")

    def label(self) -> str:
        return self.page.locator(".voice-status-text").inner_text().strip()


def speak_voice(run: Run, seconds: float) -> None:
    page = run.page
    gem = page.locator(".voice-gem-button")
    gem.wait_for(timeout=30000)
    page.wait_for_function("() => !document.querySelector('.voice-gem-button')?.disabled", timeout=30000)
    gem.click()
    page.wait_for_function("() => document.querySelector('.voice-pill')?.dataset.state === 'listening'", timeout=15000)
    time.sleep(seconds + 0.8)


def finish(run: Run, how: str) -> float:
    if how == "enter":
        run.page.keyboard.press("Enter")
    else:
        # Click the mic. While listening the pill covers the whole composer, which has moved since the mic click
        # (home -> thread layout), so aim at the cover's current box, where the gem rests (24 px + right: 60px).
        box = run.page.locator(".voice-cover-hit").bounding_box()
        run.page.mouse.click(box["x"] + box["width"] - 84, box["y"] + box["height"] / 2)
    run.page.wait_for_function(
        "() => ['pending-send', 'error', 'idle'].includes(document.querySelector('.voice-pill')?.dataset.state)",
        timeout=120000)
    t = time.time()
    st = run.state()
    if st != "pending-send":
        raise AssertionError(f"expected pending-send after transcription, got {st!r}; "
                             f"note: {run.page.locator('.composer-note').all_inner_texts()}")
    return t


def wait_chat_sent(run: Run, within: float) -> float | None:
    deadline = time.time() + within
    while time.time() < deadline:
        if run.sent("chat"):
            return run.sent("chat")[0]["t"]
        run.page.wait_for_timeout(50)
    return None


def check_focus_on_mic(run: Run) -> None:
    run.page.wait_for_timeout(150)
    focus = run.page.evaluate("() => document.activeElement?.className || document.activeElement?.tagName || ''")
    run.check("keyboard focus returns to the mic after the send", "voice-gem-button" in focus, repr(focus))


def full_reply(run: Run, transcript: str) -> None:
    """After the voice message was sent: user message, chat 200, pill speaking, /speak 200 (or fallback), idle."""
    page = run.page
    user = page.locator(".user-message").last
    user.wait_for(timeout=10000)
    said = user.inner_text().strip()
    run.check("user message shows the transcript", said == transcript, repr(said))
    deadline = time.time() + 150
    while time.time() < deadline and not any("status" in e or "failed" in e for e in run.sent("chat")):
        page.wait_for_timeout(200)
    chat = run.sent("chat")[0] if run.sent("chat") else {}
    run.check("chat answered 200", chat.get("status") == 200, f"status={chat.get('status')} failed={chat.get('failed')} "
              f"in {chat.get('t_resp', 0) - chat.get('t', 0):.1f}s")
    page.wait_for_function("() => window.__vf.states.some(s => s.state === 'speaking')"
                           " || document.querySelector('.amber-message, .chat-error')", timeout=30000)
    page.wait_for_function("() => window.__vf.states.some(s => s.state === 'speaking')", timeout=30000)
    run.shot("speaking")
    page.wait_for_function("() => document.querySelector('.voice-pill')?.dataset.state === 'idle'", timeout=150000)
    vf = page.evaluate("() => window.__vf")
    speaks = run.sent("speak")
    sp = speaks[0] if speaks else {}
    size = None
    if sp:
        try:
            size = run.reqs[sp["id"]].sizes().get("responseBodySize")
        except Exception as exc:  # noqa: BLE001
            size = f"n/a ({exc})"
    engine_attr = page.evaluate("() => document.querySelector('.chat-composer')?.dataset.ttsEngine ?? null")
    plays_ok = [p for p in vf["plays"] if p.get("ok")]
    server_ok = sp.get("status") == 200 and isinstance(size, int) and size > 0 and bool(plays_ok)
    browser_ok = bool(vf["synth"])
    run.check("talkback spoke the reply", server_ok or browser_ok,
              f"/speak status={sp.get('status')} type={sp.get('content_type')} engine_header={sp.get('engine')} "
              f"bytes={size} audio.play ok={len(plays_ok)}/{len(vf['plays'])} "
              f"({[p.get('error') for p in vf['plays'] if p.get('ok') is False]}) browser_synth={len(vf['synth'])} "
              f"ui_engine={engine_attr}")
    states = [s["state"] for s in vf["states"]]
    run.check("pill went speaking -> idle", "speaking" in states and states[-1] == "idle", " -> ".join(map(str, states)))
    run.shot("final")


def scenario(run: Run, seconds: float) -> None:
    name, page = run.name, run.page
    page.wait_for_selector(".chat-composer", timeout=30000)
    speak_voice(run, seconds)
    t_finish = time.time()
    t_pending = finish(run, "enter" if name in ("A", "D1", "E1") else "click")
    run.check("finish ended listening promptly (not the 90 s cap)", t_pending - t_finish < 30,
              f"pending-send {t_pending - t_finish:.1f}s after finishing")
    run.page.wait_for_timeout(150)
    transcript = page.evaluate("() => document.querySelector('.voice-status-text')?.textContent ?? ''")
    run.shot("pending")
    text = transcript.split(" ", 1)[1].strip() if " " in transcript else ""
    focus = page.evaluate("() => document.activeElement?.className ?? ''")
    log(f"  [{name}] pending-send: {transcript!r} (focus: {focus!r})")
    run.check("transcript shown in the pending strip", bool(text), repr(transcript))

    if name in ("A", "B"):
        if name == "A":
            run.check("keyboard finish moves focus to the strip", "voice-status" in focus, focus)
        t = wait_chat_sent(run, 4.0)
        run.check("auto-sent ~2 s after pending-send", t is not None and 1.5 <= t - t_pending <= 3.5,
                  f"sent after {t - t_pending:.2f}s" if t else "not sent within 4 s")
        if name == "A" and t:
            check_focus_on_mic(run)
        if t:
            full_reply(run, text)
    elif name == "C":
        page.hover(".voice-status-text")
        page.wait_for_timeout(200)
        lbl = run.label()
        run.check("hover shows Paused ·", lbl.startswith("Paused ·"), repr(lbl))
        run.shot("paused-hover")
        page.wait_for_timeout(4000)
        run.check("nothing sent while hovered (4 s)", not run.sent("chat") and run.state() == "pending-send",
                  f"state={run.state()}")
        t_leave = time.time()
        page.mouse.move(5, 5)
        page.wait_for_timeout(100)
        lbl = run.label() if run.state() == "pending-send" else "(sent)"
        run.check("leaving resumes the countdown (label Sending…)", lbl.startswith("Sending…") or lbl == "(sent)", repr(lbl))
        t = wait_chat_sent(run, 4.0)
        run.check("sent ~2 s after the pointer left", t is not None and 0.5 <= t - t_leave <= 3.0,
                  f"sent {t - t_leave:.2f}s after leave" if t else "not sent within 4 s")
        if t:
            full_reply(run, text)
    elif name in ("D1", "D2"):
        t0 = time.time()
        if name == "D1":
            run.check("strip has focus", "voice-status" in focus, focus)
            page.keyboard.press("Enter")
        else:
            page.get_by_role("button", name="Send", exact=True).click()
        t = wait_chat_sent(run, 2.0)
        run.check("sent immediately", t is not None and t - t0 <= 1.0,
                  f"sent {t - t0:.2f}s after the action" if t else "not sent within 2 s")
        check_focus_on_mic(run)
        if t:
            full_reply(run, text)
    else:  # E1 / E2 / E3
        if name == "E1":
            page.keyboard.press("Escape")
        elif name == "E2":
            page.get_by_role("button", name="Cancel", exact=True).click()
        else:
            page.get_by_role("button", name="Edit", exact=True).click()
        page.wait_for_timeout(4000)
        run.check("nothing sent (4 s)", not run.sent("chat"), f"chat requests={len(run.sent('chat'))}")
        run.check("pill back to idle", run.state() == "idle", f"state={run.state()}")
        run.check("no user message", page.locator(".user-message").count() == 0)
        if name == "E3":
            draft = page.locator(".chat-composer textarea").input_value()
            run.check("Edit puts the transcript in the composer", draft.strip() == text, repr(draft))
            run.check("composer focused for editing",
                      page.evaluate("() => document.activeElement?.tagName") == "TEXTAREA")
        run.shot("final")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--wav", required=True, help="spoken question for the fake microphone (played once)")
    ap.add_argument("--out", default=str(ROOT / "var/voice-fix-evidence"))
    ap.add_argument("--url", help="drive an already running UI instead of starting the stack")
    ap.add_argument("--assistant-base-url", default="http://127.0.0.1:8791/v1")
    ap.add_argument("--assistant-model", default="claude-sonnet-5-5")
    ap.add_argument("--channel", default="chrome", help="playwright browser channel ('' for bundled Chromium)")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--only", default=",".join(ALL), help=f"comma-separated subset of {','.join(ALL)}")
    args = ap.parse_args()
    wav = Path(args.wav).resolve()
    seconds = wav_seconds(wav)
    out = Path(args.out) / time.strftime("run-%Y%m%d-%H%M%S")  # fresh per run; earlier evidence is kept
    out.mkdir(parents=True)
    names = [n.strip().upper() for n in args.only.split(",") if n.strip()]
    results: list[dict] = []

    with ExitStack() as cleanup:
        url = args.url or start_stack(args, cleanup)
        if not args.url:
            try:
                urllib.request.urlopen(args.assistant_base_url.rsplit("/v1", 1)[0], timeout=3)
            except urllib.error.HTTPError:
                pass  # the bridge answers 404/501 on GET /: it is up
            except OSError as exc:
                log(f"WARNING: assistant endpoint {args.assistant_base_url} is not reachable ({exc})")
        with sync_playwright() as pw:
            for name in names:
                sdir = out / name
                sdir.mkdir(parents=True)
                launch = dict(headless=not args.headed, args=[
                    "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                    f"--use-file-for-fake-audio-capture={wav}%noloop"])
                if args.channel:
                    launch["channel"] = args.channel
                browser = pw.chromium.launch(**launch)
                try:
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, permissions=["microphone"],
                                              locale="en-US", color_scheme="light")
                    ctx.add_init_script(INIT_JS)
                    page = ctx.new_page()
                    page.goto(url + "/", wait_until="load")
                    log(f"scenario {name}")
                    run = Run(page, sdir, name)
                    try:
                        scenario(run, seconds)
                    except Exception as exc:  # noqa: BLE001
                        run.check("scenario ran", False, f"{type(exc).__name__}: {str(exc)[:300]}")
                        log(traceback.format_exc())
                        try:
                            page.screenshot(path=str(sdir / "error.png"))
                        except Exception:  # noqa: BLE001
                            pass
                    vf = page.evaluate("() => window.__vf") if not page.is_closed() else {}
                    rec = {"scenario": name, "ok": run.ok, "checks": run.checks,
                           "network": [{k: v for k, v in e.items() if k != "id"} for e in run.net],
                           "pill_states": vf.get("states"), "audio_play": vf.get("plays"),
                           "browser_synth": vf.get("synth")}
                    (sdir / "log.json").write_text(json.dumps(rec, indent=2) + "\n")
                    results.append(rec)
                finally:
                    browser.close()

    lines = ["# Voice flow check", "", f"wav: {wav} ({seconds:.1f}s)  url: {args.url or 'started stack'}", ""]
    for r in results:
        lines.append(f"## {r['scenario']}: {'PASS' if r['ok'] else 'FAIL'}")
        lines += [f"- {'PASS' if c['ok'] else 'FAIL'} {c['check']}{': ' + c['detail'] if c['detail'] else ''}"
                  for c in r["checks"]]
        lines.append("")
    (out / "summary.md").write_text("\n".join(lines))
    ok = all(r["ok"] for r in results) and len(results) == len(names)
    log(f"{'ALL PASS' if ok else 'FAILURES'}: " + ", ".join(f"{r['scenario']}={'PASS' if r['ok'] else 'FAIL'}" for r in results)
        + f"  (evidence: {out})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
