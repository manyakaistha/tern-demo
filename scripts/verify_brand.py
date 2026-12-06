#!/usr/bin/env python3
"""Check the Tern rename + mark against a running Mission Control UI.

  uv run --no-project --with playwright python scripts/verify_brand.py --url http://127.0.0.1:5723 --out DIR

Asserts: <title>, icon links resolve, the top-bar mark and chat avatar render as SVG at their real sizes,
and no visible/aria text still says the old product name on the main routes. Writes crop PNGs to --out.
"""
import argparse
import re
import sys
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brand import PRODUCT_NAME  # noqa: E402

OLD = re.compile("Amber", re.I)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:5723")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=2)
        pg.goto(a.url)
        expect(pg.get_by_role("button", name=f"{PRODUCT_NAME} home")).to_be_visible()
        assert pg.title() == PRODUCT_NAME, pg.title()
        for href in pg.eval_on_selector_all("link[rel~=icon],link[rel=apple-touch-icon]", "els=>els.map(e=>e.href)"):
            assert urlopen(href).status == 200, href
        brand = pg.locator(".topbar-brand")
        box = brand.locator(".tern-mark svg").bounding_box()
        assert box and round(box["width"]) == 32 and brand.locator(".tern-mark").count() == 1, box
        brand.screenshot(path=str(a.out / "topbar-logo.png"))
        nav = pg.get_by_role("navigation", name="Workspace")
        seen = []
        for label in (f"Ask {PRODUCT_NAME}", "Inbox", "Jobs"):
            nav.get_by_role("button", name=label).click()
            pg.wait_for_timeout(500)
            text = pg.evaluate("document.body.innerText + ' ' + [...document.querySelectorAll('[aria-label],[placeholder],[title]')].map(e=>(e.getAttribute('aria-label')||'')+' '+(e.getAttribute('placeholder')||'')+' '+(e.getAttribute('title')||'')).join(' ')")
            bad = OLD.findall(text)
            assert not bad, (label, bad)
            seen.append(label)
        nav.get_by_role("button", name=f"Ask {PRODUCT_NAME}").click()
        pg.get_by_role("textbox", name=f"Message {PRODUCT_NAME}").fill("What has " + PRODUCT_NAME + " done?")
        pg.keyboard.press("Enter")
        avatar = pg.locator(".answer-meta .tern-mark").first
        expect(avatar).to_be_visible(timeout=60000)
        ab = avatar.locator("svg").bounding_box()
        assert round(ab["width"]) == 24, ab
        avatar.locator("xpath=ancestor::*[contains(@class,'answer')][1]").screenshot(path=str(a.out / "chat-avatar.png"))
        b.close()
    print("brand check passed on", ", ".join(seen), "+ chat avatar")


if __name__ == "__main__":
    main()
