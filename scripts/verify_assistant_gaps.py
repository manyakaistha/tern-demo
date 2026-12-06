"""Verify the remaining Assistant redesign verification gaps (Gaps 1, 2, 3, and 5).

Usage:
    uv run --no-project --with playwright python scripts/verify_assistant_gaps.py \
        --url http://127.0.0.1:5443 \
        --amberd-url http://127.0.0.1:8980 \
        --token <AMBER_TOKEN> \
        --out docs/design/assistant-redesign/evidence/gaps \
        --voice-audio var/voice_sample.wav \
        --confirm-audio var/confirm_voice.wav
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capture_assistant_ui import MONEY_PROMPT, SIZES, assert_layout  # noqa: E402
from brand import PRODUCT_NAME

ROUTINE_PROMPTS = [
    "Summarize the current open jobs and statuses.",
    "Summarize the current open jobs and their statuses.",
    "Summarize the current open jobs and status.",
]


def api_json(
    base_url: str,
    path: str,
    token: str,
    *,
    method: str = "GET",
    body: dict | None = None,
) -> tuple[int, dict | list]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def run_gap3_history_and_routines(
    *,
    url: str,
    amberd_url: str,
    token: str,
    out: Path,
) -> dict:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            permissions=["microphone"],
            timezone_id="Asia/Kolkata",
        )
        page = context.new_page()
        device = context.new_cdp_session(page)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def resize(width: int, height: int) -> None:
            device.send("Emulation.setTouchEmulationEnabled", {"enabled": width == 390})
            page.set_viewport_size({"width": width, "height": height})

        def ask(prompt: str) -> dict:
            page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill(prompt)
            with page.expect_response(
                lambda r: r.url.endswith("/api/assistant/chat"),
                timeout=120000,
            ) as ev:
                page.get_by_role("button", name="Send message").click()
            assert ev.value.status == 200, (ev.value.status, ev.value.text())
            expect(page.locator(".amber-message").last).to_be_visible()
            page.wait_for_timeout(300)
            return ev.value.json()

        page.goto(url)
        expect(page.locator(".hero-voice button")).to_be_visible(timeout=45000)

        # Create 4 distinct conversations (including 3 near-identical prompts for routine detection).
        prompts = [
            f"What has {PRODUCT_NAME} completed so far?",
            *ROUTINE_PROMPTS,
        ]
        thread_ids: list[str] = []
        for idx, prompt in enumerate(prompts):
            if idx > 0:
                page.get_by_role("button", name="New conversation").click()
            reply = ask(prompt)
            thread_ids.append(reply["thread_id"])
        assert len(set(thread_ids)) >= 4, thread_ids

        detect_status, detect_body = api_json(
            amberd_url,
            "/api/assistant/routines/detect",
            token,
            method="POST",
            body={},
        )
        assert detect_status == 200, (detect_status, detect_body)

        _, routines = api_json(amberd_url, "/api/assistant/routines", token)
        assert len(routines) >= 1, routines

        # Reload, open expanded rail at 1440 and 390 (mobile uses History top-bar control).
        page.reload()
        expect(page.locator(".history-rail")).to_be_visible(timeout=30000)

        # 1440 desktop expanded rail
        resize(1440, 1000)
        page.get_by_role("button", name="Recent chats").click()
        expect(page.locator(".history-items button")).to_have_count(4)
        expect(page.locator(".routine-items .routine-button").first).to_be_visible()
        expect(page.locator(".routine-items .routine-button").first).to_contain_text("Run again")
        assert_layout(page, "history-routines", 1440)
        page.screenshot(path=str(out / "history-routines-1440.png"))
        page.keyboard.press("Escape")

        # 390 mobile expanded rail via History top-bar button
        resize(390, 844)
        page.wait_for_timeout(100)
        history_btn = page.get_by_role("button", name="History, recent chats")
        expect(history_btn).to_be_visible()
        history_btn.click()
        expect(page.locator(".history-items button")).to_have_count(4)
        expect(page.locator(".routine-items .routine-button").first).to_be_visible()
        assert_layout(page, "history-routines", 390)
        page.screenshot(path=str(out / "history-routines-390.png"))

        # Click "Run again" and assert it produces a real reply.
        resize(1440, 1000)
        page.wait_for_timeout(100)
        if not page.locator(".routine-items .routine-button").first.is_visible():
            page.get_by_role("button", name="Recent chats").click()
        with page.expect_response(
            lambda r: "/api/assistant/routines/" in r.url and r.url.endswith("/run"),
            timeout=120000,
        ) as run_ev:
            page.locator(".routine-items .routine-button").first.click()
        assert run_ev.value.status == 200, (run_ev.value.status, run_ev.value.text())
        run_body = run_ev.value.json()
        assert run_body.get("summary"), run_body
        expect(page.locator(".answer-summary").last).to_be_visible()
        assert not errors, errors
        browser.close()
        return {
            "thread_count": len(set(thread_ids)),
            "detect": detect_body,
            "routines_count": len(routines),
            "routine_run_status": run_ev.value.status,
            "routine_run_summary": run_body["summary"],
            "screenshots": ["history-routines-1440.png", "history-routines-390.png"],
        }


def run_gap1_and_gap2_voice_cannot_confirm_and_shell_refresh(
    *,
    url: str,
    amberd_url: str,
    token: str,
    out: Path,
    confirm_audio: Path,
) -> dict:
    assert confirm_audio.exists(), confirm_audio
    with sync_playwright() as p:
        browser = p.chromium.launch(
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={confirm_audio.resolve()}",
            ]
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            permissions=["microphone"],
            timezone_id="Asia/Kolkata",
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(url)
        expect(page.locator(".hero-voice button")).to_be_visible(timeout=45000)

        # Verify initial badges show 1 open request.
        inbox_badge = page.locator(".topbar-nav .nav-count")
        activity_badge = page.locator(".activity-count")
        expect(inbox_badge).to_have_text("1")
        expect(activity_badge).to_have_text("1")

        # Stage the Cobalt money card by typing.
        page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill(MONEY_PROMPT)
        with page.expect_response(lambda r: r.url.endswith("/api/assistant/chat"), timeout=120000) as stage_ev:
            page.get_by_role("button", name="Send message").click()
        assert stage_ev.value.status == 200, (stage_ev.value.status, stage_ev.value.text())
        card = page.locator(".money-card").last
        if card.get_by_role("button", name="Review", exact=True).is_visible():
            card.get_by_role("button", name="Review", exact=True).click()
        expect(card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        expect(page.locator(".chat-receipt")).to_have_count(0)

        # Speak "confirm" through the fake mic and let it auto-send.
        voice_requests: list[dict] = []

        def on_req(req):
            if req.url.endswith("/api/assistant/chat") and req.method == "POST":
                voice_requests.append(req.post_data_json)

        page.on("request", on_req)
        with page.expect_response(lambda r: r.url.endswith("/api/assistant/chat"), timeout=120000) as voice_ev:
            page.locator(".compact-voice button").click()
        assert voice_ev.value.status == 200, (voice_ev.value.status, voice_ev.value.text())
        assert voice_requests, "Expected POST /api/assistant/chat from voice auto-send"
        voice_req = dict(voice_requests[-1])
        assert voice_req["input_mode"] == "voice", voice_req
        voice_reply = voice_ev.value.json()
        assert not voice_reply.get("executed"), voice_reply

        expect(page.locator(".chat-receipt")).to_have_count(0)
        expect(card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        expect(page.locator(".answer-summary").last).to_contain_text(
            "typed or tapped confirmation"
        )
        page.locator(".amber-message").last.scroll_into_view_if_needed()
        page.wait_for_timeout(300)
        page.screenshot(path=str(out / "voice-confirm-rejected-1440.png"))

        # Now type "confirm" and assert exactly one receipt appears AND shell badges drop immediately.
        page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill("confirm")
        with page.expect_response(lambda r: r.url.endswith("/api/assistant/chat"), timeout=120000) as typed_ev:
            page.get_by_role("button", name="Send message").click()
        assert typed_ev.value.status == 200, (typed_ev.value.status, typed_ev.value.text())
        typed_reply = typed_ev.value.json()
        assert len(typed_reply.get("executed") or []) == 1, typed_reply
        expect(page.locator(".chat-receipt")).to_have_count(1)
        expect(page.locator(".chat-receipt").last).to_contain_text("approved")

        # Gap 2: shell badges must drop right away (<2s, well before 6s/10s polling).
        expect(inbox_badge).to_have_count(0, timeout=2000)
        expect(activity_badge).to_have_count(0, timeout=2000)

        _, brief_after = api_json(amberd_url, "/api/assistant/brief", token)
        _, next_actions_after = api_json(amberd_url, "/api/workspace/next-actions", token)
        _, jobs_after = api_json(amberd_url, "/api/jobs", token)
        assert brief_after["total_requests"] == 0, brief_after["total_requests"]
        assert next_actions_after["total"] == 0, next_actions_after["total"]
        assert sum(j["open_hitl"] for j in jobs_after["jobs"]) == 0, jobs_after

        page.locator(".chat-receipt").last.scroll_into_view_if_needed()
        page.wait_for_timeout(300)
        page.screenshot(path=str(out / "shell-refreshed-after-confirm-1440.png"))
        assert not errors, errors
        browser.close()
        return {
            "voice_request_input_mode": voice_req["input_mode"],
            "voice_message_transcribed": voice_req["message"],
            "voice_reply_summary": voice_reply.get("summary"),
            "receipt_count_after_voice": 0,
            "receipt_count_after_typed_confirm": 1,
            "inbox_badge_dropped": True,
            "activity_badge_dropped": True,
            "brief_total_requests_after": brief_after["total_requests"],
            "next_actions_total_after": next_actions_after["total"],
        }


def run_gap5_real_speech(
    *,
    url: str,
    voice_audio: Path,
    out: Path,
) -> dict:
    assert voice_audio.exists(), voice_audio
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={voice_audio.resolve()}",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            permissions=["microphone"],
            timezone_id="Asia/Kolkata",
        )
        # Non-invasive observation only (NO speechSynthesis shim/replacement).
        context.add_init_script(
            """
            window.__realSpeechObs = {
              streams: [],
              utterances: [],
              speakingTrackStates: [],
              onendCount: 0,
              onerrorCount: 0,
            };
            const origGUM = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            navigator.mediaDevices.getUserMedia = async (...args) => {
              const stream = await origGUM(...args);
              window.__realSpeechObs.streams.push(stream);
              return stream;
            };
            if (window.speechSynthesis && typeof window.speechSynthesis.speak === 'function') {
              const origSpeak = window.speechSynthesis.speak.bind(window.speechSynthesis);
              window.speechSynthesis.speak = function(utterance) {
                const entry = {
                  text: utterance.text,
                  lang: utterance.lang,
                  voice: utterance.voice ? utterance.voice.name : null,
                  startedAt: performance.now(),
                  endedAt: null,
                  erroredAt: null,
                  error: null,
                  tracksEndedAtSpeakCall: window.__realSpeechObs.streams.every(
                    s => s.getTracks().every(t => t.readyState === 'ended')
                  ),
                };
                utterance.addEventListener('end', () => {
                  entry.endedAt = performance.now();
                  window.__realSpeechObs.onendCount += 1;
                });
                utterance.addEventListener('error', (ev) => {
                  entry.erroredAt = performance.now();
                  entry.error = ev.error || 'error';
                  window.__realSpeechObs.onerrorCount += 1;
                });
                window.__realSpeechObs.utterances.push(entry);
                return origSpeak(utterance);
              };
            }
            """
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(url)
        expect(page.locator(".hero-voice button")).to_be_visible(timeout=30000)

        # Trigger a real voice turn and wait for assistant reply + speechSynthesis.
        with page.expect_response(lambda r: r.url.endswith("/api/assistant/chat"), timeout=120000) as ev:
            page.locator(".hero-voice button").click()
        assert ev.value.status == 200
        reply = ev.value.json()

        pill = page.locator(".compact-voice button.voice-pill")
        # Observe pill state transitions for up to 25 seconds without interrupting.
        states_seen: list[str] = []
        tracks_ended_while_speaking: bool | None = None
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            st = pill.get_attribute("data-state") or ""
            if not states_seen or states_seen[-1] != st:
                states_seen.append(st)
            if st == "speaking":
                ended_now = page.evaluate(
                    "window.__realSpeechObs.streams.every(s => s.getTracks().every(t => t.readyState === 'ended'))"
                )
                tracks_ended_while_speaking = (
                    ended_now if tracks_ended_while_speaking is None else (tracks_ended_while_speaking and ended_now)
                )
            if "speaking" in states_seen and st == "listening":
                break
            page.wait_for_timeout(150)

        obs = page.evaluate(
            """() => ({
                voicesCount: window.speechSynthesis ? window.speechSynthesis.getVoices().length : 0,
                onendCount: window.__realSpeechObs.onendCount,
                onerrorCount: window.__realSpeechObs.onerrorCount,
                utterances: window.__realSpeechObs.utterances,
                totalStreams: window.__realSpeechObs.streams.length,
                latestStreamLive: window.__realSpeechObs.streams.at(-1)?.getTracks().some(t => t.readyState === 'live') ?? false,
                pillState: document.querySelector('.compact-voice button.voice-pill')?.getAttribute('data-state'),
            })"""
        )
        # Cleanly stop listening before closing.
        if obs["pillState"] == "listening":
            pill.click()
        page.screenshot(path=str(out / "real-speech-headed.png"))
        browser.close()
        return {
            "spoken_summary": reply.get("spoken_summary"),
            "states_seen": states_seen,
            "tracks_ended_during_speaking": tracks_ended_while_speaking,
            "speech_synthesis_onend_fired": obs["onendCount"] > 0,
            "listening_resumed": "listening" in states_seen[states_seen.index("speaking"):]
            if "speaking" in states_seen
            else False,
            **obs,
            "errors": errors,
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:5443")
    parser.add_argument("--amberd-url", default="http://127.0.0.1:8980")
    parser.add_argument("--token", required=True)
    parser.add_argument("--out", type=Path, default=Path("docs/design/assistant-redesign/evidence/gaps"))
    parser.add_argument("--voice-audio", type=Path, default=Path("var/voice_sample.wav"))
    parser.add_argument("--confirm-audio", type=Path, default=Path("var/confirm_voice.wav"))
    parser.add_argument(
        "--only",
        choices=("all", "gap12", "gap3", "gap5"),
        default="all",
    )
    args = parser.parse_args()
    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
    args.out.mkdir(parents=True, exist_ok=True)

    report: dict[str, object] = {}
    if args.only in ("all", "gap3"):
        report["gap3_history_routines"] = run_gap3_history_and_routines(
            url=args.url,
            amberd_url=args.amberd_url,
            token=args.token,
            out=args.out,
        )
    if args.only in ("all", "gap5"):
        report["gap5_real_speech"] = run_gap5_real_speech(
            url=args.url,
            voice_audio=args.voice_audio,
            out=args.out,
        )
    if args.only in ("all", "gap12"):
        report["gap1_gap2_voice_confirm_and_refresh"] = run_gap1_and_gap2_voice_cannot_confirm_and_shell_refresh(
            url=args.url,
            amberd_url=args.amberd_url,
            token=args.token,
            out=args.out,
            confirm_audio=args.confirm_audio,
        )

    out_json = args.out / f"gaps-{args.only}-report.json"
    out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
