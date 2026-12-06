"""Verify VoicePill motion feedback with real fake-microphone audio in Playwright Chromium.

Usage:
    uv run --no-project --with playwright --with pillow --with numpy python scripts/verify_voice_pill_motion.py \
        --url http://127.0.0.1:5703 \
        --out docs/design/assistant-redesign/evidence/pill2 \
        --audio var/voice_pill_motion.wav
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brand import PRODUCT_NAME  # noqa: E402


def ensure_speech_wav(audio_path: Path) -> Path:
    """Create a deterministic WAV with leading silence, Samantha speech, and trailing silence."""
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
                "Amber please summarize the open bid requests for Alpha switchgear right now.",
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
                "adelay=1800,apad=pad_dur=2.0",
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
    if audio_path.exists():
        return audio_path
    raise FileNotFoundError(
        f"Audio fixture not found at {audio_path} and macOS say/ffmpeg unavailable."
    )


def mean_pixel_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    a = np.asarray(img_a.convert("RGB"), dtype=np.float32)
    b = np.asarray(img_b.convert("RGB"), dtype=np.float32)
    if a.shape != b.shape:
        b = np.asarray(img_b.convert("RGB").resize(img_a.size), dtype=np.float32)
    return float(np.mean(np.abs(a - b)))


def consecutive_diffs(frames: list[Image.Image]) -> list[float]:
    return [mean_pixel_diff(frames[i], frames[i + 1]) for i in range(len(frames) - 1)]


def grab_image(locator) -> Image.Image:
    return Image.open(io.BytesIO(locator.screenshot())).convert("RGB")


def grab_padded_image(
    page,
    locator,
    pad_x: int | None = None,
    pad_top: int | None = None,
    pad_bottom: int | None = None,
) -> Image.Image:
    box = locator.bounding_box()
    assert box is not None
    is_hero = box["height"] > 50
    px = pad_x if pad_x is not None else (10 if is_hero else 6)
    pt = pad_top if pad_top is not None else (10 if is_hero else 6)
    pb = pad_bottom if pad_bottom is not None else (6 if is_hero else 6)
    clip = {
        "x": max(0.0, box["x"] - px),
        "y": max(0.0, box["y"] - pt),
        "width": box["width"] + px * 2,
        "height": box["height"] + pt + pb,
    }
    return Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")


def mount_motion_harness_script() -> str:
    return r"""
    async () => {
      const React = (await import('/node_modules/.vite/deps/react.js')).default;
      const ReactDOMClient = (await import('/node_modules/.vite/deps/react-dom_client.js')).default;
      const { useVoiceSession } = await import('/src/conversation/useVoiceSession.ts');
      const { VoicePill } = await import('/src/conversation/VoicePill.tsx');
      const { authHeaders } = await import('/src/api.ts');

      // Controlled speechSynthesis double so speaking state can be driven deterministically.
      window.__voiceSynthShim = {
        finishCurrent: () => {},
      };
      let activeUtterance = null;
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
            window.__voiceSynthShim.finishCurrent = () => {
              const u = activeUtterance;
              activeUtterance = null;
              window.speechSynthesis.speaking = false;
              if (u && typeof u.onend === 'function') u.onend(new Event('end'));
            };
          },
          cancel: () => {
            window.speechSynthesis.speaking = false;
            activeUtterance = null;
          },
        },
      });

      const host = document.createElement('div');
      host.id = 'pill-motion-harness';
      host.style.cssText = [
        'position: fixed',
        'inset: 0',
        'z-index: 9999',
        'background: #f1f2ef',
        'color: #29464e',
        'padding: 32px',
        'display: grid',
        'gap: 24px',
        'align-content: start',
        'font-family: Inter, -apple-system, BlinkMacSystemFont, sans-serif',
      ].join(';');
      document.body.appendChild(host);

      // Force WebGL off only inside the dedicated CSS-fallback container to verify CSS fallback reaction.
      const origGetContext = HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext = function (type, ...args) {
        if (this.closest('#css-fallback-box') && (type === 'webgl' || type === 'experimental-webgl')) {
          return null;
        }
        return origGetContext.call(this, type, ...args);
      };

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
        return typeof body?.text === 'string' ? body.text : 'Alpha switchgear';
      }

      window.__pillRenderCounts = { hero: 0, compact: 0, fallback: 0 };

      function Harness() {
        const session = useVoiceSession({
          transcribe: realTranscribe,
          onSend: () => {},
          silenceMs: 1200,
          autoSendDelayMs: 2500,
          maxMs: 90000,
        });
        window.__voiceApi = session;
        const [steadyLevel, setSteadyLevel] = React.useState(0.65);
        window.__setSteadyLevel = setSteadyLevel;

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

        const composerStyle = {
          position: 'relative',
          width: '540px',
          minHeight: '112px',
          background: '#dfebe5',
          border: '1px solid #afc6bb',
          borderRadius: '30px',
          padding: '26px 14px 12px 18px',
        };

        return React.createElement(
          'div',
          { style: { display: 'grid', gap: '24px', justifyItems: 'start' } },
          React.createElement(
            'div',
            { style: { display: 'flex', gap: '32px', alignItems: 'center', flexWrap: 'wrap' } },
            React.createElement(
              'div',
              { id: 'hero-box', style: { padding: '38px 28px 24px', background: '#f7faf8', borderRadius: '20px' } },
              React.createElement(
                'div',
                { className: 'chat-composer', style: composerStyle },
                React.createElement(VoicePill, {
                  size: 'gem',
                  state: session.state,
                  level: session.level,
                  onActivate,
                  onStop: () => session.stop(),
                }),
              ),
            ),
            React.createElement(
              'div',
              { id: 'css-fallback-box', style: { padding: '38px 28px 24px', background: '#f7faf8', borderRadius: '20px' } },
              React.createElement(
                'div',
                { className: 'chat-composer', style: composerStyle },
                React.createElement(VoicePill, {
                  size: 'gem',
                  state: session.state,
                  level: session.level,
                  onActivate,
                  onStop: () => session.stop(),
                }),
              ),
            ),
          ),
          React.createElement(
            'div',
            { id: 'steady-listening-box', style: { padding: '24px', background: '#f7faf8', borderRadius: '20px', display: 'flex', gap: '24px', alignItems: 'center', flexWrap: 'wrap' } },
            React.createElement(
              'div',
              { className: 'chat-composer', style: { ...composerStyle, width: '420px' } },
              React.createElement(VoicePill, {
                size: 'gem',
                state: 'listening',
                covered: true,
                level: steadyLevel,
                onActivate: () => {},
                onStop: () => {},
              }),
            ),
            React.createElement(
              'div',
              { className: 'chat-composer', style: { ...composerStyle, width: '420px' } },
              React.createElement(VoicePill, {
                size: 'gem',
                state: 'listening',
                covered: true,
                level: 0,
                onActivate: () => {},
                onStop: () => {},
              }),
            ),
          ),
        );
      }

      ReactDOMClient.createRoot(host).render(React.createElement(Harness));
      return { mounted: true };
    }
    """


def build_sprite_sheet(tiles: list[tuple[str, Image.Image]], out_path: Path) -> None:
    cols = 4
    pad = 16
    label_h = 26
    cell_w = max(img.width for _, img in tiles) + 20
    cell_h = max(img.height for _, img in tiles) + label_h + 12
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell_w + pad * 2, rows * cell_h + pad * 2), (244, 246, 244))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, img) in enumerate(tiles):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * cell_w
        y0 = pad + r * cell_h
        draw.text((x0 + 6, y0 + 4), label, fill=(36, 56, 62))
        px = x0 + (cell_w - img.width) // 2
        py = y0 + label_h + (cell_h - label_h - img.height) // 2
        sheet.paste(img, (px, py))

    sheet.save(out_path)


def build_gif(frames: list[Image.Image], out_path: Path, duration_ms: int = 150) -> None:
    if not frames:
        return
    base_size = frames[0].size
    rgb_frames = [
        f.convert("RGB") if f.size == base_size else f.convert("RGB").resize(base_size)
        for f in frames
    ]
    rgb_frames[0].save(
        out_path,
        save_all=True,
        append_images=rgb_frames[1:],
        duration=duration_ms,
        loop=0,
    )


def sample_interval(page, locators: dict[str, object], count: int, interval_ms: int = 150):
    samples: list[dict] = []
    for _ in range(count):
        t0 = time.monotonic()
        entry: dict[str, object] = {"images": {}}
        first_loc = next(iter(locators.values()))
        entry["state"] = first_loc.get_attribute("data-state")
        entry["level"] = float(first_loc.get_attribute("data-level") or "0")
        entry["css_level"] = first_loc.evaluate("el => el.style.getPropertyValue('--voice-level')")
        for name, loc in locators.items():
            entry["images"][name] = grab_image(loc)
        samples.append(entry)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if interval_ms - elapsed_ms > 2:
            page.wait_for_timeout(int(interval_ms - elapsed_ms))
    return samples


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:5703")
    parser.add_argument("--out", type=Path, default=Path("docs/design/assistant-redesign/evidence/pill2"))
    parser.add_argument("--audio", type=Path, default=Path("var/voice_pill_motion.wav"))
    args = parser.parse_args()

    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
    args.out.mkdir(parents=True, exist_ok=True)
    audio_file = ensure_speech_wav(args.audio).resolve()

    summary: dict[str, object] = {"url": args.url, "audio": str(audio_file)}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            args=[
                "--no-sandbox",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={audio_file}",
            ]
        )

        # ---- 1) Normal motion: gem/covered, CSS fallback with real mic audio ----
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        page = ctx.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(args.url)
        page.evaluate(mount_motion_harness_script())

        hero_pill = page.locator("#hero-box .voice-pill")
        hero_btn = hero_pill.locator("button.voice-gem-button")
        fallback_pill = page.locator("#css-fallback-box .voice-pill")
        expect(hero_pill).to_be_visible()
        expect(fallback_pill).to_have_class(r"voice-pill voice-pill--gem voice-pill--css-fallback")
        assert hero_btn.get_attribute("aria-label") == f"Talk to {PRODUCT_NAME}"

        # Idle frames (every 150ms)
        idle_samples = sample_interval(
            page,
            {"hero": hero_pill, "fallback": fallback_pill},
            count=5,
            interval_ms=150,
        )
        hero_idle_diffs = consecutive_diffs([s["images"]["hero"] for s in idle_samples])
        fallback_idle_diffs = consecutive_diffs([s["images"]["fallback"] for s in idle_samples])
        assert max(hero_idle_diffs) < 0.25, f"Idle gem should be static, got {hero_idle_diffs}"
        assert max(fallback_idle_diffs) < 0.25, f"Idle CSS fallback gem should be static, got {fallback_idle_diffs}"

        # Start voice, wait for 560ms grow settle, then sample through silence -> speech -> silence
        hero_btn.click()
        expect(hero_pill).to_have_attribute("data-state", "listening", timeout=10000)
        expect(hero_pill).to_have_attribute("data-covered", "true")
        page.wait_for_timeout(620)

        listen_samples: list[dict] = []
        for _ in range(58):
            st = hero_pill.get_attribute("data-state")
            if st != "listening":
                break
            t0 = time.monotonic()
            lvl = float(hero_pill.get_attribute("data-level") or "0")
            imgs = {
                "hero": grab_image(hero_pill),
                "fallback": grab_image(fallback_pill),
            }
            if hero_pill.get_attribute("data-state") != "listening":
                break
            listen_samples.append(
                {
                    "t_ms": round(len(listen_samples) * 150),
                    "state": st,
                    "level": lvl,
                    "images": imgs,
                }
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if 150 - elapsed_ms > 2:
                page.wait_for_timeout(int(150 - elapsed_ms))

        # Partition contiguous silence vs speech frames
        silence_indices = [i for i, s in enumerate(listen_samples) if s["level"] < 0.025]
        speech_indices = [i for i, s in enumerate(listen_samples) if s["level"] >= 0.14]
        assert len(silence_indices) >= 3, f"Need >=3 silence frames, got {len(silence_indices)} ({[s['level'] for s in listen_samples]})"
        assert len(speech_indices) >= 8, f"Need >=8 speech frames, got {len(speech_indices)} ({[s['level'] for s in listen_samples]})"

        def consecutive_pair_diffs(key: str, indices: list[int]) -> list[float]:
            diffs: list[float] = []
            for a_idx, b_idx in zip(indices, indices[1:]):
                if b_idx == a_idx + 1:
                    diffs.append(mean_pixel_diff(listen_samples[a_idx]["images"][key], listen_samples[b_idx]["images"][key]))
            return diffs

        hero_sil_diffs = consecutive_pair_diffs("hero", silence_indices)
        hero_sp_diffs = consecutive_pair_diffs("hero", speech_indices)
        fallback_sil_diffs = consecutive_pair_diffs("fallback", silence_indices)
        fallback_sp_diffs = consecutive_pair_diffs("fallback", speech_indices)

        assert hero_sil_diffs and hero_sp_diffs, (hero_sil_diffs, hero_sp_diffs)
        hero_sil_mean = float(np.mean(hero_sil_diffs))
        hero_sp_mean = float(np.mean(hero_sp_diffs))
        fallback_sil_mean = float(np.mean(fallback_sil_diffs))
        fallback_sp_mean = float(np.mean(fallback_sp_diffs))
        hero_ratio = hero_sp_mean / max(hero_sil_mean, 1e-4)
        fallback_ratio = fallback_sp_mean / max(fallback_sil_mean, 1e-4)
        print(
            json.dumps(
                {
                    "covered_webgl": {"sil": round(hero_sil_mean, 4), "sp": round(hero_sp_mean, 4), "ratio": round(hero_ratio, 2)},
                    "covered_fallback": {"sil": round(fallback_sil_mean, 4), "sp": round(fallback_sp_mean, 4), "ratio": round(fallback_ratio, 2)},
                    "levels": [round(s["level"], 3) for s in listen_samples],
                }
            ),
            flush=True,
        )

        # Silence is alive (calm drift > 0), and speech-to-silence diff ratio is at least 3x
        assert hero_sil_mean > 0.05, f"Covered silence should show calm slow drift (>0.05), got {hero_sil_mean:.4f}"
        assert hero_ratio >= 3.0 and hero_sp_mean > 1.2, (
            f"Covered speech/silence ratio ({hero_ratio:.2f}x, sp={hero_sp_mean:.4f}, sil={hero_sil_mean:.4f}) must be >= 3x"
        )
        assert fallback_sil_mean > 0.04, f"CSS fallback silence should drift, got {fallback_sil_mean:.4f}"
        assert fallback_ratio >= 1.5 and fallback_sp_mean > 0.5, (
            f"CSS fallback speech motion ({fallback_sp_mean:.4f}) must exceed silence ({fallback_sil_mean:.4f})"
        )

        # Capture pending-send & speaking states (both shrunk back to small gem)
        expect(hero_pill).to_have_attribute("data-state", "pending-send", timeout=15000)
        expect(hero_pill).to_have_attribute("data-covered", "false")
        page.wait_for_timeout(540)
        pending_samples = sample_interval(page, {"hero": hero_pill}, count=4, interval_ms=150)
        pending_mean = float(np.mean(consecutive_diffs([s["images"]["hero"] for s in pending_samples])))
        assert pending_mean > 0.05, f"Pending-send gem shimmer should animate gently, got {pending_mean:.4f}"

        page.evaluate("window.__voiceApi.speak('Alpha switchgear bid review is ready.')")
        expect(hero_pill).to_have_attribute("data-state", "speaking", timeout=5000)
        expect(hero_pill).to_have_attribute("data-covered", "false")
        speaking_samples = sample_interval(page, {"hero": hero_pill}, count=6, interval_ms=150)
        speaking_mean = float(np.mean(consecutive_diffs([s["images"]["hero"] for s in speaking_samples])))
        assert speaking_mean > 0.25, f"Speaking gem should have clear rhythmic cadence, got {speaking_mean:.4f}"
        page.evaluate("window.__voiceApi.stop()")

        gif_frames = (
            [idle_samples[0]["images"]["hero"]] * 3
            + [s["images"]["hero"] for s in listen_samples[:28]]
            + [s["images"]["hero"] for s in speaking_samples]
        )
        build_gif(gif_frames, args.out / "gem-listening-flow.gif", duration_ms=150)

        # Re-open brief listening on fallback for padded speech capture
        hero_btn.click()
        expect(hero_pill).to_have_attribute("data-state", "listening", timeout=10000)
        page.wait_for_timeout(620)
        page.wait_for_function(
            "() => parseFloat(document.querySelector('#css-fallback-box .voice-pill')?.dataset.level || '0') >= 0.35",
            polling="raf",
            timeout=10000,
        )
        css_fb_speech_img = grab_padded_image(page, fallback_pill)
        css_fb_speech_img.save(args.out / "css-fallback-speech.png")
        page.evaluate("window.__voiceApi.stop()")

        assert not page_errors, page_errors
        ctx.close()

        # ---- 2) Reduced motion emulated ----
        rctx = browser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        rctx.emulate_media(reduced_motion="reduce") if hasattr(rctx, "emulate_media") else None
        rpage = rctx.new_page()
        rpage.emulate_media(reduced_motion="reduce")
        rerrors: list[str] = []
        rpage.on("pageerror", lambda err: rerrors.append(str(err)))
        rpage.goto(args.url)
        rpage.evaluate(mount_motion_harness_script())

        r_hero = rpage.locator("#hero-box .voice-pill")
        r_hero_btn = r_hero.locator("button.voice-gem-button")
        r_steady_loud = rpage.locator("#steady-listening-box .voice-pill").nth(0)
        r_steady_silent = rpage.locator("#steady-listening-box .voice-pill").nth(1)

        # Steady high level under reduced motion must have NO travelling motion across consecutive frames
        steady_samples = sample_interval(
            rpage,
            {"loud": r_steady_loud, "silent": r_steady_silent},
            count=5,
            interval_ms=150,
        )
        steady_loud_diffs = consecutive_diffs([s["images"]["loud"] for s in steady_samples])
        steady_silent_diffs = consecutive_diffs([s["images"]["silent"] for s in steady_samples])
        assert max(steady_loud_diffs) < 0.15, f"Reduced motion must NOT travel at steady level, got {steady_loud_diffs}"
        assert max(steady_silent_diffs) < 0.15, f"Reduced motion must NOT travel in silence, got {steady_silent_diffs}"

        # Level indication (brightness + ring) MUST be clearly visible between silent and loud
        reduced_level_diff = mean_pixel_diff(steady_samples[0]["images"]["loud"], steady_samples[0]["images"]["silent"])
        assert reduced_level_diff > 1.2, (
            f"Reduced motion must still visibly indicate level via ring/brightness, diff={reduced_level_diff:.4f}"
        )

        # Also test real fake-mic WAV under reduced motion
        r_hero_btn.click()
        expect(r_hero).to_have_attribute("data-state", "listening", timeout=10000)
        rpage.wait_for_timeout(180)
        r_listen: list[dict] = []
        for _ in range(44):
            if r_hero.get_attribute("data-state") != "listening":
                break
            t0 = time.monotonic()
            r_listen.append(
                {
                    "level": float(r_hero.get_attribute("data-level") or "0"),
                    "css_level": r_hero.evaluate("el => el.style.getPropertyValue('--voice-level')"),
                    "img": grab_image(r_hero),
                }
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if 150 - elapsed_ms > 2:
                rpage.wait_for_timeout(int(150 - elapsed_ms))

        r_sil = [s for s in r_listen if s["level"] < 0.02]
        r_sp = [s for s in r_listen if s["level"] >= 0.14]
        assert len(r_sil) >= 3 and len(r_sp) >= 6, (len(r_sil), len(r_sp))
        r_sil_consec = consecutive_diffs([s["img"] for s in r_sil[:4]])
        assert max(r_sil_consec) < 0.15, f"Reduced motion silence must not drift, got {r_sil_consec}"

        r_peak = max(r_sp, key=lambda s: s["level"])
        r_live_diff = mean_pixel_diff(r_sil[1]["img"], r_peak["img"])
        assert r_live_diff > 0.8 and float(r_peak["css_level"] or "0") > 0.12, (
            f"Reduced motion live speech should indicate level clearly, diff={r_live_diff:.4f}, css_level={r_peak['css_level']}"
        )

        r_reduced_speech_padded = grab_padded_image(rpage, r_steady_loud)
        r_reduced_speech_padded.save(args.out / "covered-reduced-speech.png")
        grab_padded_image(rpage, r_steady_silent).save(args.out / "covered-reduced-silence.png")
        assert not rerrors, rerrors
        rctx.close()

        # ---- 3) Live app flow verification (Home gem -> Covered -> Pending shrunk -> Thread gem) ----
        lctx = browser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        lpage = lctx.new_page()
        lerrors: list[str] = []
        lpage.on("pageerror", lambda err: lerrors.append(str(err)))
        lpage.goto(args.url)
        expect(lpage.locator(".chat-composer .voice-pill")).to_be_visible(timeout=20000)

        live_pill = lpage.locator(".chat-composer .voice-pill")
        live_gem_btn = live_pill.locator("button.voice-gem-button")
        live_gem_box = live_pill.bounding_box()
        assert live_gem_box and round(live_gem_box["width"]) == 48 and round(live_gem_box["height"]) == 48, live_gem_box
        assert live_gem_btn.get_attribute("aria-label") == f"Talk to {PRODUCT_NAME}"

        live_idle_frames = [grab_image(live_pill) for _ in range(3)]
        live_idle_diff = float(np.mean(consecutive_diffs(live_idle_frames)))
        assert live_idle_diff < 0.25, f"Live app idle gem must be static, got {live_idle_diff}"
        live_gem_idle_img = grab_padded_image(lpage, live_pill)
        live_gem_idle_img.save(args.out / "gem-idle.png")

        # Click Talk to Tern -> wait settle -> capture covered silence, then capture 1440 Home mid-speech on speech onset
        live_gem_btn.click()
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        expect(live_pill).to_have_attribute("data-covered", "true")
        lpage.wait_for_timeout(620)
        live_cov_sil_img = grab_padded_image(lpage, live_pill)
        live_cov_sil_img.save(args.out / "covered-silence.png")

        lpage.wait_for_function(
            "() => { const b = document.querySelector('.chat-composer .voice-pill'); return b && parseFloat(b.dataset.level || '0') >= 0.08; }",
            polling="raf",
            timeout=10000,
        )
        lpage.screenshot(path=str(args.out / "home-mid-speech-1440.png"))
        live_cov_speech_img = grab_padded_image(lpage, live_pill)
        live_cov_speech_img.save(args.out / "covered-speech.png")

        # Wait through pending-send (gem shrinks back) -> cancel -> capture shrunk idle + full listening turn in thread
        expect(lpage.locator(".voice-status")).to_contain_text("Sending…", timeout=20000)
        expect(live_pill).to_have_attribute("data-covered", "false")
        lpage.wait_for_timeout(560)
        live_pending_img = grab_padded_image(lpage, live_pill)
        live_pending_img.save(args.out / "gem-pending-send.png")

        lpage.locator(".voice-status").get_by_role("button", name="Cancel").click()
        expect(live_pill).to_have_attribute("data-state", "idle")
        live_thread_gem_box = live_pill.bounding_box()
        assert live_thread_gem_box and round(live_thread_gem_box["width"]) == 48 and round(live_thread_gem_box["height"]) == 48, live_thread_gem_box

        # Start a full listening turn directly from the thread gem
        live_gem_btn.click()
        expect(live_pill).to_have_attribute("data-state", "listening", timeout=10000)
        lpage.wait_for_timeout(620)
        live_cov_samples: list[dict] = []
        for _ in range(55):
            if live_pill.get_attribute("data-state") != "listening":
                break
            t0 = time.monotonic()
            lvl = float(live_pill.get_attribute("data-level") or "0")
            img = grab_image(live_pill)
            padded = grab_padded_image(lpage, live_pill)
            if live_pill.get_attribute("data-state") != "listening":
                break
            live_cov_samples.append({"level": lvl, "img": img, "padded": padded})
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if 150 - elapsed_ms > 2:
                lpage.wait_for_timeout(int(150 - elapsed_ms))

        lc_sil_idx = [i for i, s in enumerate(live_cov_samples) if s["level"] < 0.025]
        lc_sp_idx = [i for i, s in enumerate(live_cov_samples) if s["level"] >= 0.14]
        assert len(lc_sil_idx) >= 3 and len(lc_sp_idx) >= 6, (len(lc_sil_idx), len(lc_sp_idx))
        lc_sil_diffs = [
            mean_pixel_diff(live_cov_samples[a]["img"], live_cov_samples[b]["img"])
            for a, b in zip(lc_sil_idx, lc_sil_idx[1:])
            if b == a + 1
        ]
        lc_sp_diffs = [
            mean_pixel_diff(live_cov_samples[a]["img"], live_cov_samples[b]["img"])
            for a, b in zip(lc_sp_idx, lc_sp_idx[1:])
            if b == a + 1
        ]
        lc_sil_mean = float(np.mean(lc_sil_diffs))
        lc_sp_mean = float(np.mean(lc_sp_diffs))
        lc_ratio = lc_sp_mean / max(lc_sil_mean, 1e-4)
        assert lc_ratio >= 3.0 and lc_sp_mean > 1.0, (
            f"Live app covered speech/silence ratio ({lc_ratio:.2f}x, sp={lc_sp_mean:.4f}, sil={lc_sil_mean:.4f}) must be >= 3x"
        )

        lc_sil_pick = lc_sil_idx[1] if len(lc_sil_idx) > 1 else lc_sil_idx[0]
        lc_peak_pick = max(lc_sp_idx, key=lambda i: live_cov_samples[i]["level"])
        live_cov_samples[lc_sil_pick]["padded"].save(args.out / "thread-covered-silence.png")
        live_cov_samples[lc_peak_pick]["padded"].save(args.out / "thread-covered-speech.png")

        assert not lerrors, lerrors
        lctx.close()

        sprite_tiles = [
            ("1. Live Gem Idle", live_gem_idle_img),
            ("2. Live Covered Silence", live_cov_sil_img),
            ("3. Live Covered Speech", live_cov_speech_img),
            ("4. Live Pending Gem", live_pending_img),
            ("5. Thread Covered Silence", live_cov_samples[lc_sil_pick]["padded"]),
            ("6. Thread Covered Speech", live_cov_samples[lc_peak_pick]["padded"]),
            ("7. CSS Fallback Speech", css_fb_speech_img),
            ("8. Reduced Speech", r_reduced_speech_padded),
        ]
        build_sprite_sheet(sprite_tiles, args.out / "gem-motion-sheet.png")

        browser.close()

    summary.update(
        {
            "gem_idle_mean_diff": round(float(np.mean(hero_idle_diffs)), 4),
            "gem_idle_max_diff": round(float(np.max(hero_idle_diffs)), 4),
            "covered_silence_mean_diff": round(hero_sil_mean, 4),
            "covered_speech_mean_diff": round(hero_sp_mean, 4),
            "covered_speech_to_silence_ratio": round(hero_ratio, 2),
            "css_fallback_idle_mean_diff": round(float(np.mean(fallback_idle_diffs)), 4),
            "css_fallback_silence_mean_diff": round(fallback_sil_mean, 4),
            "css_fallback_speech_mean_diff": round(fallback_sp_mean, 4),
            "css_fallback_speech_to_silence_ratio": round(fallback_ratio, 2),
            "pending_send_mean_diff": round(pending_mean, 4),
            "speaking_mean_diff": round(speaking_mean, 4),
            "reduced_steady_loud_max_diff": round(float(np.max(steady_loud_diffs)), 4),
            "reduced_steady_silent_max_diff": round(float(np.max(steady_silent_diffs)), 4),
            "reduced_level_ring_diff": round(reduced_level_diff, 4),
            "reduced_live_silence_max_diff": round(float(np.max(r_sil_consec)), 4),
            "reduced_live_speech_vs_silence_diff": round(r_live_diff, 4),
            "live_app_gem_idle_mean_diff": round(live_idle_diff, 4),
            "live_app_covered_silence_mean_diff": round(lc_sil_mean, 4),
            "live_app_covered_speech_mean_diff": round(lc_sp_mean, 4),
            "live_app_covered_speech_to_silence_ratio": round(lc_ratio, 2),
            "silence_frame_count": len(silence_indices),
            "speech_frame_count": len(speech_indices),
        }
    )
    (args.out / "motion-verification.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
