"""Capture Chromium screenshots of the job story: the Mission Control panel and the static offline export.

It is read-only: it opens the panel (served by a Vite dev server proxying to an amberd on a COPY of the state) and the
exported HTML file. It asserts that the four recovery badges are present in each before it saves the screenshots.

    uv run --no-project --with playwright python scripts/capture_story.py --url http://127.0.0.1:19832 \
        --job job_... --html artifacts/job-story/story.html --out artifacts/job-story
"""
import argparse
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

BADGES = ("crash", "reconciled, not resent", "stale approval refused", "duplicate ignored")

parser = argparse.ArgumentParser()
parser.add_argument("--url", help="Mission Control base URL (localhost only); omit to capture only the static file")
parser.add_argument("--job")
parser.add_argument("--html", type=Path, required=True)
parser.add_argument("--out", type=Path, required=True)
parser.add_argument("--chromium", help="Chromium executable (default: Playwright's bundled browser)")
args = parser.parse_args()
args.out.mkdir(parents=True, exist_ok=True)

with sync_playwright() as p:
    browser = p.chromium.launch(**({"executable_path": args.chromium} if args.chromium else {}))
    page = browser.new_page(viewport={"width": 1280, "height": 1000})
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))

    # 1. static export: opened from disk; it must not touch the network
    page.goto(args.html.resolve().as_uri())
    for b in BADGES:
        expect(page.locator(".badge", has_text=b).first).to_be_visible()
    remote = [u for u in requests if not u.startswith("file:")]
    assert not remote, f"static export made network requests: {remote}"
    page.screenshot(path=str(args.out / "static-export-top.png"))
    page.screenshot(path=str(args.out / "static-export-full.png"), full_page=True)
    page.locator("li.entry.k-restart details").first.evaluate("d => d.open = true")
    page.locator("li.entry.k-restart").first.scroll_into_view_if_needed()
    page.screenshot(path=str(args.out / "static-export-crash-evidence.png"))
    page.locator("fieldset input[data-kind='decision']").uncheck()
    page.locator("fieldset input[data-kind='approval']").uncheck()
    assert page.locator("li.entry[data-kind='decision']:not([hidden])").count() == 0
    page.screenshot(path=str(args.out / "static-export-filtered.png"))

    # 2. the Mission Control panel
    if args.url:
        assert urlparse(args.url).hostname in ("localhost", "127.0.0.1")
        page.set_viewport_size({"width": 1440, "height": 1100})
        page.goto(f"{args.url}/?view=detail&job={args.job}&tab=story")
        expect(page.get_by_role("heading", name="Job story")).to_be_visible(timeout=20000)
        for b in BADGES:
            expect(page.locator(".story-card .sb", has_text=b).first).to_be_visible(timeout=15000)
        for d in ("Day 0", "Day 3", "Day 5", "Day 6"):
            expect(page.get_by_role("heading", name=d)).to_be_visible()
        page.screenshot(path=str(args.out / "panel-top.png"))
        page.locator("li.story-item[data-kind='restart'] details").first.evaluate("d => d.open = true")
        page.locator("li.story-item[data-kind='restart']").first.scroll_into_view_if_needed()
        page.screenshot(path=str(args.out / "panel-crash-evidence.png"))
        page.locator("li.story-item[data-kind='approval'] .sb-stale_refused").first.scroll_into_view_if_needed()
        page.screenshot(path=str(args.out / "panel-day6.png"))
        page.screenshot(path=str(args.out / "panel-full.png"), full_page=True)
        page.get_by_role("button", name="Agent decision", exact=False).click()
        expect(page.locator("li.story-item[data-kind='decision']")).to_have_count(0)
    assert not errors, errors
    browser.close()
print(f"saved screenshots to {args.out}")  # lint: allow-print
