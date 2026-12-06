"""Build the Tern brand icon artifacts.

Usage (needs playwright for rasterising; no project deps):
  uv run --no-project --with playwright python scripts/build_brand_icons.py sheet --out DIR
  uv run --no-project --with playwright python scripts/build_brand_icons.py assets --variant C

`sheet`  renders the three candidate marks at 16/32/64/180px on light + dark grounds (PNG + SVGs).
`assets` writes the shipped favicon.svg, PNG fallbacks and the apple-touch-icon into
         apps/mission_control/public/ for the chosen variant.

Palette = apps/mission_control/src/design.css tokens (--teal #15545a, --teal-strong #0d4247,
--teal-wash #dbece6). The geometry of the chosen variant is duplicated in
apps/mission_control/src/brand/TernMark.tsx; keep them in step.
"""
from __future__ import annotations

import argparse
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "apps/mission_control/public"

TEAL, TEAL_STRONG, WASH = "#15545a", "#0d4247", "#dbece6"


def squircle(n: float = 5.0, steps: int = 180) -> str:
    """Superellipse |x|^n+|y|^n=1 in a 100x100 box: continuous-corner (Apple-style) tile."""
    pts = []
    for i in range(steps):
        t = 2 * math.pi * i / steps
        c, s = math.cos(t), math.sin(t)
        x = 50 + 50 * math.copysign(abs(c) ** (2 / n), c)
        y = 50 + 50 * math.copysign(abs(s) ** (2 / n), s)
        pts.append(f"{x:.2f} {y:.2f}")
    return "M" + " L".join(pts) + "Z"


# Marks are drawn in a 100x100 box, white-ish strokes, round caps.
def _mirror(d: str) -> str:
    """Mirror an absolute 'M/C ... Z' path about x=50 (numbers alternate x y)."""
    out, i = [], 0
    for tok in re.findall(r"[MCLZ]|-?\d+(?:\.\d+)?", d):
        if tok.isalpha():
            out.append(tok); i = 0
        else:
            out.append(f"{100 - float(tok):g}" if i % 2 == 0 else tok); i += 1
    return " ".join(out)


_WING_L = "M50 70 C46 46 30 30 8 32 C24 42 34 56 50 70Z"
_WING_L2 = "M50 82 C48 68 40 58 26 56 C36 64 42 72 50 82Z"

# name, svg paths, filled (tapered blades) vs stroked (round-capped arcs)
MARKS: dict[str, tuple[str, str, bool]] = {
    # A: two tapered blades sweeping up-right -- wings of a tern banking over the water
    "A": ("Twin swept blades",
          '<path d="M16 68 C31 39 58 24 86 21 C66 34 44 49 16 68Z"/>'
          '<path d="M27 82 C40 63 58 51 80 46 C65 59 47 71 27 82Z"/>', True),
    # B: symmetric pair of tapered wings -- a tern in level flight, front view
    "B": ("Level flight",
          f'<g transform="translate(0 -5)"><path d="{_WING_L}"/><path d="{_mirror(_WING_L)}"/>'
          f'<path d="{_WING_L2}"/><path d="{_mirror(_WING_L2)}"/></g>', True),
    # C: two parallel round-capped arcs -- the minimal stroke version of the swept wing
    "C": ("Parallel arcs",
          '<path d="M21 73 C35 49 56 35 81 29"/>'
          '<path d="M33 85 C45 68 62 58 79 54"/>', False),
}
CHOSEN = "B"


def tile_svg(mark_paths: str, size: int | None = None, *, bleed: bool = False, shadow: bool = True, filled: bool = False) -> str:
    """Full icon SVG. bleed=True gives a square full-bleed tile (apple-touch-icon; iOS masks it)."""
    dim = f' width="{size}" height="{size}"' if size else ""
    shape = '<rect width="100" height="100"/>' if bleed else f'<path d="{squircle()}"/>'
    sw = 7.5
    shadow_filter = (
        '<filter id="s" x="-20%" y="-20%" width="140%" height="150%">'
        '<feDropShadow dx="0" dy="1.6" stdDeviation="1.3" flood-color="#06292c" flood-opacity=".55"/></filter>'
        if shadow else ""
    )
    fattr = ' filter="url(#s)"' if shadow else ""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"{dim} role="img" aria-label="Tern">'
        "<defs>"
        '<linearGradient id="t" x1="0" y1="0" x2=".7" y2="1">'
        f'<stop offset="0" stop-color="#23777c"/><stop offset=".5" stop-color="{TEAL}"/><stop offset="1" stop-color="{TEAL_STRONG}"/></linearGradient>'
        '<linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#fff" stop-opacity=".30"/><stop offset=".55" stop-color="#fff" stop-opacity="0"/></linearGradient>'
        '<linearGradient id="m" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0" stop-color="#fff"/><stop offset="1" stop-color="{WASH}"/></linearGradient>'
        '<linearGradient id="e" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#fff" stop-opacity=".55"/><stop offset=".25" stop-color="#fff" stop-opacity="0"/>'
        '<stop offset=".8" stop-color="#000" stop-opacity="0"/><stop offset="1" stop-color="#000" stop-opacity=".28"/></linearGradient>'
        f"{shadow_filter}"
        "</defs>"
        f'<g fill="url(#t)">{shape}</g>'
        f'<g fill="url(#g)">{shape}</g>'
        + ("" if bleed else f'<g fill="none" stroke="url(#e)" stroke-width="1.6" transform="translate(50 50) scale(.984) translate(-50 -50)">{shape}</g>')
        + (f'<g fill="url(#m)" stroke="url(#m)" stroke-width="2.6" stroke-linejoin="round"{fattr}>{mark_paths}</g>' if filled else
           f'<g fill="none" stroke="url(#m)" stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round"{fattr}>{mark_paths}</g>')
        + "</svg>"
    )


