"""Drive the hosted demo's Demo-mode panel in a real browser and capture it.

    uv run --with playwright python scripts/capture_demo_mode.py --base http://127.0.0.1:7860 --out var/demo-mode

Expects a fresh (empty) world, i.e. right after boot or POST /demo/reset. Checks that the panel opens by itself on a
first visit, that step 1 sends from the UI and step 2 becomes ready, and that the scripted chat answers a home chip.
Writes PNGs at 1440x1000 and 390x844 to --out. Exits non-zero on a failed check.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:7860")
    ap.add_argument("--out", default="var/demo-mode")
    ap.add_argument("--channel", default=None, help="e.g. chrome to use the installed Google Chrome")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=a.channel) if a.channel else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(a.base)
        dialog = page.get_by_role("dialog", name="Demo controls")
        expect(dialog).to_be_visible(timeout=30_000)
        expect(dialog.get_by_role("heading", name="Demo mode")).to_be_visible()
        page.screenshot(path=out / "01-first-visit-desktop.png")
        print("PASS panel opens on first visit")

        dialog.get_by_role("button", name="Send to Tern").first.click()
        expect(dialog.get_by_text("Now waiting for you: Approve RFQs")).to_be_visible(timeout=60_000)
        expect(dialog.locator(".demo-step-ready").filter(has_text="Amber forwards the supplier replies")).to_be_visible(
            timeout=10_000)
        page.screenshot(path=out / "02-after-step-1.png")
        print("PASS step 1 sent from the UI; step 2 is ready")

        dialog.get_by_role("button", name="Close").click()
        page.get_by_role("button", name="Brief me").first.click()
        expect(page.get_by_text("a decision from you").first).to_be_visible(timeout=30_000)
        page.screenshot(path=out / "03-chat-brief.png")
        print("PASS scripted chat answers 'Brief me'")

        mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True)
        mobile.goto(a.base)
        button = mobile.get_by_role("button", name="Demo mode").first
        expect(button).to_be_visible(timeout=30_000)
        box = button.bounding_box()
        if not box or box["x"] < 0 or box["x"] + box["width"] > 390:
            raise AssertionError(f"Demo mode button is off-screen on a 390px phone: {box}")
        print("PASS Demo mode button fits a 390px phone")
        button.click()
        expect(mobile.get_by_role("dialog", name="Demo controls")).to_be_visible()
        mobile.screenshot(path=out / "04-panel-mobile.png")
        print("PASS panel opens on mobile")
        browser.close()
    print(f"screenshots in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
