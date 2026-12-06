"""Verify useVoiceSession and VoicePill end-to-end in Chromium against the running app.

Usage:
    uv run --no-project --with playwright python scripts/verify_voice_session.py \
        --url http://127.0.0.1:5413 \
        --out docs/design/assistant-redesign/evidence/voice \
        --audio var/voice_sample.wav
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright
from brand import PRODUCT_NAME

STATES = [
    "idle",
    "listening",
    "transcribing",
    "pending-send",
    "speaking",
    "error",
    "denied",
]


def ensure_audio_fixture(audio_path: Path) -> Path:
    if audio_path.exists():
        return audio_path
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    raw_aiff = audio_path.with_suffix(".raw.aiff")
    if shutil.which("say") and shutil.which("ffmpeg"):
        subprocess.run(
            [
                "say",
                "-v",
                "Samantha",
                "-o",
                str(raw_aiff),
                "Summarize the open bid requests for Alpha.",
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw_aiff),
                "-af",
                "adelay=300|300,apad=pad_dur=2.5",
                "-ar",
                "48000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(audio_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raw_aiff.unlink(missing_ok=True)
        return audio_path
    raise FileNotFoundError(
        f"Audio fixture not found at {audio_path} and say/ffmpeg unavailable to generate one."
    )


def mount_voice_harness_script() -> str:
    return r"""
    async () => {
      const React = (await import('/node_modules/.vite/deps/react.js')).default;
      const ReactDOMClient = (await import('/node_modules/.vite/deps/react-dom_client.js')).default;
      const { useVoiceSession } = await import('/src/conversation/useVoiceSession.ts');
      const { VoicePill } = await import('/src/conversation/VoicePill.tsx');
      const { authHeaders } = await import('/src/api.ts');

      // SHIM: Controlled window.speechSynthesis test double that records all speak/cancel calls.
      const synthCalls = [];
      let activeUtterance = null;
      window.__voiceSynthShim = {
        isShim: true,
        calls: synthCalls,
        finishCurrent: () => {
          const u = activeUtterance;
          activeUtterance = null;
          window.speechSynthesis.speaking = false;
          if (u && typeof u.onend === 'function') u.onend(new Event('end'));
        },
      };
      Object.defineProperty(window, 'speechSynthesis', {
        configurable: true,
        writable: true,
        value: {
          speaking: false,
          pending: false,
          paused: false,
          getVoices: () => [
            { name: 'Samantha (Enhanced)', lang: 'en-US', default: true, localService: true, voiceURI: 'samantha' },
          ],
          speak: (utterance) => {
            window.speechSynthesis.speaking = true;
            activeUtterance = utterance;
            synthCalls.push({
              type: 'speak',
              text: utterance.text,
              lang: utterance.lang,
              voice: utterance.voice ? utterance.voice.name : null,
            });
          },
          cancel: () => {
            window.speechSynthesis.speaking = false;
            activeUtterance = null;
            synthCalls.push({ type: 'cancel' });
          },
        },
      });

      const host = document.createElement('div');
      host.id = 'voice-verify-harness';
      host.style.cssText = [
        'position: fixed',
        'inset: 0',
        'z-index: 9999',
        'background: #f1f2ef',
        'color: #29464e',
        'padding: 32px',
        'overflow: auto',
        'font-family: Inter, -apple-system, BlinkMacSystemFont, sans-serif',
      ].join(';');
      document.body.appendChild(host);

      window.__voiceSends = [];
      window.__voiceApi = null;

      async function realTranscribe(blob) {
        const mime = (blob.type || 'audio/webm').split(';')[0];
        const ext = mime.includes('ogg') ? 'ogg' : mime.includes('mp4') ? 'mp4' : 'webm';
        const form = new FormData();
        form.append('file', blob, 'voice.' + ext);
        const res = await fetch('/api/assistant/transcribe', {
          method: 'POST',
          headers: authHeaders({ Accept: 'application/json' }),
          body: form,
        });
        const body = await res.json();
        if (!res.ok || !body || typeof body.text !== 'string') {
          throw new Error(body?.error?.message || 'Transcription failed');
        }
        return body.text;
      }

      const STATES = ['idle', 'listening', 'transcribing', 'pending-send', 'speaking', 'error', 'denied'];

      function Harness() {
        const session = useVoiceSession({
          transcribe: realTranscribe,
          onSend: (text) => {
            window.__voiceSends.push(text);
          },
          silenceMs: 1200,
          autoSendDelayMs: 2000,
          maxMs: 90000,
        });

        window.__voiceApi = session;

        const onActivate = () => {
          if (session.state === 'idle' || session.state === 'error' || session.state === 'denied') {
            session.start();
          } else if (session.state === 'listening') {
            session.stop();
          } else if (session.state === 'pending-send') {
            session.cancelPending();
          } else if (session.state === 'speaking') {
            session.stopSpeaking();
          }
        };

        return React.createElement(
          'div',
          { style: { maxWidth: '1320px', margin: '0 auto', display: 'grid', gap: '28px' } },
          React.createElement(
            'section',
            {
              id: 'live-voice-panel',
              style: {
                background: 'linear-gradient(140deg, #eef5f4, #f9fcfa)',
                border: '1px solid #c4d6d9',
                borderRadius: '24px',
                padding: '44px 24px 24px',
                display: 'grid',
                gap: '16px',
                justifyItems: 'center',
              },
            },
            React.createElement('h2', { style: { margin: 0, fontSize: '16px' } }, 'Live Voice Session'),
            React.createElement(
              'form',
              {
                className: 'chat-composer',
                onSubmit: (e) => e.preventDefault(),
                style: {
                  width: 'min(100%, 640px)',
                  position: 'relative',
                  background: '#dfebe5',
                  border: '1px solid #afc6bb',
                  borderRadius: '30px',
                  padding: '26px 14px 12px 18px',
                },
              },
              React.createElement(VoicePill, {
                state: session.state,
                level: session.level,
                size: 'gem',
                onActivate,
                onStop: () => session.stop(),
              }),
              React.createElement('textarea', {
                rows: 1,
                readOnly: true,
                placeholder: 'Message Tern…',
                style: {
                  width: '100%',
                  minHeight: '44px',
                  border: 0,
                  background: 'transparent',
                  resize: 'none',
                  outline: 'none',
                },
              }),
              React.createElement(
                'div',
                { style: { display: 'flex', justifyContent: 'flex-end', marginTop: '4px' } },
                React.createElement(
                  'button',
                  {
                    type: 'button',
                    disabled: true,
                    'aria-label': 'Send message',
                    style: {
                      width: '44px',
                      height: '44px',
                      borderRadius: '999px',
                      border: '1px solid #82a09b',
                      background: '#98b4af',
                      color: '#fff',
                    },
                  },
                  '↑',
                ),
              ),
            ),
            React.createElement(
              'div',
              {
                id: 'live-meta',
                style: { fontSize: '13px', color: '#53656b', display: 'flex', gap: '14px', alignItems: 'center' },
              },
              React.createElement('span', { id: 'live-state' }, session.state),
              React.createElement('span', { id: 'live-level' }, session.level.toFixed(4)),
              React.createElement('span', { id: 'live-muted' }, session.muted ? 'muted' : 'unmuted'),
            ),
            session.state === 'pending-send'
              ? React.createElement(
                  'div',
                  {
                    id: 'pending-window',
                    style: {
                      display: 'flex',
                      alignItems: 'center',
                      gap: '10px',
                      padding: '10px 14px',
                      borderRadius: '14px',
                      background: '#e9f1f0',
                      border: '1px solid #c4d6d9',
                    },
                  },
                  React.createElement('span', { id: 'pending-text' }, 'Sending… ' + session.pendingText),
                  React.createElement(
                    'button',
                    { id: 'pending-cancel', type: 'button', onClick: () => session.cancelPending() },
                    'Cancel',
                  ),
                  React.createElement(
                    'button',
                    {
                      id: 'pending-edit',
                      type: 'button',
                      onClick: () => {
                        window.__editedText = session.takePendingForEdit();
                      },
                    },
                    'Edit',
                  ),
                )
              : null,
            session.error
              ? React.createElement('div', { id: 'live-error', role: 'alert' }, session.error)
              : null,
          ),
          React.createElement(
            'section',
            {
              id: 'pill-gallery',
              style: {
                background: '#f8f9f6',
                border: '1px solid #dde3e0',
                borderRadius: '24px',
                padding: '24px',
                display: 'grid',
                gap: '20px',
              },
            },
            React.createElement('h2', { style: { margin: 0, fontSize: '16px' } }, 'VoicePill Gem & Covered States'),
            React.createElement(
              'div',
              {
                id: 'gallery-grid',
                style: {
                  display: 'grid',
                  gridTemplateColumns: 'repeat(4, minmax(220px, 1fr))',
                  gap: '18px',
                  alignItems: 'start',
                },
              },
              STATES.map((st) =>
                React.createElement(
                  'div',
                  {
                    key: st,
                    className: 'gallery-cell',
                    'data-gallery-state': st,
                    style: {
                      display: 'grid',
                      gap: '18px',
                      justifyItems: 'center',
                      padding: '16px 14px 18px',
                      borderRadius: '16px',
                      background: '#f1f4f3',
                    },
                  },
                  React.createElement('span', { style: { fontSize: '12px', fontWeight: 600 } }, st),
                  React.createElement(
                    'div',
                    {
                      'data-shot': 'gem-' + st,
                      style: {
                        width: '100%',
                        paddingTop: '28px',
                      },
                    },
                    React.createElement(
                      'div',
                      {
                        className: 'chat-composer',
                        style: {
                          position: 'relative',
                          width: '100%',
                          minHeight: '84px',
                          background: '#dfebe5',
                          border: '1px solid #afc6bb',
                          borderRadius: '28px',
                          padding: '24px 14px 12px',
                        },
                      },
                      React.createElement(VoicePill, {
                        state: st,
                        level: st === 'listening' ? 0.62 : 0,
                        size: 'gem',
                        onActivate: () => {},
                        onStop: () => {},
                      }),
                    ),
                  ),
                ),
              ),
            ),
          ),
        );
      }

      const root = ReactDOMClient.createRoot(host);
      root.render(React.createElement(Harness));
      return { mounted: true };
    }
    """


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:5413")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("docs/design/assistant-redesign/evidence/voice"),
    )
    parser.add_argument("--audio", type=Path, default=Path("var/voice_sample.wav"))
    args = parser.parse_args()

    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
    args.out.mkdir(parents=True, exist_ok=True)
    audio_file = ensure_audio_fixture(args.audio).resolve()

    checks: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            args=[
                "--no-sandbox",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={audio_file}",
            ]
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            permissions=["microphone"],
        )
        context.add_init_script(
            """
            window.__amberStreams = [];
            const origGetUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            navigator.mediaDevices.getUserMedia = async (...args) => {
              const stream = await origGetUserMedia(...args);
              window.__amberStreams.push(stream);
              return stream;
            };
            """
        )
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(args.url)
        mounted = page.evaluate(mount_voice_harness_script())
        assert mounted["mounted"] is True

        live_panel = page.locator("#live-voice-panel")
        live_pill = live_panel.locator(".voice-pill")
        live_gem_btn = live_pill.locator("button.voice-gem-button")
        expect(live_pill).to_be_visible()
        expect(live_pill).to_have_attribute("data-state", "idle")
        expect(live_pill).to_have_attribute("data-covered", "false")
        assert live_gem_btn.get_attribute("aria-label") == f"Talk to {PRODUCT_NAME}"
        assert "dictate" not in (live_pill.inner_text() or "").lower()
        assert "dictate" not in (live_gem_btn.get_attribute("aria-label") or "").lower()

        # Verify gem dimensions and top-edge alignment
        gem_box = live_pill.bounding_box()
        comp_box = live_panel.locator(".chat-composer").bounding_box()
        assert gem_box and 44 <= gem_box["width"] <= 52 and 44 <= gem_box["height"] <= 52, gem_box
        assert comp_box and abs((gem_box["x"] + gem_box["width"] / 2) - (comp_box["x"] + comp_box["width"] / 2)) <= 2, (gem_box, comp_box)
        assert abs((gem_box["y"] + gem_box["height"] / 2) - comp_box["y"]) <= 2, (gem_box, comp_box)
        checks.append(
            f"VoicePill gem dimensions verified: {gem_box['width']}x{gem_box['height']} centered on composer top edge; no Dictate text"
        )

        # Capture all 7 state screenshots (gallery + individual state shots)
        gallery = page.locator("#pill-gallery")
        gallery.screenshot(path=str(args.out / "voice-pill-gallery.png"))
        for st in STATES:
            page.locator(f"[data-shot='gem-{st}']").screenshot(
                path=str(args.out / f"gem-{st}.png")
            )

        # Keyboard focus & Space activation check -> Stop button gets focus when covered
        live_gem_btn.focus()
        page.screenshot(path=str(args.out / "hero-focus-ring.png"))
        page.keyboard.press("Space")
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        expect(live_pill).to_have_attribute("data-covered", "true")
        expect(live_pill.locator("button.voice-cover-stop")).to_be_focused()
        checks.append("VoicePill keyboard focus ring and Space activation enter covered listening and focus Stop")

        # 1) Assert level > 0 while speaking into fake mic
        levels: list[float] = []
        for _ in range(30):
            page.wait_for_timeout(120)
            lvl = float(live_pill.get_attribute("data-level") or "0")
            levels.append(lvl)
            if lvl > 0.05:
                break
        assert max(levels) > 0.0, f"Expected live RMS level > 0 while speaking, got {levels}"
        live_panel.screenshot(path=str(args.out / "live-listening.png"))
        checks.append(f"Live AnalyserNode RMS level > 0 while speaking (max={max(levels):.4f})")

        # 2) Assert auto-send happens after 1200ms silence, with pending window visible for 2000ms and gem shrunk back
        expect(live_pill).to_have_attribute("data-state", "pending-send", timeout=30000)
        expect(live_pill).to_have_attribute("data-covered", "false")
        expect(page.locator("#pending-window")).to_be_visible()
        pending_text = page.locator("#pending-text").inner_text()
        assert len(pending_text.replace("Sending…", "").strip()) > 0, pending_text
        live_panel.screenshot(path=str(args.out / "live-pending-send.png"))

        sends_before = page.evaluate("window.__voiceSends.length")
        assert sends_before == 0, "Should not send before 2000ms pending window expires"

        page.wait_for_timeout(2400)
        sends_after = page.evaluate("window.__voiceSends")
        assert len(sends_after) == 1 and len(sends_after[0].strip()) > 0, sends_after
        expect(live_pill).to_have_attribute("data-state", "idle")
        checks.append(
            f"Hands-free VAD end-of-turn -> real /api/assistant/transcribe -> visible 2000ms pending-send (gem shrunk) -> auto-send ({sends_after[0]!r})"
        )

        # 3) Assert cancel prevents the send
        live_gem_btn.click()
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        expect(live_pill).to_have_attribute("data-state", "pending-send", timeout=30000)
        expect(page.locator("#pending-cancel")).to_be_visible()
        page.locator("#pending-cancel").click()
        expect(live_pill).to_have_attribute("data-state", "idle")
        page.wait_for_timeout(2400)
        sends_after_cancel = page.evaluate("window.__voiceSends")
        assert len(sends_after_cancel) == 1, f"Cancel failed to prevent send: {sends_after_cancel}"
        checks.append("cancelPending() aborts pending-send and prevents onSend")

        # 3b) Assert takePendingForEdit() returns text without sending
        live_gem_btn.click()
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        expect(live_pill).to_have_attribute("data-state", "pending-send", timeout=30000)
        expect(page.locator("#pending-edit")).to_be_visible()
        page.locator("#pending-edit").click()
        expect(live_pill).to_have_attribute("data-state", "idle")
        edited_text = page.evaluate("window.__editedText")
        assert isinstance(edited_text, str) and len(edited_text.strip()) > 0, edited_text
        page.wait_for_timeout(2400)
        assert len(page.evaluate("window.__voiceSends")) == 1, "takePendingForEdit() must not send"
        checks.append(f"takePendingForEdit() returns pendingText ({edited_text!r}) without sending")

        # 4) Assert mic track is ended while speak() runs (using clearly labeled speechSynthesis shim) and gem stays small
        live_gem_btn.click()
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        has_live_track = page.evaluate(
            "window.__amberStreams.some(s => s.getTracks().some(t => t.readyState === 'live'))"
        )
        assert has_live_track, "Expected an active live mic track while listening"

        page.evaluate("window.__voiceApi.speak('Alpha review is waiting on your approval.')")
        expect(live_pill).to_have_attribute("data-state", "speaking", timeout=5000)
        expect(live_pill).to_have_attribute("data-covered", "false")
        tracks_ended_during_speak = page.evaluate(
            "window.__amberStreams.every(s => s.getTracks().every(t => t.readyState === 'ended'))"
        )
        assert tracks_ended_during_speak, "Mic tracks MUST all be ended while speak() runs"
        synth_calls = page.evaluate("window.__voiceSynthShim.calls")
        assert any(c["type"] == "speak" and "Alpha review" in c["text"] for c in synth_calls), synth_calls
        checks.append(
            "speak() stops capture first (all mic tracks ended while speaking, gem stays small) via labeled speechSynthesis shim"
        )

        # Finish speech -> hands-free session resumes listening
        page.evaluate("window.__voiceSynthShim.finishCurrent()")
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        has_resumed_live = page.evaluate(
            "window.__amberStreams.at(-1).getTracks().some(t => t.readyState === 'live')"
        )
        assert has_resumed_live, "Hands-free session should resume listening after speech ends"
        checks.append("Hands-free session resumes listening after speak() completes")

        # 5) Assert tracks stop after stop()
        page.evaluate("window.__voiceApi.stop()")
        expect(live_pill).to_have_attribute("data-state", "idle", timeout=5000)
        tracks_ended_after_stop = page.evaluate(
            "window.__amberStreams.every(s => s.getTracks().every(t => t.readyState === 'ended'))"
        )
        assert tracks_ended_after_stop, "All mic tracks must be ended after stop()"
        checks.append("All MediaStream tracks ended after stop()")

        # 6) Muted flag skips speaking, stopSpeaking cancels
        page.evaluate("window.__voiceApi.setMuted(true)")
        calls_before_muted = page.evaluate("window.__voiceSynthShim.calls.length")
        page.evaluate("window.__voiceApi.speak('Should be skipped because muted.')")
        calls_after_muted = page.evaluate("window.__voiceSynthShim.calls.length")
        assert calls_after_muted == calls_before_muted, "muted=true must skip speechSynthesis.speak"
        page.evaluate("window.__voiceApi.setMuted(false)")
        page.evaluate("window.__voiceApi.speak('Speak then cancel.')")
        expect(live_pill).to_have_attribute("data-state", "speaking", timeout=5000)
        page.evaluate("window.__voiceApi.stopSpeaking()")
        expect(live_pill).to_have_attribute("data-state", "idle", timeout=5000)
        checks.append("muted skips speaking and stopSpeaking() cancels cleanly")

        # Reduced motion check
        page.emulate_media(reduced_motion="reduce")
        page.wait_for_timeout(150)
        gallery.screenshot(path=str(args.out / "voice-pill-reduced-motion.png"))
        assert not page_errors, page_errors
        browser.close()

        # 7) Permission denied maps to state 'denied' (no --use-fake-ui-for-media-stream)
        denied_browser = pw.chromium.launch(
            args=["--no-sandbox", "--use-fake-device-for-media-stream"]
        )
        denied_context = denied_browser.new_context()
        denied_page = denied_context.new_page()
        denied_page.goto(args.url)
        cdp = denied_browser.new_browser_cdp_session()
        contexts = cdp.send("Target.getBrowserContexts")["browserContextIds"]
        cdp.send(
            "Browser.setPermission",
            {
                "browserContextId": contexts[0],
                "permission": {"name": "microphone"},
                "setting": "denied",
                "origin": args.url,
            },
        )
        denied_page.evaluate(mount_voice_harness_script())
        denied_pill = denied_page.locator("#live-voice-panel .voice-pill")
        denied_pill.locator("button.voice-gem-button").click()
        expect(denied_pill).to_have_attribute("data-state", "denied", timeout=10000)
        denied_browser.close()
        checks.append("Microphone permission denial maps to state 'denied'")

    report = {"checks": checks, "browser_errors": page_errors}
    (args.out / "voice-verification.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
