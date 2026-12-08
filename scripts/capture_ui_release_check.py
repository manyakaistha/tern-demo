#!/usr/bin/env python3
"""Screenshot and lint the main Tern screens against a running scripts/demo.py stack.

  uv run --no-project --with playwright python scripts/capture_ui_release_check.py \
      --url http://127.0.0.1:20512 --job job_... --out artifacts/ui-check-20261208 [--tag after]

Per screen (1440x900): console errors / page errors / failed requests, horizontal page overflow, text clipped by its
own box (scrollWidth > clientWidth with overflow hidden/ellipsis-less), sibling boxes that overlap, and any visible
text that still says the pre-Tern product name. Writes <tag>-<screen>.png and <tag>-report.json. Exits 1 on findings.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

LINT_JS = r"""
() => {
  // Visible = rendered, not in a closed <details>, and mostly inside every clipping/scrolling ancestor and the viewport.
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    if (!(r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0')) return false;
    if (el.checkVisibility && !el.checkVisibility({ contentVisibilityAuto: true, visibilityProperty: true })) return false;
    let box = { left: 0, top: 0, right: innerWidth, bottom: innerHeight };
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      if (getComputedStyle(p).overflow === 'visible') continue;
      const pr = p.getBoundingClientRect();
      box = { left: Math.max(box.left, pr.left), top: Math.max(box.top, pr.top), right: Math.min(box.right, pr.right), bottom: Math.min(box.bottom, pr.bottom) };
    }
    const w = Math.min(r.right, box.right) - Math.max(r.left, box.left), h = Math.min(r.bottom, box.bottom) - Math.max(r.top, box.top);
    return w > 0 && h > 0 && (w * h) / (r.width * r.height) > 0.5;
  };
  const clipped = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!vis(el) || !el.childNodes.length) continue;
    const s = getComputedStyle(el);
    const hasText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (!hasText) continue;
    if (s.overflow.includes('hidden') && el.scrollWidth > el.clientWidth + 1 && s.textOverflow !== 'ellipsis')
      clipped.push({ el: el.tagName + '.' + String(el.className).slice(0, 60), text: el.textContent.trim().slice(0, 60), sw: el.scrollWidth, cw: el.clientWidth });
  }
  // Content hidden behind an (overlay, so invisible) horizontal scrollbar is clipped for most users.
  const hscroll = [...document.querySelectorAll('body *')].filter((e) => { const o = getComputedStyle(e).overflowX; return (o === 'auto' || o === 'scroll') && vis(e) && e.scrollWidth > e.clientWidth + 1; })
    .map((e) => e.tagName + '.' + String(e.className).slice(0, 40) + ' ' + e.scrollWidth + '>' + e.clientWidth);
  const overlaps = [];
  const leaves = [...document.querySelectorAll('button, a, h1, h2, h3, label, input, .chip, .badge, [role=tab]')].filter(vis);
  for (let i = 0; i < leaves.length && overlaps.length < 20; i++) for (let j = i + 1; j < leaves.length; j++) {
    const a = leaves[i], b = leaves[j];
    if (a.contains(b) || b.contains(a)) continue;
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left), h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
    if (w > 4 && h > 4) overlaps.push({ a: a.tagName + ':' + a.textContent.trim().slice(0, 30), b: b.tagName + ':' + b.textContent.trim().slice(0, 30), w: Math.round(w), h: Math.round(h) });
  }
  const text = document.body.innerText;
  const aria = [...document.querySelectorAll('[aria-label],[title],[placeholder]')].map((e) => e.getAttribute('aria-label') || e.title || e.placeholder).join('\n');
  return { hscroll, overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth, clipped: clipped.slice(0, 20), overlaps, text, aria, title: document.title };
}
"""

OLD = re.compile(r"amber", re.I)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--tag", default="before")
    ap.add_argument("--chromium", default="")
    a = ap.parse_args()
    assert urlparse(a.url).hostname in ("127.0.0.1", "localhost"), "loopback only"
    a.out.mkdir(parents=True, exist_ok=True)
    report: dict = {}
    bad = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(**({"executable_path": a.chromium} if a.chromium else {}), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        console: list[str] = []
        page.on("console", lambda m: console.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: console.append(f"pageerror: {e}"))
        # ERR_ABORTED is the SSE stream being cancelled by our own page.goto; not an app fault.
        page.on("requestfailed", lambda r: console.append(f"requestfailed: {r.url} {r.failure}") if "ERR_ABORTED" not in str(r.failure) else None)
        page.on("response", lambda r: console.append(f"http {r.status}: {r.url}") if r.status >= 400 else None)

        def shot(name: str, prep=None) -> None:
            nonlocal bad
            console.clear()
            if prep:
                prep()
            page.wait_for_timeout(1200)
            page.screenshot(path=str(a.out / f"{a.tag}-{name}.png"))  # the real 1440x900 viewport
            # Content below the fold scrolls inside an inner element: grow the viewport to fit it, then lint + shoot again.
            extra = page.evaluate("""() => { let m = 0; for (const e of document.querySelectorAll('body *')) {
              const o = getComputedStyle(e).overflowY; if ((o === 'auto' || o === 'scroll') && e.scrollHeight > e.clientHeight + 4) m = Math.max(m, e.scrollHeight - e.clientHeight); }
              return m; }""")
            if extra:
                page.set_viewport_size({"width": 1440, "height": min(900 + extra, 5000)})
                page.wait_for_timeout(600)
                page.screenshot(path=str(a.out / f"{a.tag}-{name}-full.png"))
            r = page.evaluate(LINT_JS)
            page.set_viewport_size({"width": 1440, "height": 900})
            brand = sorted({m for line in (r["text"] + "\n" + r["aria"] + "\n" + r["title"]).splitlines() for m in [line.strip()] if OLD.search(re.sub(r"<[^>]*>", "", m))})  # <msgid@amber.local> is fixture data
            entry = {"console": list(console), "overflowX": r["overflowX"], "hscroll": r["hscroll"], "clipped": r["clipped"], "overlaps": r["overlaps"], "old_brand_text": brand}
            entry["ok"] = not (entry["console"] or entry["overflowX"] > 0 or entry["hscroll"] or entry["clipped"] or entry["overlaps"] or brand)
            bad += 0 if entry["ok"] else 1
            report[name] = entry
            print(f"{'PASS' if entry['ok'] else 'FAIL'} {name}", {k: v for k, v in entry.items() if v and k != "ok"} if not entry["ok"] else "")

        job = f"{a.url}/?view=detail&job={a.job}"
        shot("1-job-summary", lambda: page.goto(f"{job}&tab=summary"))
        shot("2-story", lambda: page.goto(f"{job}&tab=story"))
        shot("3-reliability", lambda: page.goto(f"{job}&tab=ledger"))
        shot("4-usage", lambda: page.goto(f"{a.url}/?view=settings&section=usage"))

        def palette() -> None:
            page.goto(f"{a.url}/?view=jobs")
            page.wait_for_timeout(800)
            page.keyboard.press("Meta+k")
            page.wait_for_timeout(300)
            if not page.locator(".command-results").count():
                page.keyboard.press("Control+k")
            page.keyboard.type("Usage")

        shot("5-palette-usage", palette)
        browser.close()
    (a.out / f"{a.tag}-report.json").write_text(json.dumps(report, indent=2) + "\n")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