def sheet_html() -> str:
    sizes = [16, 32, 64, 180]
    rows = []
    for key, (name, paths, filled) in MARKS.items():
        cells = []
        for grounds in ("#f2f5f2", "#10181a"):
            cs = "".join(
                f'<figure><div class="c" style="background:{grounds}">{tile_svg(paths, s, shadow=s >= 32, filled=filled)}</div><figcaption>{s}px</figcaption></figure>'
                for s in sizes
            )
            cells.append(f'<div class="strip">{cs}</div>')
        rows.append(f'<section><h2>{key} &mdash; {name}</h2>{"".join(cells)}</section>')
    return (
        '<!doctype html><meta charset="utf-8"><style>'
        "body{margin:0;padding:28px;background:#e9eeeb;font:14px system-ui;color:#162d30}"
        "h1{font-size:20px;margin:0 0 18px}h2{font-size:15px;margin:0 0 8px}"
        "section{margin-bottom:22px}.strip{display:flex;align-items:flex-end;gap:26px;padding:12px 16px;margin-bottom:6px;border-radius:12px;"
        "background:#fff8}"
        "figure{margin:0;text-align:center}.c{padding:10px;border-radius:8px;display:grid;place-items:center}"
        "figcaption{font-size:11px;margin-top:4px;color:#456061}</style>"
        "<h1>Tern icon candidates &mdash; 16 / 32 / 64 / 180px, light and dark grounds</h1>" + "".join(rows)
    )


def render(html: str, out_png: Path, width: int, height: int = 800) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": width, "height": height}, device_scale_factor=2)
        pg.set_content(html)
        pg.screenshot(path=str(out_png), full_page=True)
        b.close()


def render_svg_png(svg: str, size: int, out: Path) -> None:
    from playwright.sync_api import sync_playwright

    sized = svg.replace("<svg ", '<svg width="%d" height="%d" ' % (size, size), 1)
    html = '<body style="margin:0;background:transparent">' + sized + "</body>"
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": size, "height": size}, device_scale_factor=1)
        pg.set_content(html)
        pg.screenshot(path=str(out), omit_background=True)
        b.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sheet")
    s.add_argument("--out", required=True, type=Path)
    a = sub.add_parser("assets")
    a.add_argument("--variant", default=CHOSEN, choices=sorted(MARKS))
    args = ap.parse_args()
    if args.cmd == "sheet":
        args.out.mkdir(parents=True, exist_ok=True)
        for key, (_, paths, filled) in MARKS.items():
            (args.out / f"tern-{key}.svg").write_text(tile_svg(paths, 512, filled=filled), encoding="utf-8")
        render(sheet_html(), args.out / "icon-comparison.png", 820)
        print("sheet ->", args.out)
    else:
        _, paths, filled = MARKS[args.variant]
        PUBLIC.mkdir(parents=True, exist_ok=True)
        (PUBLIC / "favicon.svg").write_text(tile_svg(paths, shadow=False, filled=filled), encoding="utf-8")
        render_svg_png(tile_svg(paths, shadow=True, filled=filled), 32, PUBLIC / "favicon-32.png")
        render_svg_png(tile_svg(paths, shadow=False, filled=filled), 16, PUBLIC / "favicon-16.png")
        render_svg_png(tile_svg(paths, shadow=True, bleed=True, filled=filled), 180, PUBLIC / "apple-touch-icon.png")
        print("assets ->", PUBLIC)


if __name__ == "__main__":
    main()
