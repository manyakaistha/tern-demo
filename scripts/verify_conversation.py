"""Verify the local demo's real browser, Codex CLI and local transcription path.

Run with uv run --no-project --with playwright python scripts/verify_conversation.py
--out var/chat-proof --audio var/confirm.wav. Use a 48 kHz mono PCM WAV saying
"Yes, approve." followed by at least two seconds of silence.
"""

import argparse
import json
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright
from brand import PRODUCT_NAME

BRIEF_PROMPT = "What needs my review? Show the current supplier decision, a Review request action, and suggested next steps."
MONEY_PROMPT = "Stage the Cobalt Switchgear approval. Show the current evidence and tell me what confirming will do."
CONFIRMATION = re.compile(r"(?:confirm|yes,? approve|approve it)[.!]?", re.IGNORECASE)

# Keep real getUserMedia, MediaRecorder, local ASR and chat. Hold browser TTS
# at the synthesis boundary so headless Chromium can reliably check mic gating.
VOICE_PROBE = """
window.amberVoiceProbe = { streams: [], levels: [], spoken: [] };
const probe = window.amberVoiceProbe;
const capture = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
navigator.mediaDevices.getUserMedia = async (...args) => {
    const stream = await capture(...args);
    probe.streams.push(stream);
    return stream;
};
probe.hasLiveTrack = () => probe.streams.some(
    stream => stream.getTracks().some(track => track.readyState === 'live')
);
new MutationObserver(changes => {
    for (const { target } of changes) {
        if (target.matches('.voice-pill[data-state="listening"]')) {
            probe.levels.push(Number(target.dataset.level));
        }
    }
}).observe(document, { subtree: true, attributes: true, attributeFilter: ['data-level'] });
let speaking;
Object.defineProperty(window, 'speechSynthesis', { value: {
    getVoices: () => [],
    cancel: () => { speaking = undefined; },
    speak: utterance => {
        speaking = utterance;
        probe.spoken.push({ text: utterance.text, liveTrack: probe.hasLiveTrack() });
    },
} });
probe.finishSpeech = () => {
    const utterance = speaking;
    speaking = undefined;
    utterance.onend();
};
"""


def chat_request(request):
    return request.method == "POST" and urlparse(request.url).path == "/api/assistant/chat"


def chat_response(response):
    return chat_request(response.request)


def send_text(page, prompt=None, *, scope=None, button="Send message"):
    scope = scope or page
    if prompt is not None:
        scope.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill(prompt)
    with page.expect_response(chat_response, timeout=120000) as pending:
        scope.get_by_role("button", name=button, exact=True).click()
    response = pending.value
    reply = response.json()
    assert response.ok, (response.status, reply)
    assert response.request.post_data_json["input_mode"] == "text"
    return reply


