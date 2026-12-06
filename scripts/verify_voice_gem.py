"""Verify the Tern voice gem placement, spring overshoot/settle/shrink, focus, and collisions.

Usage:
    uv run --no-project --with playwright --with pillow python scripts/verify_voice_gem.py \
        --url http://127.0.0.1:5843 \
        --out docs/design/assistant-redesign/evidence/gem \
        --audio var/voice_sample.wav
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brand import PRODUCT_NAME  # noqa: E402

WIDTHS = [(1440, 1000), (820, 960), (390, 844)]


def ensure_silent_or_speech_wav(path: Path, *, silent: bool = False) -> Path:
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    if silent:
        if shutil.which("ffmpeg"):
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:cl=mono",
                    "-t",
                    "6",
                    "-c:a",
                    "pcm_s16le",
                    str(path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return path
    raw_aiff = path.with_suffix(".raw.aiff")
    if shutil.which("say") and shutil.which("ffmpeg"):
        subprocess.run(
            ["say", "-v", "Samantha", "-o", str(raw_aiff), "Brief me on what needs attention."],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw_aiff),
                "-af",
                "adelay=1500|1500,apad=pad_dur=2.0",
                "-ar",
                "48000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raw_aiff.unlink(missing_ok=True)
        return path
    raise FileNotFoundError(f"Could not create audio fixture at {path}")


def measure_gem_and_composer(page) -> dict:
    return page.evaluate(
        """() => {
            const comp = document.querySelector('.chat-composer');
            const pill = document.querySelector('.chat-composer .voice-pill');
            const send = document.querySelector('.chat-send');
            const intro = document.querySelector('.home-intro');
            const activity = document.querySelector('.activity-trigger');
            const sandbox = document.querySelector('.demo-source');
            const chips = document.querySelector('.chat-suggestions');
            const cr = comp.getBoundingClientRect();
            const pr = pill.getBoundingClientRect();
            const sr = send ? send.getBoundingClientRect() : null;
            const ir = intro ? intro.getBoundingClientRect() : null;
            const ar = activity ? activity.getBoundingClientRect() : null;
            const br = sandbox ? sandbox.getBoundingClientRect() : null;
            const chr = chips ? chips.getBoundingClientRect() : null;
            const gemCx = pr.x + pr.width / 2;
            const gemCy = pr.y + pr.height / 2;
            const compCx = cr.x + cr.width / 2;
            const compTop = cr.y;
            return {
                composer: { x: cr.x, y: cr.y, width: cr.width, height: cr.height, bottom: cr.bottom, right: cr.right },
                pill: { x: pr.x, y: pr.y, width: pr.width, height: pr.height, bottom: pr.bottom, right: pr.right },
                gemCenterDx: gemCx - compCx,
                gemCenterDy: gemCy - compTop,
                send: sr ? { width: sr.width, height: sr.height, right: sr.right, bottom: sr.bottom } : null,
                introBottom: ir ? ir.bottom : null,
                chipsBottom: chr ? chr.bottom : null,
                activityTop: ar ? ar.top : null,
                sandboxTop: br ? br.top : null,
                composerRadius: parseFloat(getComputedStyle(comp).borderTopLeftRadius),
            };
        }"""
    )


def sample_morph_rects(page, duration_ms: int = 720) -> list[dict]:
    return page.evaluate(
        f"""() => new Promise(resolve => {{
            const pill = document.querySelector('.chat-composer .voice-pill');
            const comp = document.querySelector('.chat-composer');
            const samples = [];
            const start = performance.now();
            function step(now) {{
                const pr = pill.getBoundingClientRect();
                const cr = comp.getBoundingClientRect();
                samples.push({{
                    t: Math.round(now - start),
                    x: pr.x, y: pr.y, width: pr.width, height: pr.height,
                    compX: cr.x, compY: cr.y, compW: cr.width, compH: cr.height,
                    covered: pill.getAttribute('data-covered'),
                }});
                if (now - start < {duration_ms}) {{
                    requestAnimationFrame(step);
                }} else {{
                    resolve(samples);
                }}
            }}
            requestAnimationFrame(step);
        }})"""
    )


def build_strip(tiles: list[tuple[str, Image.Image]], out_path: Path, cols: int = 4) -> None:
    pad = 16
    label_h = 26
    cell_w = max(img.width for _, img in tiles) + 16
    cell_h = max(img.height for _, img in tiles) + label_h + 12
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell_w + pad * 2, rows * cell_h + pad * 2), (242, 245, 242))
    draw = ImageDraw.Draw(sheet)
    for idx, (label, img) in enumerate(tiles):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * cell_w
        y0 = pad + r * cell_h
        draw.text((x0 + 8, y0 + 5), label, fill=(22, 45, 48))
        px = x0 + (cell_w - img.width) // 2
        py = y0 + label_h + (cell_h - label_h - img.height) // 2
        sheet.paste(img, (px, py))
    sheet.save(out_path)


def build_gif(frames: list[tuple[Image.Image, int]], out_path: Path) -> None:
    if not frames:
        return
    base_size = frames[0][0].size
    imgs = [
        img.convert("RGB") if img.size == base_size else img.convert("RGB").resize(base_size)
        for img, _ in frames
    ]
    durations = [dur for _, dur in frames]
    imgs[0].save(
        out_path,
        save_all=True,
        append_images=imgs[1:],
        duration=durations,
        loop=0,
    )


def capture_strip_for_width(browser, url: str, silent_wav: Path, width: int, height: int, out_dir: Path) -> None:
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        permissions=["microphone"],
        has_touch=width == 390,
        timezone_id="Asia/Kolkata",
    )
    ctx.add_init_script(
        """(() => {
            const origAnimate = Element.prototype.animate;
            window.__gemMorphAnims = [];
            Element.prototype.animate = function(keyframes, options) {
                const anim = origAnimate.call(this, keyframes, options);
                if (this.matches('.voice-pill') && options && (options.duration === 560 || options.duration === 500)) {
                    anim.pause();
                    window.__gemMorphAnims.push({ duration: options.duration, anim });
                }
                return anim;
            };
        })();"""
    )
    page = ctx.new_page()
    page.goto(url)
    expect(page.locator(".home-request").first).to_be_visible(timeout=30000)
    expect(page.locator(".voice-gem-button")).to_be_visible()

    comp_box = page.locator(".chat-composer").bounding_box()
    assert comp_box is not None
    clip = {
        "x": max(0.0, comp_box["x"] - 22),
        "y": max(0.0, comp_box["y"] - 38),
        "width": comp_box["width"] + 44,
        "height": comp_box["height"] + 58,
    }

    def grab_clip() -> Image.Image:
        return Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")

    # 1. Idle gem
    idle_img = grab_clip()
    page.screenshot(path=str(out_dir / f"home-{width}.png"))

    # 2. Trigger grow
    page.locator(".voice-gem-button").click()
    expect(page.locator(".voice-pill")).to_have_attribute("data-covered", "true", timeout=10000)
    page.wait_for_function("() => window.__gemMorphAnims.length >= 1")

    def seek_grow(ms: int) -> Image.Image:
        page.evaluate(
            f"() => {{ const a = window.__gemMorphAnims.at(-1).anim; a.currentTime = {ms}; }}"
        )
        page.wait_for_timeout(40)
        return grab_clip()

    grow_90 = seek_grow(90)
    grow_225_overshoot = seek_grow(225)
    grow_380_settle = seek_grow(380)
    grow_560_listening = seek_grow(560)
    page.evaluate("() => window.__gemMorphAnims.at(-1).anim.finish()")
    page.wait_for_timeout(80)
    listening_settled = grab_clip()
    page.screenshot(path=str(out_dir / f"covered-{width}.png"))

    # 3. Trigger shrink
    page.locator(".voice-cover-stop").click()
    expect(page.locator(".voice-pill")).to_have_attribute("data-covered", "false", timeout=10000)
    page.wait_for_function("() => window.__gemMorphAnims.length >= 2")

    def seek_shrink(ms: int) -> Image.Image:
        page.evaluate(
            f"() => {{ const a = window.__gemMorphAnims.at(-1).anim; a.currentTime = {ms}; }}"
        )
        page.wait_for_timeout(40)
        return grab_clip()

    shrink_120 = seek_shrink(120)
    shrink_280 = seek_shrink(280)
    shrink_500 = seek_shrink(500)
    page.evaluate("() => window.__gemMorphAnims.at(-1).anim.finish()")
    page.wait_for_timeout(60)
    shrunk_idle = grab_clip()

    tiles = [
        ("1. Idle gem", idle_img),
        ("2. Grow (90ms)", grow_90),
        ("3. Overshoot (225ms)", grow_225_overshoot),
        ("4. Settling (380ms)", grow_380_settle),
        ("5. Covered listening", listening_settled),
        ("6. Shrink (120ms)", shrink_120),
        ("7. Shrink (280ms)", shrink_280),
        ("8. Shrunk gem", shrunk_idle),
    ]
    build_strip(tiles, out_dir / f"strip-{width}.png", cols=4 if width >= 820 else 2)

    gif_frames = [
        (idle_img, 450),
        (grow_90, 90),
        (grow_225_overshoot, 110),
        (grow_380_settle, 110),
        (grow_560_listening, 120),
        (listening_settled, 700),
        (shrink_120, 100),
        (shrink_280, 110),
        (shrink_500, 110),
        (shrunk_idle, 600),
    ]
    build_gif(gif_frames, out_dir / f"gem-morph-{width}.gif")
    ctx.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:5843")
    parser.add_argument("--out", type=Path, default=Path("docs/design/assistant-redesign/evidence/gem"))
    parser.add_argument("--audio", type=Path, default=Path("var/voice_sample.wav"))
    parser.add_argument("--silent-audio", type=Path, default=Path("var/gem_silence.wav"))
    args = parser.parse_args()

    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
    args.out.mkdir(parents=True, exist_ok=True)
    speech_wav = ensure_silent_or_speech_wav(args.audio, silent=False).resolve()
    silent_wav = ensure_silent_or_speech_wav(args.silent_audio, silent=True).resolve()

    measured: dict[str, object] = {"url": args.url, "widths": {}}

    with sync_playwright() as pw:
        # Pass 1: Real-time unmocked spring overshoot, alignment, focus, typing, reduced motion, and thread check
        browser = pw.chromium.launch(
            args=[
                "--no-sandbox",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={silent_wav}",
            ]
        )

        for width, height in WIDTHS:
            ctx = browser.new_context(
                viewport={"width": width, "height": height},
                permissions=["microphone"],
                has_touch=width == 390,
                timezone_id="Asia/Kolkata",
            )
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(args.url)
            expect(page.locator(".home-request").first).to_be_visible(timeout=30000)
            expect(page.locator(".voice-gem-button")).to_be_visible()

            idle_m = measure_gem_and_composer(page)
            assert abs(idle_m["gemCenterDx"]) <= 2.0, (width, idle_m)
            assert abs(idle_m["gemCenterDy"]) <= 2.0, (width, idle_m)
            assert 44 <= idle_m["pill"]["width"] <= 52 and 44 <= idle_m["pill"]["height"] <= 52, idle_m["pill"]
            assert 26 <= idle_m["composerRadius"] <= 34, idle_m["composerRadius"]
            assert idle_m["send"] is not None
            assert abs(idle_m["send"]["width"] - idle_m["send"]["height"]) <= 0.5, idle_m["send"]
            assert 40 <= idle_m["send"]["width"] <= 46, idle_m["send"]
            if width == 390:
                assert idle_m["send"]["width"] >= 43.99 and idle_m["send"]["height"] >= 43.99, idle_m["send"]
            assert idle_m["send"]["right"] <= idle_m["composer"]["right"] + 0.5, idle_m
            assert idle_m["send"]["bottom"] <= idle_m["composer"]["bottom"] + 0.5, idle_m
            if idle_m["introBottom"] is not None:
                assert idle_m["introBottom"] < idle_m["pill"]["y"] - 2, (width, idle_m)
            if idle_m["activityTop"] is not None:
                assert idle_m["composer"]["bottom"] < idle_m["activityTop"] - 2, (width, idle_m)
            if idle_m["sandboxTop"] is not None:
                assert idle_m["composer"]["bottom"] < idle_m["sandboxTop"] - 2, (width, idle_m)

            # Start real-time rAF sampling and click gem
            page.evaluate(
                """() => {
                    window.__growPromise = new Promise(resolve => {
                        const pill = document.querySelector('.chat-composer .voice-pill');
                        const comp = document.querySelector('.chat-composer');
                        const samples = [];
                        const start = performance.now();
                        function step(now) {
                            const pr = pill.getBoundingClientRect();
                            const cr = comp.getBoundingClientRect();
                            samples.push({
                                t: Math.round(now - start),
                                x: pr.x, y: pr.y, width: pr.width, height: pr.height,
                                compX: cr.x, compY: cr.y, compW: cr.width, compH: cr.height,
                                covered: pill.getAttribute('data-covered'),
                            });
                            if (now - start < 720) requestAnimationFrame(step);
                            else resolve(samples);
                        }
                        requestAnimationFrame(step);
                    });
                }"""
            )
            page.locator(".voice-gem-button").click()
            expect(page.locator(".voice-pill")).to_have_attribute("data-covered", "true", timeout=10000)
            expect(page.locator("button.voice-cover-stop")).to_be_focused()
            expect(page.locator("[data-voice-announcement]")).to_contain_text("Listening")
            grow_samples = page.evaluate("window.__growPromise")

            cov_samples = [s for s in grow_samples if s["covered"] == "true"]
            assert len(cov_samples) >= 8, (width, len(cov_samples))
            comp_w = cov_samples[-1]["compW"]
            comp_h = cov_samples[-1]["compH"]
            max_w_ratio = max(s["width"] / s["compW"] for s in cov_samples)
            max_h_ratio = max(s["height"] / s["compH"] for s in cov_samples)
            assert 1.02 <= max_w_ratio <= 1.08, (width, max_w_ratio, [round(s["width"], 1) for s in cov_samples])
            assert 1.02 <= max_h_ratio <= 1.08, (width, max_h_ratio, [round(s["height"], 1) for s in cov_samples])

            settled = measure_gem_and_composer(page)
            assert abs(settled["pill"]["x"] - settled["composer"]["x"]) <= 2.0, (width, settled)
            assert abs(settled["pill"]["y"] - settled["composer"]["y"]) <= 2.0, (width, settled)
            assert abs(settled["pill"]["width"] - settled["composer"]["width"]) <= 2.0, (width, settled)
            assert abs(settled["pill"]["height"] - settled["composer"]["height"]) <= 2.0, (width, settled)

            # Stop and sample shrink
            page.evaluate(
                """() => {
                    window.__shrinkPromise = new Promise(resolve => {
                        const pill = document.querySelector('.chat-composer .voice-pill');
                        const comp = document.querySelector('.chat-composer');
                        const samples = [];
                        const start = performance.now();
                        function step(now) {
                            const pr = pill.getBoundingClientRect();
                            const cr = comp.getBoundingClientRect();
                            samples.push({
                                t: Math.round(now - start),
                                x: pr.x, y: pr.y, width: pr.width, height: pr.height,
                                compX: cr.x, compY: cr.y, compW: cr.width, compH: cr.height,
                                covered: pill.getAttribute('data-covered'),
                            });
                            if (now - start < 650) requestAnimationFrame(step);
                            else resolve(samples);
                        }
                        requestAnimationFrame(step);
                    });
                }"""
            )
            page.locator("button.voice-cover-stop").click()
            expect(page.locator(".voice-pill")).to_have_attribute("data-covered", "false", timeout=10000)
            expect(page.locator(".voice-gem-button")).to_be_focused()
            shrink_samples = page.evaluate("window.__shrinkPromise")

            shrunk = measure_gem_and_composer(page)
            assert abs(shrunk["pill"]["width"] - 48) <= 2.0 and abs(shrunk["pill"]["height"] - 48) <= 2.0, shrunk
            assert abs(shrunk["gemCenterDx"]) <= 2.0 and abs(shrunk["gemCenterDy"]) <= 2.0, shrunk
            assert len(shrink_samples) >= 5

            # Typed input works immediately after Stop
            box = page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}")
            box.fill("Verify typing right after voice stop")
            assert box.input_value() == "Verify typing right after voice stop"
            expect(page.get_by_role("button", name="Send message")).to_be_enabled()
            box.fill("")

            # Thread view check (fulfilled chat payload to inspect Suggested-next + gem clearance cleanly)
            page.route(
                "**/api/assistant/chat",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "thread_id": "gem-verify-thread",
                            "summary": "Cobalt Switchgear Revision A is staged at $1,329,000.",
                            "suggestions": [
                                {"label": "Compare supplier prices", "prompt": "Compare supplier prices"},
                                {"label": "Review schedule risks", "prompt": "Review schedule risks"},
                            ],
                        }
                    ),
                ),
            )
            box.fill("Summarize Cobalt")
            page.get_by_role("button", name="Send message").click()
            expect(page.locator(".chat-suggestions")).to_be_visible(timeout=10000)
            thread_m = measure_gem_and_composer(page)
            assert abs(thread_m["gemCenterDx"]) <= 2.0 and abs(thread_m["gemCenterDy"]) <= 2.0, (width, thread_m)
            assert thread_m["chipsBottom"] is not None and thread_m["chipsBottom"] < thread_m["pill"]["y"] - 2, (width, thread_m)
            if width in (1440, 390):
                page.screenshot(path=str(args.out / f"thread-{width}.png"))

            assert not errors, errors
            measured["widths"][str(width)] = {
                "gem_size": [round(idle_m["pill"]["width"], 2), round(idle_m["pill"]["height"], 2)],
                "gem_center_dx_px": round(idle_m["gemCenterDx"], 2),
                "gem_center_dy_px": round(idle_m["gemCenterDy"], 2),
                "composer_size": [round(comp_w, 2), round(comp_h, 2)],
                "composer_radius_px": idle_m["composerRadius"],
                "send_button_size": [round(idle_m["send"]["width"], 2), round(idle_m["send"]["height"], 2)],
                "overshoot_width_ratio": round(max_w_ratio, 4),
                "overshoot_height_ratio": round(max_h_ratio, 4),
                "settled_rect_dx_px": round(settled["pill"]["x"] - settled["composer"]["x"], 2),
                "settled_rect_dy_px": round(settled["pill"]["y"] - settled["composer"]["y"], 2),
                "settled_rect_dw_px": round(settled["pill"]["width"] - settled["composer"]["width"], 2),
                "settled_rect_dh_px": round(settled["pill"]["height"] - settled["composer"]["height"], 2),
                "shrunk_gem_dx_px": round(shrunk["gemCenterDx"], 2),
                "shrunk_gem_dy_px": round(shrunk["gemCenterDy"], 2),
                "thread_chips_clearance_px": round(thread_m["pill"]["y"] - thread_m["chipsBottom"], 2),
                "activity_clearance_px": round(idle_m["activityTop"] - idle_m["composer"]["bottom"], 2) if idle_m["activityTop"] else None,
            }
            ctx.close()

        # Pass 2: Reduced motion check (no overshoot or travel, focus moves to Stop and back to gem)
        rctx = browser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        rpage = rctx.new_page()
        rpage.emulate_media(reduced_motion="reduce")
        rpage.goto(args.url)
        expect(rpage.locator(".voice-gem-button")).to_be_visible(timeout=20000)
        rpage.evaluate(
            """() => {
                window.__rmSamples = new Promise(resolve => {
                    const pill = document.querySelector('.chat-composer .voice-pill');
                    const comp = document.querySelector('.chat-composer');
                    const samples = [];
                    const start = performance.now();
                    function step(now) {
                        const pr = pill.getBoundingClientRect();
                        const cr = comp.getBoundingClientRect();
                        samples.push({ w: pr.width, h: pr.height, cw: cr.width, ch: cr.height, covered: pill.getAttribute('data-covered') });
                        if (now - start < 300) requestAnimationFrame(step);
                        else resolve(samples);
                    }
                    requestAnimationFrame(step);
                });
            }"""
        )
        rpage.locator(".voice-gem-button").click()
        expect(rpage.locator(".voice-pill")).to_have_attribute("data-covered", "true")
        expect(rpage.locator("button.voice-cover-stop")).to_be_focused()
        rm_samples = rpage.evaluate("window.__rmSamples")
        rm_cov = [s for s in rm_samples if s["covered"] == "true"]
        assert rm_cov and max(s["w"] - s["cw"] for s in rm_cov) <= 1.0, rm_cov
        assert max(s["h"] - s["ch"] for s in rm_cov) <= 1.0, rm_cov
        rpage.locator("button.voice-cover-stop").click()
        expect(rpage.locator(".voice-gem-button")).to_be_focused()
        measured["reduced_motion"] = {
            "max_overshoot_dw_px": round(max(s["w"] - s["cw"] for s in rm_cov), 2),
            "max_overshoot_dh_px": round(max(s["h"] - s["ch"] for s in rm_cov), 2),
            "focus_moved_to_stop_and_returned_to_gem": True,
        }
        rctx.close()

        # Pass 3: Deterministic frame strips & GIFs at 1440 and 390
        for width, height in [(1440, 1000), (390, 844)]:
            capture_strip_for_width(browser, args.url, silent_wav, width, height, args.out)

        browser.close()

    # Pass 4: Capture speaking / pending / error / denied states over real home composer for visual audit
    with sync_playwright() as pw:
        sbrowser = pw.chromium.launch(
            args=[
                "--no-sandbox",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={speech_wav}",
            ]
        )
        sctx = sbrowser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        spage = sctx.new_page()
        spage.goto(args.url)
        expect(spage.locator(".voice-gem-button")).to_be_visible(timeout=20000)
        spage.locator(".voice-gem-button").click()
        expect(spage.locator(".voice-pill")).to_have_attribute("data-state", "pending-send", timeout=25000)
        spage.wait_for_timeout(560)
        spage.screenshot(path=str(args.out / "pending-1440.png"))
        spage.locator(".voice-status").get_by_role("button", name="Cancel").click()
        sctx.close()
        sbrowser.close()

    (args.out / "gem-verification.json").write_text(json.dumps(measured, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(measured, indent=2))


if __name__ == "__main__":
    main()
