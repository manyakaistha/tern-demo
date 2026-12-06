"""Capture and verify the redesigned Tern assistant UI at 1440x1000, 820x960, and 390x844."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path
from time import monotonic, time
from urllib.parse import urlparse

from playwright.sync_api import Page, Request, Response, expect, sync_playwright
from brand import PRODUCT_NAME

SIZES = [(1440, 1000), (820, 960), (390, 844)]
BRIEF_PROMPT = "What needs my review? Show the current supplier decision, a Review request action, and suggested next steps."
MONEY_PROMPT = "Stage the Cobalt Switchgear approval. Show the current evidence and tell me what confirming will do."
EXPLAIN_PROMPT = "Explain the pending Cobalt decision."
RAW_COPY = re.compile(r"\bV-[A-Z]\b|GMT[+-]|\bP80\b|engine clock", re.IGNORECASE)


class ChatTrace:
    def __init__(self, out: Path):
        self.out = out / "chat-503-trace.json"
        self.started = monotonic()
        self.requests: dict[Request, dict] = {}
        self.failures: list[dict] = []
        self.simulated = False
        self.save()

    def watch(self, page: Page, label: str) -> None:
        page.on("request", lambda request: self.request(request, label))
        page.on("requestfailed", self.failed)
        page.on("response", self.response)
        page.on("requestfinished", self.finished)

    def save(self) -> None:
        self.out.write_text(json.dumps(self.failures, indent=2) + "\n", encoding="utf-8")

    def request(self, request: Request, label: str) -> None:
        if request.method != "POST" or not request.url.endswith("/api/assistant/chat"):
            return
        body = request.post_data_json
        self.requests[request] = {
            "id": len(self.requests) + 1,
            "page": label,
            "thread_id": body.get("thread_id"),
            "input_mode": body.get("input_mode", "text"),
            "started_s": monotonic() - self.started,
            "started_unix_s": time(),
            "state": "in flight",
            "simulated": self.simulated,
        }

    def failed(self, request: Request) -> None:
        if entry := self.requests.get(request):
            entry.update(state="failed", failure=request.failure, ended_s=monotonic() - self.started)

    def response(self, response: Response) -> None:
        if entry := self.requests.get(response.request):
            entry.update(status=response.status, response_s=monotonic() - self.started)

    def finished(self, request: Request) -> None:
        if entry := self.requests.get(request):
            now = monotonic() - self.started
            entry.update(state="finished", ended_s=now)
            if entry.get("status") != 503:
                return
            response = request.response()
            record = {
                "request": dict(entry),
                "elapsed_s": entry["response_s"] - entry["started_s"],
                "preceding_10s": [
                    dict(other) for other in self.requests.values()
                    if other is not entry and other.get("ended_s", now) >= now - 10
                ],
            }
            try:
                record["body"] = response.json()
            except ValueError:
                record["body"] = response.text()
            self.failures.append(record)
            self.save()
            print(json.dumps(record), flush=True)

    def counts(self) -> dict[str, int]:
        simulated = sum(record["request"]["simulated"] for record in self.failures)
        return {
            "live_chat_503_count": len(self.failures) - simulated,
            "simulated_chat_503_count": simulated,
        }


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
                "Brief me on what needs attention.",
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
                "adelay=750,apad=pad_dur=2.2",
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


def assert_layout(page, name: str, width: int) -> None:
    metrics = page.evaluate(
        """() => {
            const doc = document.documentElement;
            const main = document.querySelector("main");
            const newJob = document.querySelector(".topbar-new");
            const activity = document.querySelector(".activity-trigger");
            const navButtons = [...document.querySelectorAll(".topbar-nav button")];
            const navTops = navButtons.map((b) => Math.round(b.getBoundingClientRect().top));
            const navWrap = navTops.length > 1 && (Math.max(...navTops) - Math.min(...navTops) > 4);
            const navOverflow = navButtons.some((b) => b.getBoundingClientRect().right > innerWidth + 1);
            const history = document.querySelector(".topbar-history");
            const brand = document.querySelector(".topbar-brand");
            const badge = document.querySelector(".document-nav .nav-count");
            const jobTabs = document.querySelector(".document-nav > nav");
            return {
                docOverflow: doc.scrollWidth > innerWidth + 1,
                mainOverflow: main ? main.scrollWidth > main.clientWidth + 1 : false,
                newJobClipped: newJob ? newJob.getBoundingClientRect().right > innerWidth + 1 : false,
                activityOverlap: (activity && main) ? activity.getBoundingClientRect().top < main.getBoundingClientRect().bottom - 1 : false,
                navWrap,
                navOverflow,
                historyCrowded: history?.getClientRects().length &&
                    history.getBoundingClientRect().left < brand.getBoundingClientRect().right,
                decisionBadgeClipped: badge && badge.getBoundingClientRect().right >
                    jobTabs.getBoundingClientRect().right + 1,
                chatOverflow: [...document.querySelectorAll(".chat-scroll, .chat-transcript")].some(
                    el => el.scrollWidth > el.clientWidth + 1),
                docScrollWidth: doc.scrollWidth,
                innerWidth,
            };
        }"""
    )
    assert not metrics["docOverflow"], (name, width, metrics)
    assert not metrics["mainOverflow"], (name, width, metrics)
    assert not metrics["newJobClipped"], (name, width, metrics)
    assert not metrics["activityOverlap"], (name, width, metrics)
    assert not metrics["navWrap"], (name, width, metrics)
    assert not metrics["navOverflow"], (name, width, metrics)
    assert not metrics["historyCrowded"], (name, width, metrics)
    assert not metrics["decisionBadgeClipped"], (name, width, metrics)
    assert not metrics["chatOverflow"], (name, width, metrics)
    visible_text = page.evaluate(
        """() => {
            const nodes = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            const visible = [];
            for (let node; (node = nodes.nextNode()); ) {
                const el = node.parentElement;
                if (!el || el.closest('.sr, script, style') ||
                    !el.checkVisibility({visibilityProperty: true, contentVisibilityAuto: true})) continue;
                const range = document.createRange();
                range.selectNodeContents(node);
                if (range.getClientRects().length) visible.push(node.textContent);
            }
            return visible.join(' ');
        }"""
    )
    assert not (raw := RAW_COPY.search(visible_text)), (name, width, raw.group(), visible_text)
    if width == 390:
        undersized = page.evaluate(
            """() => [...document.querySelectorAll(
                'button, a[href], summary, input:not([type=hidden]), select, textarea, [role=button], [role=tab]'
            )].flatMap(el => {
                if (el.matches('.skip:not(:focus)') || el.closest('[inert], [aria-hidden=true], .sr') ||
                    !el.checkVisibility({visibilityProperty: true, contentVisibilityAuto: true})) return [];
                const target = el.matches('input[type=radio], input[type=checkbox], input[type=file]') ?
                    (el.labels?.[0] || el) : el;
                const rect = target.getBoundingClientRect();
                return rect.width >= 43.99 && rect.height >= 43.99 ? [] : [{
                    name: el.getAttribute('aria-label') || el.textContent.trim() || el.tagName,
                    width: rect.width, height: rect.height,
                }];
            })"""
        )
        assert not undersized, (name, undersized)


def assert_latest_confirm(page: Page) -> None:
    confirm = page.locator(".chat-turn").last.get_by_role("button", name="Confirm", exact=True)
    expect(confirm).to_be_enabled()
    page.wait_for_function("""() => {
        const scroll = document.querySelector('.chat-scroll').getBoundingClientRect();
        const reply = document.querySelector('.chat-turn:last-child .amber-message').getBoundingClientRect();
        return reply.top >= scroll.top && reply.top <= scroll.top + 16;
    }""")
    geometry = confirm.evaluate("""button => {
        const bounds = el => el.getBoundingClientRect();
        const r = bounds(button);
        const thread = bounds(button.closest('.chat-scroll'));
        const composer = bounds(document.querySelector('.chat-composer'));
        return {
            visible: r.top >= thread.top && r.bottom <= thread.bottom && r.bottom <= composer.top,
            hittable: button.contains(document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2)),
            button: r.toJSON(), thread: thread.toJSON()
        };
    }""")
    assert geometry["visible"] and geometry["hittable"], geometry


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--audio", type=Path, default=Path("var/voice_sample.wav"))
    parser.add_argument("--url", default="http://127.0.0.1:5323")
    parser.add_argument("--confirm-by", choices=("typed", "tap"), default="typed")
    parser.add_argument("--chat-only", action="store_true", help="Skip the workspace page captures.")
    parser.add_argument(
        "--skip-live-chat",
        action="store_true",
        help="Skip live chat turns when the assistant provider quota is unavailable.",
    )
    args = parser.parse_args()
    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
    args.out.mkdir(parents=True, exist_ok=True)
    audio = ensure_audio_fixture(args.audio)
    trace = ChatTrace(args.out)
    provider_retries: list[str] = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={audio.resolve()}",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            permissions=["microphone"],
            timezone_id="Asia/Kolkata",
        )
        page = context.new_page()
        trace.watch(page, "workspace")
        device = context.new_cdp_session(page)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))

        def resize(width: int, height: int) -> None:
            device.send("Emulation.setTouchEmulationEnabled", {"enabled": width == 390})
            page.set_viewport_size({"width": width, "height": height})

        def shot(target, name: str, width: int) -> None:
            assert_layout(target, name, width)
            target.screenshot(path=str(args.out / f"{name}-{width}.png"))

        def capture(name: str, anchor: str | None = None) -> None:
            for width, height in SIZES:
                resize(width, height)
                page.wait_for_timeout(100)
                if anchor:
                    page.locator(anchor).last.scroll_into_view_if_needed()
                shot(page, name, width)
            resize(*SIZES[0])

        def ask(prompt: str, *, keep_reading: bool = False) -> tuple[int, dict]:
            page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill(prompt)
            reader_position = None
            jump = page.get_by_role("button", name="Jump to latest")
            with page.expect_response(
                lambda response: response.url.endswith("/api/assistant/chat"),
                timeout=120000,
            ) as event:
                page.get_by_role("button", name="Send message").click()
                if keep_reading:
                    viewport = page.locator(".chat-scroll").bounding_box()
                    page.mouse.move(viewport["x"] + viewport["width"] / 2, viewport["y"] + viewport["height"] / 2)
                    page.mouse.wheel(0, -360)
                    expect(jump).to_be_visible()
                    reader_position = page.locator(".chat-scroll").evaluate("el => el.scrollTop")
            status = event.value.status
            body = event.value.json()
            if status == 503 and not trace.simulated:
                retry = page.get_by_role("button", name="Retry").last
                expect(retry).to_be_visible()
                provider_retries.append(prompt)
                with page.expect_response(
                    lambda response: response.url.endswith("/api/assistant/chat"),
                    timeout=120000,
                ) as event:
                    retry.click()
                status = event.value.status
                body = event.value.json()
            if status == 200:
                expect(page.locator(".amber-message").last).to_be_visible()
                region = page.locator('[data-answer-announcement][aria-live="polite"]')
                expect(region).to_have_count(1)
                expect(region).to_contain_text(f"{PRODUCT_NAME}’s reply is complete.")
                summary = page.locator(".chat-turn").last.locator(".answer-summary, .receipt-summary").first.inner_text()
                expect(region).to_contain_text(re.sub(r"\s+", " ", summary).strip())
                if reader_position is not None:
                    expect(jump).to_be_visible()
                    assert abs(page.locator(".chat-scroll").evaluate("el => el.scrollTop") - reader_position) <= 1
                    jump.click()
                    expect(jump).to_have_count(0)
            page.wait_for_timeout(500)
            return status, body

        def ledger(job_id: str) -> list[dict]:
            return page.evaluate(
                "async job=>{const {api}=await import('/src/api.ts');return await api.ledger(job)}",
                job_id,
            )

        # 1. Home stage (single gem on composer top edge, no rail)
        page.goto(args.url)
        expect(page.locator(".home-request").first).to_be_visible(timeout=45000)
        expect(page.locator(".history-rail")).to_have_count(0)
        expect(page.locator(".chat-composer .voice-pill")).to_have_count(1)
        expect(page.locator(".voice-gem-button")).to_have_count(1)
        capture("home")

        # 2. Mid-transition (gem covered on home -> composer sliding into thread)
        for width, height in SIZES:
            mctx = browser.new_context(
                viewport={"width": width, "height": height},
                permissions=["microphone"],
                has_touch=width == 390,
                timezone_id="Asia/Kolkata",
            )
            # Freeze the real FLIP animation at creation, before Playwright can miss the frame.
            mctx.add_init_script("""(() => {
                const animate = Element.prototype.animate;
                Element.prototype.animate = function (keyframes, options) {
                    const animation = animate.call(this, keyframes, options);
                    if (options?.duration === 420 && this.matches(".chat-composer")) {
                        animation.pause();
                        animation.currentTime = 90;
                    }
                    return animation;
                };
            })();""")
            motion = mctx.new_page()
            trace.watch(motion, "transition")
            motion.on("pageerror", lambda error: errors.append(f"transition pageerror: {error}"))
            motion.goto(args.url)
            expect(motion.locator(".voice-gem-button")).to_be_visible(timeout=20000)
            expect(motion.get_by_role("heading", name="Needs your decision")).to_be_visible(timeout=20000)
            gem_btn = motion.locator(".voice-gem-button")
            gem_btn.press("Enter")
            expect(motion.get_by_text("Listening — speak now", exact=True)).to_be_visible(timeout=15000)
            expect(motion.get_by_role("heading", name="How can I help?")).to_be_in_viewport()
            expect(motion.get_by_role("heading", name="Needs your decision")).to_be_in_viewport()
            stop_btn = motion.locator("button.voice-cover-stop")
            expect(stop_btn).to_be_visible()
            expect(stop_btn).to_be_focused()
            expect(motion.locator(".voice-pill")).to_have_attribute("data-covered", "true")
            shot(motion, "home-listening", width)
            motion.wait_for_function(
                """() => {
                    const comp = document.querySelector('.chat-composer');
                    return comp && comp.getAnimations().some(a => a.currentTime === 90 && a.playState === 'paused');
                }""",
                timeout=15000,
            )
            expect(stop_btn).to_be_focused()
            assert motion.evaluate("document.activeElement !== document.body")
            shot(motion, "transition", width)
            mctx.close()

        # 3. Jobs, Job detail (+ contextual Stop/Retry), Inbox, Connections
        nav = page.get_by_role("navigation", name="Workspace", exact=True)
        if not args.chat_only:
            nav.get_by_role("button", name="Jobs", exact=True).click()
            expect(page.locator(".job-record").filter(has_text="Procure")).to_contain_text("Needs your decision")
            capture("jobs")

            page.locator(".job-record").filter(has_text="Procure").click()
            expect(page.locator(".job-overview")).to_contain_text("1,329,000", timeout=30000)
            capture("job")

            resize(*SIZES[-1])
            page.get_by_role("button", name="Search jobs and navigate").click()
            expect(page.get_by_role("dialog", name="Search jobs and navigate")).to_be_visible()
            assert_layout(page, "search", 390)
            page.keyboard.press("Escape")
            page.get_by_label("More job views").click()
            assert_layout(page, "more job views", 390)
            page.get_by_role("button", name="Evidence", exact=True).click()
            expect(page.get_by_text("Quote from Cobalt Switchgear", exact=False)).to_be_visible()
            assert_layout(page, "evidence", 390)
            page.get_by_role("button", name="Decisions").click()
            expect(page.locator(".decision-offer")).to_contain_text("1,329,000")
            assert_layout(page, "decisions", 390)
            page.get_by_role("button", name="Overview", exact=True).click()
            resize(*SIZES[0])

            page.get_by_role("button", name="Explain it to me", exact=True).click()
            dialog = page.get_by_role("dialog", name=f"Ask {PRODUCT_NAME} in context")
            expect(dialog).to_be_visible()
            expect(dialog.locator(".context-chat-heading")).to_contain_text("Procure")
            with page.expect_request(lambda request: request.url.endswith("/api/assistant/chat")) as contextual:
                dialog.get_by_role("button", name="Explain it to me").click()
            ctx_body = contextual.value.post_data_json
            assert ctx_body["page_context"]["job_id"] and ctx_body["page_context"]["request_id"], ctx_body
            assert ctx_body["input_mode"] == "text", ctx_body
            dialog.get_by_role("button", name="Stop", exact=True).click()
            expect(dialog.get_by_role("alert")).to_contain_text("Response stopped.")
            expect(dialog.get_by_role("button", name="Retry")).to_be_visible()
            dialog.get_by_role("button", name="Close chat").click()

            nav.get_by_role("button", name="Inbox").click()
            expect(page.locator(".decision-offer")).to_contain_text("1,329,000", timeout=30000)
            capture("inbox")

            page.get_by_role("button", name="Settings", exact=True).click()
            expect(page.get_by_role("heading", name="Messages awaiting assignment")).to_be_visible()
            expect(page.get_by_text("No sends to reconcile")).to_be_visible()
            capture("connections")
            resize(*SIZES[-1])
            nav.get_by_role("button", name=f"Ask {PRODUCT_NAME}").click()
            page.get_by_role("button", name=re.compile("Recent activity")).click()
            activity = page.get_by_role("dialog", name="Recent activity")
            expect(activity).to_be_visible()
            assert activity.evaluate("element => element.matches(':modal')")
            expect(activity).to_contain_text("Cobalt Switchgear")
            shot(page, "activity", 390)
            page.keyboard.press("Escape")
            expect(activity).to_be_hidden()
            resize(*SIZES[0])

        # 4. Simulated 503 unavailable state
        nav.get_by_role("button", name=f"Ask {PRODUCT_NAME}").click()
        trace.simulated = True
        page.route(
            "**/api/assistant/chat",
            lambda route: route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"error": {"message": "Assistant provider unavailable"}}),
            ),
        )
        status_503, _ = ask("What needs my review?")
        assert status_503 == 503
        expect(page.get_by_role("alert").filter(has_text=f"{PRODUCT_NAME} can’t answer right now.")).to_be_visible()
        expect(page.get_by_role("button", name="Retry")).to_be_visible()
        expect(page.locator('[data-answer-announcement][aria-live="polite"]')).to_have_count(1)
        shot(page, "unavailable", 1440)
        resize(*SIZES[-1])
        shot(page, "unavailable", 390)
        mute = page.get_by_role("button", name="Mute voice")
        mute.click()
        expect(mute).to_have_attribute("aria-pressed", "true")
        mute.click()
        expect(mute).to_have_attribute("aria-pressed", "false")
        resize(*SIZES[0])
        page.unroute("**/api/assistant/chat")
        trace.simulated = False
        page.goto(args.url)
        expect(page.locator(".home-request").first).to_be_visible(timeout=30000)

        # 4b. Voice pending-send window verification (real local faster-whisper transcription)
        vctx = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            permissions=["microphone"],
            timezone_id="Asia/Kolkata",
        )
        vpage = vctx.new_page()
        trace.watch(vpage, "voice")
        vpage.on("pageerror", lambda error: errors.append(f"voice pageerror: {error}"))
        vpage.goto(args.url)
        expect(vpage.locator(".voice-gem-button")).to_be_visible(timeout=20000)
        vpage.locator(".voice-gem-button").press("Enter")
        expect(vpage.locator("button.voice-cover-stop")).to_be_focused(timeout=15000)
        expect(vpage.locator(".voice-status")).to_contain_text("Sending…", timeout=60000)
        expect(vpage.locator(".voice-pill")).to_have_attribute("data-covered", "false")
        expect(vpage.locator('.voice-status [aria-live="polite"]')).to_contain_text("Sending…")
        cancel = vpage.locator(".voice-status").get_by_role("button", name="Cancel")
        edit = vpage.locator(".voice-status").get_by_role("button", name="Edit")
        vpage.keyboard.press("Tab")
        expect(cancel).to_be_focused()
        vpage.wait_for_timeout(2200)
        expect(cancel).to_be_focused()
        vpage.keyboard.press("Tab")
        expect(edit).to_be_focused()
        voice_device = vctx.new_cdp_session(vpage)
        shot(vpage, "voice-pending", 1440)
        vpage.set_viewport_size({"width": 390, "height": 844})
        voice_device.send("Emulation.setTouchEmulationEnabled", {"enabled": True})
        shot(vpage, "voice-pending", 390)
        vpage.set_viewport_size({"width": 1440, "height": 1000})
        voice_device.send("Emulation.setTouchEmulationEnabled", {"enabled": False})
        vpage.keyboard.press("Enter")
        expect(vpage.get_by_role("textbox", name=f"Message {PRODUCT_NAME}")).not_to_be_empty()
        voice_transcribed_text = vpage.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").input_value()
        vpage.locator(".voice-gem-button").click()
        expect(vpage.locator(".voice-status")).to_contain_text("Sending…", timeout=60000)
        edit.hover()
        vpage.wait_for_timeout(2200)
        expect(edit).to_be_visible()
        vpage.keyboard.press("Escape")
        expect(edit).to_have_count(0)
        expect(vpage.locator(".voice-gem-button")).to_be_focused()
        vctx.close()

        # 5. Live chat thread + action card + suggestions + money review + history + receipt + stale
        live_summary: dict[str, object] = {
            "voice_transcribed_text": voice_transcribed_text,
        }
        if args.skip_live_chat:
            live_summary.update(
                {
                    "live_chat": "UNAVAILABLE (provider quota)",
                    "chat_steps": {
                        "thread": "UNAVAILABLE (provider quota)",
                        "money_review": "UNAVAILABLE (provider quota)",
                        "history": "UNAVAILABLE (provider quota)",
                        "receipt": "UNAVAILABLE (provider quota)",
                        "stale": "UNAVAILABLE (provider quota)",
                    },
                    "assertions": {
                        "voice_focus_cancel_edit_escape_and_pause": "passed",
                        "mobile_44px_targets": "passed",
                        "live_answer_announcement_region": "passed (live reply pending provider quota)",
                        "visible_copy": "passed",
                        "page_errors_and_overflow": "none",
                    },
                }
            )
            assert not errors, errors
            live_summary.update(trace.counts())
            (args.out / "capture-summary.json").write_text(
                json.dumps(live_summary, indent=2) + "\n", encoding="utf-8"
            )
            print(json.dumps(live_summary, indent=2))
            browser.close()
            return

        status_code, reply = ask(BRIEF_PROMPT)
        live_summary["chat_status"] = status_code
        assert status_code == 200, (status_code, reply)
        expect(page.locator(".assistant-card").first).to_contain_text("Cobalt Switchgear")
        expect(page.get_by_text("Open the current review or job details.")).to_have_count(0)
        expect(page.locator(".chat-suggestions").last).to_be_visible()
        capture("thread", ".chat-suggestions")

        code, explanation = ask(EXPLAIN_PROMPT, keep_reading=True)
        assert code == 200 and explanation["sections"], explanation
        reasons = page.locator(".chat-turn").last.locator(".answer-section").first
        expect(reasons).to_be_in_viewport()
        shot(page, "explanation-open", SIZES[0][0])

        # Stage money action
        s1, first = ask(MONEY_PROMPT)
        assert s1 == 200 and first["thread_id"] == reply["thread_id"], (s1, first)
        first_card = page.locator(".money-card").last
        if first_card.get_by_role("button", name="Review", exact=True).is_visible():
            first_card.get_by_role("button", name="Review", exact=True).click()
        expect(first_card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        expect(first_card).to_contain_text("1,329,000")
        expect(first_card).to_contain_text("Budget cap")
        expect(first_card).to_contain_text("Need date")
        expect(first_card).to_contain_text("Type or tap to confirm")
        expect(first_card).to_contain_text("Approval creates an unissued draft. No supplier notification.")
        expect(first_card.locator("details").filter(has_text="Vendor code")).to_have_js_property("open", False)
        assert_latest_confirm(page)
        shot(page, "money-review", SIZES[0][0])

        # Start a second thread so the rail has 2+ threads
        page.get_by_role("button", name="New conversation").click()
        resize(*SIZES[-1])
        page.emulate_media(reduced_motion="reduce")
        s2, second = ask(MONEY_PROMPT)
        assert s2 == 200 and second["thread_id"] != first["thread_id"], (s2, second)
        assert ask(EXPLAIN_PROMPT)[0] == 200
        expect(page.locator(".chat-turn").last.locator(".answer-section").first).to_be_in_viewport()
        shot(page, "explanation-open", SIZES[-1][0])
        s2, second = ask(MONEY_PROMPT)
        assert s2 == 200, second
        second_card = page.locator(".money-card").last
        if second_card.get_by_role("button", name="Review", exact=True).is_visible():
            second_card.get_by_role("button", name="Review", exact=True).click()
        expect(second_card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        assert_latest_confirm(page)
        shot(page, "money-review", SIZES[-1][0])
        page.emulate_media(reduced_motion="no-preference")

        # Reload -> history persists -> capture history rail at all 3 viewports
        page.reload()
        for width, height in SIZES:
            resize(width, height)
            page.get_by_role("button", name="Recent chats").click()
            expect(page.locator(".history-items button")).to_have_count(2)
            shot(page, "history", width)
            page.keyboard.press("Escape")
        resize(*SIZES[0])

        page.get_by_role("button", name="Recent chats").click()
        page.locator(".history-items button").filter(has_text=MONEY_PROMPT[:60]).first.click()
        expect(page.locator(".money-card").last.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()

        # Verify voice never confirms money (POST /execute with input_mode: "voice" -> 403/400)
        money_action = next(action for action in second["actions"] if action["money"])
        voice_exec_status = page.evaluate(
            """async ({id, threadId}) => {
                const {authHeaders} = await import('/src/api.ts');
                const r = await fetch(`/api/assistant/actions/${encodeURIComponent(id)}/execute`, {
                    method: 'POST',
                    headers: authHeaders({'Content-Type': 'application/json'}),
                    body: JSON.stringify({thread_id: threadId, confirm: true, input_mode: 'voice'})
                });
                return r.status;
            }""",
            {"id": money_action["id"], "threadId": second["thread_id"]},
        )
        assert voice_exec_status in (400, 403), voice_exec_status

        # Confirm once and show the resulting receipt.
        job_id = money_action["job_id"]
        before = ledger(job_id)
        if args.confirm_by == "tap":
            with page.expect_response(lambda response: response.url.endswith("/execute")) as tapped:
                page.locator(".money-card").last.get_by_role("button", name="Confirm", exact=True).click()
            assert tapped.value.status == 200
            receipt = tapped.value.json()["receipt"]
        else:
            s_ok, approved = ask("confirm")
            assert s_ok == 200
            (receipt,) = approved["executed"]
        assert receipt["status"] == "APPROVED" and receipt["job_id"] == job_id, receipt
        receipt_card = page.get_by_role("region", name="Action receipt").last
        expect(receipt_card).to_contain_text("drafted, unissued, supplier not notified")
        expect(receipt_card).to_contain_text(receipt["purchase_order_draft"]["po_number"])
        expect(receipt_card).to_contain_text("1,329,000")
        expect(receipt_card.locator("details")).to_have_js_property("open", False)
        expect(page.get_by_role("button", name="Review the draft and next steps")).to_be_visible()
        expect(page.locator(".topbar-nav .nav-count")).to_have_count(0, timeout=2000)
        expect(page.locator(".activity-count")).to_have_count(0, timeout=2000)
        capture("receipt", ".chat-receipt")
        resize(*SIZES[-1])
        receipt_card.get_by_text("Technical details", exact=True).click()
        expect(receipt_card.get_by_text("request_hash", exact=False)).to_be_visible()
        expect(receipt_card.get_by_text("job status", exact=True)).to_have_count(0)
        shot(page, "receipt-technical", SIZES[-1][0])
        resize(*SIZES[0])
        expect(page.locator(".money-card").last.get_by_role("button", name="Confirm", exact=True)).to_have_count(0)
        _, repeated = ask("confirm")
        assert not repeated.get("executed"), repeated
        after = ledger(job_id)
        before_drafts = [entry for entry in before if entry["action"] == "create_po_draft"]
        after_drafts = [entry for entry in after if entry["action"] == "create_po_draft"]
        assert len(after_drafts) == len(before_drafts) + 1, after_drafts

        page.reload()
        page.get_by_role("button", name="Recent chats").click()
        history_item = page.locator(".history-items button").filter(has_text=MONEY_PROMPT[:60]).first
        with page.expect_response(lambda response: response.url.endswith(f"/threads/{second['thread_id']}")) as restored:
            history_item.click()
        stored = [message["reply"] for message in restored.value.json()["messages"] if "reply" in message]
        assert any(
            action.get("receipt", {}).get("action_id") == money_action["id"]
            for reply in stored for action in reply.get("actions", [])
        ), "The completed card must be replayed with its persisted receipt"
        expect(page.get_by_role("region", name="Action receipt")).to_have_count(1)
        expect(page.get_by_role("region", name="Action receipt")).to_contain_text("drafted, unissued, supplier not notified")

        # Exercise both compatible payload shapes against the persisted thread.
        restored_url = f"**/api/assistant/threads/{second['thread_id']}"
        for include_embedded in (True, False):
            def without_executed(route):
                response = route.fetch()
                data = response.json()
                for message in data["messages"]:
                    reply = message.get("reply", {})
                    reply.pop("executed", None)
                    if not include_embedded:
                        for action in reply.get("actions", []):
                            action.pop("receipt", None)
                route.fulfill(response=response, json=data)

            page.route(restored_url, without_executed)
            page.get_by_role("button", name="Recent chats").click()
            with page.expect_response(lambda response: response.url.endswith(f"/threads/{second['thread_id']}")):
                history_item.click()
            card = page.locator(".money-card").last
            if include_embedded:
                expect(page.get_by_role("region", name="Action receipt").first).to_contain_text("drafted, unissued, supplier not notified")
            else:
                expect(card).to_contain_text("Completed — receipt unavailable")
                expect(card.get_by_role("link", name="open job")).to_have_attribute("href", f"?view=detail&job={job_id}")
            page.unroute(restored_url)

        # Earlier thread's staged money action now hits 409 STALE
        page.get_by_role("button", name="Recent chats").click()
        page.locator(".history-items button").filter(has_text=BRIEF_PROMPT[:60]).click()
        original_card = page.locator(".money-card").last
        try_confirm = original_card.get_by_role("button", name="Confirm", exact=True)
        expect(try_confirm).to_be_enabled()
        with page.expect_response(lambda response: response.url.endswith("/execute")) as stale_resp:
            try_confirm.click()
        assert stale_resp.value.status == 409 and stale_resp.value.json()["error"]["code"] == "STALE"
        expect(original_card).to_contain_text("Superseded")
        capture("stale", ".money-card")
        assert ledger(job_id) == after
        original_card.get_by_role("button", name="Open current review").click()
        expect(page.get_by_role("heading", name="Review requests")).to_be_visible()
        live_summary["live_chat"] = "ok"
        live_summary["voice_confirm_rejected_status"] = voice_exec_status
        live_summary["receipt_after_reload"] = True
        live_summary["receipt_compatibility"] = ["action.receipt", "executed", "missing with job link"]
        live_summary["confirmed_by"] = args.confirm_by

        assert not errors, errors
        live_summary["assertions"] = {
            "voice_focus_cancel_edit_escape_and_pause": "passed",
            "mobile_44px_targets": "passed",
            "live_answer_announcement": "passed",
            "visible_copy": "passed",
            "page_errors_and_overflow": "none",
        }
        live_summary["provider_503_retries"] = provider_retries
        live_summary.update(trace.counts())
        (args.out / "capture-summary.json").write_text(
            json.dumps(live_summary, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(live_summary, indent=2))
        browser.close()


if __name__ == "__main__":
    main()