def stage_money(page, job_id):
    reply = send_text(page, MONEY_PROMPT)
    (action,) = [action for action in reply["actions"] if action["money"]]
    assert action["job_id"] == job_id and not reply.get("executed"), reply
    card = page.locator(".money-card").last
    expect(card).to_contain_text("1,329,000")
    review = card.get_by_role("button", name="Review", exact=True)
    if review.is_visible():
        with page.expect_response(lambda response: response.url.endswith("/stage")) as staged:
            review.click()
        assert staged.value.ok, staged.value.json()
    expect(card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
    expect(card).to_contain_text("Approval creates an unissued draft. No supplier notification.")
    return reply["thread_id"], action["id"]


def restore_thread(page, title, thread_id):
    page.get_by_role("button", name="Recent chats", exact=True).click()
    title_prefix = re.compile("^" + re.escape(title[:60]))
    with page.expect_response(lambda response: response.url.endswith(f"/threads/{thread_id}")) as restored:
        page.locator(".history-items").get_by_role("button", name=title_prefix).click()
    assert restored.value.ok and restored.value.json()["id"] == thread_id


def verify_denied(playwright, url, out, errors):
    # Chromium's fake-UI flag auto-allows microphone access, so exclude it here.
    browser = playwright.chromium.launch(
        executable_path=shutil.which("chromium"),
        args=["--no-sandbox", "--use-fake-device-for-media-stream"],
    )
    context = browser.new_context()
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    cdp = browser.new_browser_cdp_session()
    (context_id,) = cdp.send("Target.getBrowserContexts")["browserContextIds"]
    origin = urlparse(url)
    cdp.send("Browser.setPermission", {
        "browserContextId": context_id,
        "permission": {"name": "microphone"},
        "setting": "denied",
        "origin": f"{origin.scheme}://{origin.netloc}",
    })
    page.get_by_role("button", name=f"Talk to {PRODUCT_NAME}", exact=True).click()
    expect(page.get_by_role("button", name="Microphone access denied")).to_be_enabled()
    expect(page.locator(".voice-status")).to_contain_text("Microphone permission was denied.")
    page.screenshot(path=str(out / "microphone-denied.png"))
    browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5273")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--audio", type=Path, required=True)
    args = parser.parse_args()
    assert urlparse(args.url).hostname in ("localhost", "127.0.0.1"), "Loopback demo only"
    assert args.audio.is_file(), args.audio
    args.out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("chromium"),
            args=[
                "--no-sandbox",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={args.audio.resolve()}",
            ],
        )
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, permissions=["microphone"])
        context.add_init_script(VOICE_PROBE)
        page = context.new_page()
        errors, sent, checks = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: sent.append(request.post_data_json) if chat_request(request) else None)
        page.goto(args.url)
        expect(page.get_by_role("heading", name="How can I help?")).to_be_visible()
        expect(page.locator(".home-requests")).to_contain_text("Cobalt", timeout=30000)
        brief = page.evaluate("""async () => {
            const { authHeaders, demo } = await import('/src/api.ts');
            if (!await demo.status()) throw Error('Requires a running local demo');
            return (await fetch('/api/assistant/brief', { headers: authHeaders() })).json();
        }""")
        assert brief["status"]["chat"]["available"] and brief["status"]["voice"]["available"], brief["status"]
        assert brief["status"]["chat"]["provider"] == "codex" and brief["status"]["voice"]["provider"] == "local"
        assert "decision_nonce" not in json.dumps(brief)
        job = next(job for job in brief["jobs"] if job["open_requests"])

        def ledger():
            return page.evaluate(
                "async id => (await import('/src/api.ts')).api.ledger(id)", job["job_id"]
            )

        def drafts(entries):
            return [entry for entry in entries if entry["action"] == "create_po_draft" and entry["status"] == "COMMITTED"]

        before = ledger()
        assert not drafts(before), "Requires a fresh, unapproved demo"
        page.screenshot(path=str(args.out / "chat-home.png"))
        briefing = send_text(page, BRIEF_PROMPT)
        expect(page.locator(".amber-message")).to_contain_text("1,329,000")
        assert ledger() == before and not briefing.get("executed")
        checks.append("Read-only workspace briefing shows the current amount with no ledger effects")
        page.screenshot(path=str(args.out / "chat-briefing.png"))

        page.locator(".assistant-card").get_by_role("button", name="Review request", exact=True).click()
        expect(page.locator(".decision-offer")).to_contain_text("Cobalt", timeout=20000)
        expect(page.locator(".decision-actions")).to_be_visible()
        request_id = parse_qs(urlparse(page.url).query)["request"][0]
        page.get_by_role("button", name="Explain it to me", exact=True).click()
        dialog = page.get_by_role("dialog", name=f"Ask {PRODUCT_NAME} in context")
        expect(dialog.locator(".context-chat-heading")).to_contain_text(job["goal_text"])
        contextual = send_text(page, scope=dialog, button="Explain it to me")
        assert contextual["thread_id"] != briefing["thread_id"]
        assert contextual["page_context"] == {"job_id": job["job_id"], "view": "hitl", "request_id": request_id}
        expect(dialog.locator(".amber-message")).to_contain_text("1,329,000")
        dialog.screenshot(path=str(args.out / "contextual-dialog.png"))
        dialog.get_by_role("button", name="Close chat").click()
        page.get_by_role("navigation", name="Workspace").get_by_role("button", name=f"Ask {PRODUCT_NAME}").click()
        expect(page.locator(".user-message").get_by_text(BRIEF_PROMPT, exact=True)).to_be_visible()
        checks.append("Review action opens the job and request; contextual chat uses a separate thread and workspace chat survives navigation")

        stale_thread, stale_action = stage_money(page, job["job_id"])
        assert stale_thread == briefing["thread_id"]
        page.get_by_role("button", name="New conversation", exact=True).click()
        thread, action_id = stage_money(page, job["job_id"])
        assert thread != stale_thread and action_id != stale_action and ledger() == before
        card = page.locator(".money-card").first
        page.reload()
        restore_thread(page, MONEY_PROMPT, thread)
        expect(card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        checks.append("Two review threads staged without effects; the live review survives reload")

        status = page.locator(".voice-status")
        pill = page.locator(".chat-composer .voice-pill")

        def record_to_pending():
            page.get_by_role("button", name=f"Talk to {PRODUCT_NAME}", exact=True).click()
            page.mouse.move(8, 90)
            expect(status).to_contain_text("Sending…", timeout=60000)
            expect(pill).to_have_attribute("data-state", "pending-send")
            assert not page.evaluate("amberVoiceProbe.hasLiveTrack()")

        # Cancel and Edit both use actual transcribed audio, without submitting it.
        count = len(sent)
        record_to_pending()
        status.get_by_role("button", name="Cancel", exact=True).click()
        expect(pill).to_have_attribute("data-state", "idle")
        page.wait_for_timeout(2200)
        assert len(sent) == count
        record_to_pending()
        status.get_by_role("button", name="Edit", exact=True).click()
        box = page.get_by_role("textbox", name=f"Message {PRODUCT_NAME}")
        assert CONFIRMATION.fullmatch(box.input_value().strip()), box.input_value()
        page.wait_for_timeout(2200)
        assert len(sent) == count
        box.fill("")
        checks.append("Cancel discards the pending voice turn; Edit transfers the ASR text without sending")

        record_to_pending()
        expect(status.get_by_role("button", name="Cancel")).to_be_visible()
        expect(status.get_by_role("button", name="Edit")).to_be_visible()
        page.screenshot(path=str(args.out / "voice-pending.png"))
        assert len(sent) == count, "Chat request started before the cancel window elapsed"
        with page.expect_response(chat_response, timeout=15000) as automatic:
            page.wait_for_timeout(500)
            assert len(sent) == count, "Chat request started before the cancel window elapsed"
        voice_request = automatic.value.request.post_data_json
        voice_reply = automatic.value.json()
        assert automatic.value.ok and len(sent) == count + 1
        assert voice_request["input_mode"] == "voice" and voice_request["thread_id"] == thread
        assert CONFIRMATION.fullmatch(voice_request["message"].strip()), voice_request
        assert "typed or tapped confirmation" in voice_reply["text"] and not voice_reply.get("executed")
        assert ledger() == before
        expect(card.get_by_role("button", name="Confirm", exact=True)).to_be_enabled()
        checks.append("Real ASR auto-sends a spoken confirmation after the Cancel / Edit window; money stays staged and the ledger stays unchanged")

        expect(pill).to_have_attribute("data-state", "speaking")
        speech = page.evaluate("amberVoiceProbe.spoken")
        assert speech == [{"text": voice_reply["spoken_summary"], "liveTrack": False}], speech
        assert not page.evaluate("amberVoiceProbe.hasLiveTrack()")
        page.evaluate("amberVoiceProbe.finishSpeech()")
        expect(pill).to_have_attribute("data-state", "listening")
        page.locator(".voice-cover-stop").click()
        expect(pill).to_have_attribute("data-state", "idle")
        assert not page.evaluate("amberVoiceProbe.hasLiveTrack()")
        levels = page.evaluate("[...new Set(amberVoiceProbe.levels)].filter(level => level > 0)")
        assert levels and max(levels) > 0.05, levels
        checks.append("Mic tracks are closed during TTS and resume when speech ends; stopping releases them again")

        approved = send_text(page, "confirm")
        (receipt,) = approved["executed"]
        assert receipt["action_id"] == action_id and receipt["status"] == "APPROVED", receipt
        expect(page.locator(".chat-receipt").last).to_contain_text("drafted, unissued, supplier not notified")
        for _ in range(30):
            committed = drafts(ledger())
            if committed:
                break
            page.wait_for_timeout(500)
        assert len(committed) == 1, committed
        after = ledger()
        assert not send_text(page, "confirm").get("executed")
        assert ledger() == after
        page.screenshot(path=str(args.out / "typed-receipt.png"))
        checks.append("Typed confirmation produces an approved receipt and exactly one committed draft; repeat confirmation produces no effects")

        page.reload()
        restore_thread(page, MONEY_PROMPT, thread)
        expect(page.locator(".chat-receipt").last).to_contain_text("drafted, unissued, supplier not notified")
        restore_thread(page, BRIEF_PROMPT, stale_thread)
        with page.expect_response(lambda response: response.url.endswith("/execute")) as stale:
            page.locator(".money-card").get_by_role("button", name="Confirm", exact=True).click()
        assert stale.value.status == 409 and stale.value.json()["error"]["code"] == "STALE"
        expect(page.locator(".money-card")).to_contain_text("Superseded by a newer review.")
        assert ledger() == after
        checks.append("Approved receipt survives reload; earlier staged review returns 409 STALE and adds no effects")

        box.fill("What is still in draft?")
        page.get_by_role("button", name="Send message").click()
        page.get_by_role("button", name="Stop", exact=True).click()
        cancelled = page.locator(".chat-turn").last
        expect(cancelled.get_by_role("alert")).to_contain_text("Response stopped.")
        expect(cancelled).to_contain_text("What is still in draft?")
        expect(cancelled.get_by_role("button", name="Retry")).to_be_enabled()
        checks.append("Stop preserves the submitted question and offers Retry")

        page.get_by_role("button", name="New conversation", exact=True).click()
        page.emulate_media(reduced_motion="reduce")
        for width, height in [(820, 960), (390, 844)]:
            page.set_viewport_size({"width": width, "height": height})
            expect(page.get_by_role("heading", name="How can I help?")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            page.screenshot(path=str(args.out / f"chat-{width}.png"))
        checks.append("820px and 390px layouts have no horizontal overflow with reduced motion")

        page.route("**/api/assistant/chat", lambda route: route.fulfill(
            status=503, json={"error": {"message": "Assistant provider unavailable"}}
        ))
        box.fill("Can you summarize the draft?")
        page.get_by_role("button", name="Send message").click()
        failed = page.locator(".chat-turn").last
        expect(failed.get_by_role("alert")).to_contain_text(f"{PRODUCT_NAME} can’t answer right now.")
        expect(failed).to_contain_text("Can you summarize the draft?")
        expect(failed.get_by_role("button", name="Retry")).to_be_enabled()
        page.unroute("**/api/assistant/chat")
        checks.append("Simulated provider outage preserves the question and offers Retry")

        verify_denied(playwright, args.url, args.out, errors)
        checks.append("Browser-enforced microphone denial is visible and recoverable")
        assert not errors, errors
        report = {
            "status": "PASS",
            "checks": checks,
            "providers": brief["status"],
            "microphone": "Chromium speech-file microphone with real MediaRecorder and local ASR",
            "tts": "Controlled speechSynthesis shim; microphone tracks are real",
            "transcript": voice_request["message"],
            "audio_level_samples": levels,
            "voice_confirm_effects": len(drafts(before)),
            "committed_drafts_after_typed_confirm_and_stale_replay": len(drafts(after)),
            "typed_receipt_id": receipt["receipt_id"],
            "stale_status": stale.value.status,
            "browser_errors": errors,
        }
        output = json.dumps(report, indent=2) + "\n"
        (args.out / "conversation-verification.json").write_text(output)
        print(output, end="")
        browser.close()


if __name__ == "__main__":
    main()
