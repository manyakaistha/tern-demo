"""Drive the real Activity page against a running demo and save clean 1600x1000 screenshots.

    uv run --all-packages python scripts/demo.py --fresh --dir var/demo --token T --ui dev --manual-rev-b \
        --amberd-port 28700 --demo-port 28710 --ui-port 25173                                           # terminal 1
    AMBER_TOKEN=T uv run --with "playwright==1.57.0" python scripts/capture_activity_ui.py \
        --base http://127.0.0.1:25173 --amberd http://127.0.0.1:28700 --out docs/deck/assets/screens/activity
    # start it as soon as the demo prints "amberd up": the live step is caught while the demo seeds its first job

It checks behaviour, not just pixels. In order: the page loads and streams; a step the engine is genuinely running is shown as
one plain sentence ("Tern is ..."); the job parks on a decision ("Waiting on you: ...") and "Review and decide" really opens
that decision; the stepper and phase outcomes read in plain words (no ms, ids or tool names); the technical view is off by
default, turns on, is remembered across a reload, and reveals the step tree and timeline; history is one compact line per job;
the phone layout does not scroll sideways; reduced motion stops the spinner; and finally the REAL stop endpoint is used through
the page's own Stop dialog, ending in "Stopped by you at <time>: <reason>". Exit status is non-zero if any check fails.

Screens written: 01-right-now-running, 02-waiting-on-you, 03-timeline, 04-history, 05-stopped-by-you, 06-technical-details,
07-phone-390.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

SIZE = {"width": 1600, "height": 1000}
CHECKS: list[tuple[str, bool, str]] = []
# Words a non-technical reader should never meet in the default view.
NOISE = re.compile(r"\b\d+\s?ms\b|mcp\.call|tool calls?\b|step id|\bV-[A-Z]\b|sha256|span id", re.I)


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{' - ' + detail if detail else ''}", flush=True)


def settle(page: Page) -> None:
    page.wait_for_timeout(450)  # row-in animations finish before a still is taken


def scroll_top(page: Page) -> None:
    page.locator("#workspace-main").evaluate("el => el.scrollTo(0, 0)")
    page.mouse.move(4, 500)


def scroll_to(page: Page, selector: str, offset: int = 110) -> None:
    page.locator("#workspace-main").evaluate(
        "(el, [sel, off]) => el.scrollTo(0, el.scrollTop + document.querySelector(sel).getBoundingClientRect().top - off)", [selector, offset])
    page.mouse.move(4, 500)
    settle(page)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:5173")
    ap.add_argument("--amberd", default="http://127.0.0.1:8700")
    ap.add_argument("--token", default=os.environ.get("AMBER_TOKEN", ""), help="demo bearer token (default $AMBER_TOKEN)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-stop", action="store_true", help="skip the real stop at the end (it cancels the demo's waiting job)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    provoked = [False]  # True while a 409 is deliberately provoked; the browser logs it as a console error

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=SIZE, device_scale_factor=1)
        page = ctx.new_page()
        page.on("console", lambda m: m.type in ("error", "warning") and not (provoked[0] and "Failed to load resource" in m.text)
                and problems.append(f"console.{m.type}: {m.text}"))
        kill_posts: list[str] = []  # the bodies the page really sends to the kill endpoint
        page.on("request", lambda r: r.method == "POST" and r.url.endswith("/kill") and kill_posts.append(r.post_data or ""))
        page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
        page.on("requestfailed", lambda r: "/stream" not in r.url and "ABORTED" not in str(r.failure) and problems.append(f"requestfailed: {r.url}"))
        page.on("response", lambda r: r.status >= 400 and not (provoked[0] and r.url.endswith("/kill")) and problems.append(f"HTTP {r.status}: {r.url}"))

        for _ in range(40):
            try:
                page.goto(f"{args.base}/?view=activity")
                break
            except Exception:
                page.wait_for_timeout(1500)
        expect(page.get_by_role("heading", name="What Tern is doing")).to_be_visible(timeout=20000)
        expect(page.locator(".act-live.is-live")).to_be_visible(timeout=15000)
        problems[:] = [x for x in problems if "?view=activity" not in x]  # refused connections while the dev server was still starting
        check("page loads and the live stream connects", True)
        scroll_top(page)

        # ---- 01 running: catch the page while a step is genuinely running (the demo's seeding does real document reading)
        running = page.locator(".act-card.act-running")
        try:
            expect(running.first).to_be_visible(timeout=90000)
            sentence = page.locator(".act-card.act-running .act-sentence").first.inner_text()
            page.mouse.move(4, 500)
            page.screenshot(path=str(out / "01-right-now-running.png"))
            check("a running job reads as one plain sentence", sentence.startswith("Tern is ") and not NOISE.search(sentence), sentence)
            check("the stepper marks the current stage", page.locator(".act-card.act-running .act-stage[aria-current='step']").count() == 1,
                  page.locator(".act-card.act-running .act-stage[aria-current='step'] .act-stage-label").first.inner_text())
        except AssertionError:
            check("a running job reads as one plain sentence", False, "no running card appeared within 90s")
        page.wait_for_function("() => !document.querySelector('.act-card.act-running')", timeout=240000)
        page.wait_for_timeout(2500)

        # ---- 02 waiting on you
        card = page.locator(".act-card.act-waiting").first
        expect(card).to_be_visible(timeout=30000)
        scroll_top(page)
        text = card.inner_text()
        sentence = card.locator(".act-sentence").inner_text()
        check("a job that needs a decision says so first", sentence.startswith("Waiting on you:"), sentence)
        check("one Stop button per job", card.get_by_role("button", name=re.compile("^Stop ")).count() == 1)
        check("a primary button leads to the decision", card.get_by_role("button", name="Review and decide").count() == 1)
        check("default view has no ms, ids or tool names", not NOISE.search(text), NOISE.search(text).group(0) if NOISE.search(text) else "")
        check("toolbar buttons are gone", not page.get_by_role("button", name=re.compile("Expand all|Collapse all|Follow live|incoming documents")).count())
        check("technical details are off by default", page.get_by_role("switch", name="Show technical details").get_attribute("aria-checked") == "false"
              and page.locator(".act-tech").count() == 0)
        stages = card.locator(".act-stage")
        check("stepper shows 4-7 stages with done / current / upcoming", 4 <= stages.count() <= 7,
              " > ".join(f"{s.locator('.act-stage-label').inner_text()} ({s.locator('.act-stage-state').inner_text()})" for s in stages.all()))
        # open the comparison stage so the shot shows real counts and names
        compare = card.get_by_role("button", name=re.compile("^Compare & check specs"))
        compare.click()
        expect(card.locator(".act-outcomes").first).to_be_visible()
        outcomes = card.locator(".act-outcome-text").all_inner_texts()
        check("outcomes are sentences with real counts or names", any(re.search(r"\b\d+ (quotes?|vendors?)\b", o) for o in outcomes), " | ".join(outcomes)[:200])
        page.mouse.move(4, 500)
        settle(page)
        page.screenshot(path=str(out / "02-waiting-on-you.png"))
        compare.click()

        # keyboard: tab to a stage header and open it with Enter
        head = card.get_by_role("button", name=re.compile("^Gather project info")).first
        head.focus()
        page.keyboard.press("Enter")
        check("stage lists work from the keyboard", head.get_attribute("aria-expanded") == "true")
        page.keyboard.press("Enter")

        # the primary button really opens the decision
        card.get_by_role("button", name="Review and decide").click()
        page.wait_for_function("() => new URLSearchParams(location.search).get('view') === 'actions'", timeout=10000)
        qs = page.evaluate("() => location.search")
        check("Review and decide opens that decision", "request=hitl_" in qs and "job=job_" in qs, qs)
        page.go_back()
        expect(page.get_by_role("heading", name="What Tern is doing")).to_be_visible(timeout=10000)
        scroll_top(page)

        # ---- reduced motion: the spinner and the pulse must not animate (proved on a probe element carrying the real classes)
        probe = """() => {
            document.querySelector('#act-probe')?.remove();
            const host = document.createElement('div');
            host.id = 'act-probe';
            host.className = 'act-running';
            host.innerHTML = '<span class="act-icon act-running"><svg viewBox="0 0 20 20"><path class="act-arc" d="M10 2.8a7.2 7.2 0 0 1 7.2 7.2"/></svg></span><span class="act-pulse"><i></i></span>';
            document.body.append(host);
            return [...host.querySelectorAll('.act-arc, .act-pulse i')].map(e => getComputedStyle(e).animationName);
        }"""
        normal = page.evaluate(probe)
        rm = browser.new_context(viewport=SIZE, reduced_motion="reduce")
        rp = rm.new_page()
        rp.goto(f"{args.base}/?view=activity")
        rp.wait_for_selector(".act-card")
        reduced = rp.evaluate(probe)
        check("reduced motion removes the spinner and pulse animations", all(n != "none" for n in normal) and all(n == "none" for n in reduced),
              f"normal {normal}, reduced {reduced}")
        rm.close()

        # ---- phone layout
        ph = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        pp = ph.new_page()
        pp.goto(f"{args.base}/?view=activity")
        pp.wait_for_selector(".act-card")
        pp.wait_for_timeout(600)
        over = pp.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        card_w = pp.evaluate("() => { const r = document.querySelector('.act-card').getBoundingClientRect(); return [r.left, r.right, innerWidth]; }")
        check("phone: nothing scrolls sideways and the card fits 390 px", over <= 0 and card_w[0] >= 0 and card_w[1] <= card_w[2], f"overflow {over}px, card {card_w}")
        pp.screenshot(path=str(out / "07-phone-390.png"))
        ph.close()

        # ---- 06 technical details on, remembered across reload, then the timeline (03)
        page.get_by_role("switch", name="Show technical details").click()
        expect(card.locator(".act-tech")).to_be_visible()
        page.reload()
        expect(page.locator(".act-card .act-tech").first).to_be_visible(timeout=15000)
        check("technical details are remembered across a reload", page.get_by_role("switch", name="Show technical details").get_attribute("aria-checked") == "true")
        tech = page.locator(".act-card .act-tech").first
        rows = tech.locator(".act-row").count()
        tech.locator(".act-step.kind-node > .act-row", has_text="tool call").first.click()
        check("technical view still has the full step tree, tool calls and timings",
              rows > 30 and tech.locator(".kind-tool_call").count() > 0 and re.search(r"\d+ ms", tech.inner_text()) is not None,
              f"{rows} rows, {tech.locator('.kind-tool_call').count()} tool-call rows")
        scroll_to(page, ".act-card .act-tech", 140)
        page.screenshot(path=str(out / "06-technical-details.png"))
        tech.get_by_role("button", name="Timeline").click()
        expect(tech.locator(".act-timeline svg").first).to_be_visible()
        check("technical timeline chart renders bars", tech.locator(".act-timeline .act-bar").count() > 0, f"{tech.locator('.act-timeline .act-bar').count()} bars")
        scroll_to(page, ".act-card .act-tech", 140)
        page.screenshot(path=str(out / "03-timeline.png"))
        page.get_by_role("switch", name="Show technical details").click()
        check("switching it off hides them again", page.locator(".act-tech").count() == 0)
        page.reload()
        expect(page.locator(".act-card").first).to_be_visible(timeout=15000)
        check("and that is remembered too", page.locator(".act-tech").count() == 0)

        # ---- 04 history: one compact line per job, expandable to the same phase view
        hist = page.get_by_role("button", name=re.compile("^Finished and stopped"))
        check("history is collapsed by default", hist.get_attribute("aria-expanded") == "false")
        hist.click()
        past = page.locator(".act-past").first
        line = past.locator(".act-past-row").inner_text().replace("\n", " ")
        check("a finished job is one line: title, how it ended, day", re.search(r"Done, .+ · \w{3} \d+", line) is not None, line)
        past.locator(".act-past-row").click()
        expect(past.locator(".act-stepper")).to_be_visible()
        check("it expands to the same phase view", past.locator(".act-stage").count() >= 4 and past.locator(".act-sentence").inner_text().startswith("Done:"),
              past.locator(".act-sentence").inner_text())
        check("a finished job offers no Stop button", past.get_by_role("button", name=re.compile("^Stop ")).count() == 0)
        scroll_to(page, ".act-history", 135)
        page.screenshot(path=str(out / "04-history.png"))
        past.locator(".act-past-row").click()
        hist.click()

        # ---- stop flow through the page's own dialog and the REAL kill endpoint
        if args.no_stop:
            browser.close()
            return finish(problems)
        stop = card.get_by_role("button", name=re.compile("^Stop "))
        sent: list[dict] = []
        provoked[0] = True

        def mock(status: int, body: dict) -> None:
            def handler(route):
                sent.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
            page.route("**/api/jobs/*/kill", handler)

        mock(409, {"error": "already_terminal", "status": "SUCCEEDED"})
        stop.click()
        expect(page.locator("dialog.act-stop[open]")).to_be_visible()
        page.get_by_label("Reason").fill("Wrong supplier list")
        page.get_by_role("button", name="Stop job").click()
        expect(page.locator("dialog.act-stop [role=alert]")).to_contain_text("already ended")
        check("a refused stop is explained inside the dialog", page.locator("dialog.act-stop[open]").count() == 1 and sent == [{"reason": "Wrong supplier list"}], str(sent))
        page.get_by_role("button", name="Keep it running").click()
        page.unroute("**/api/jobs/*/kill")
        provoked[0] = False

        scroll_top(page)
        stop.click()
        expect(page.locator("dialog.act-stop[open]")).to_be_visible()
        page.get_by_label("Reason").fill("Wrong supplier list")
        expect(page.get_by_label("Reason")).to_have_value("Wrong supplier list")
        page.get_by_role("button", name="Stop job").click()  # the real POST /api/jobs/{id}/kill
        stopped = page.locator(".act-past.act-cancelled").first
        expect(stopped).to_be_visible(timeout=20000)
        sentence = stopped.locator(".act-sentence").inner_text()
        print("kill POST bodies:", kill_posts, flush=True)
        check("a stopped job reads: Stopped by you at <time>: <reason>", re.fullmatch(r"Stopped by you at \d{1,2}:\d{2}\s?[AP]M: Wrong supplier list\.", sentence) is not None, sentence)
        check("stopped stage is marked and the rest were never started", stopped.locator(".act-stage.is-stopped").count() >= 1 and stopped.locator(".act-stage.is-upcoming").count() >= 1,
              f"{stopped.locator('.act-stage.is-stopped').count()} stopped, {stopped.locator('.act-stage.is-upcoming').count()} not started")
        check("a stopped job offers no Stop button", stopped.get_by_role("button", name=re.compile("^Stop ")).count() == 0)
        notice_text = page.locator(".act-notice").inner_text()
        check("the stop notice is plain words (no ids, no raw engine messages)", not NOISE.search(notice_text) and "hitl_" not in notice_text and "node_id" not in notice_text,
              notice_text.replace("\n", " ")[:160])
        scroll_to(page, ".act-history", 135)
        page.screenshot(path=str(out / "05-stopped-by-you.png"))

        browser.close()
    return finish(problems)


def finish(problems: list[str]) -> int:
    check("no console errors, warnings, failed requests or HTTP errors", not problems, "; ".join(problems[:5]))
    failed = [c for c in CHECKS if not c[1]]
    print(json.dumps({"checks": len(CHECKS), "failed": len(failed), "at": time.strftime("%Y-%m-%d %H:%M:%S")}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
