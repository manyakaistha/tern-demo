"""Capture the Usage page from an existing harness database, without writing to it.

Run with: uv run --all-packages --with playwright python scripts/capture_usage_from_db.py
    --harness-db /path/to/harness.db --out artifacts/usage-dashboard
The local server exposes only amberd's read-only UsageApi handlers; it never starts the scheduler.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from amber_harness.clock import parse_iso
from amber_harness.telemetry import Pricing
from amberd.auth import USAGE_STATE, UsageAccess
from amberd.usage_api import UsageApi
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from verify_usage_dashboard import APP, ROOT, wait_http


def readonly(path: Path):
    return sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True)


def snapshot(source: Path, target: Path) -> datetime:
    if not source.is_file():
        raise ValueError(f"Database does not exist: {source}")
    with readonly(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
    with readonly(target) as db:
        rows = db.execute("SELECT started_at FROM telemetry_spans WHERE span_kind='LLM' OR "
                          "(span_kind='MCP_CALL' AND json_extract(attrs,'$.specialist_usage.llm_calls')>0)").fetchall()
    if not rows:
        raise ValueError("Database has no model usage spans")
    dates = [parse_iso(row[0]).astimezone(UTC) for row in rows]
    # The UI offers only the last 30 days. Pick a clock that includes all the recorded calls.
    end = max(dates).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    if min(dates) < end - timedelta(days=30):
        raise ValueError("Usage spans exceed the dashboard's 30-day window")
    return end - timedelta(seconds=1)


def make_app(db_path: Path):
    class Store:
        async def read(self, fn):
            with readonly(db_path) as db:
                db.row_factory = sqlite3.Row
                return fn(db)

    api = SimpleNamespace(engine=SimpleNamespace(store=Store(), pricing=Pricing.load(ROOT / 'config/pricing.yaml')),
                          workspace=SimpleNamespace(project_map=lambda _: {}), identity_store=None,
                          _project_param=lambda _: None)
    usage = UsageApi(api)

    async def report(request):
        setattr(request.state, USAGE_STATE, UsageAccess(actor='capture', tenant='default', projects=None, admin=False))
        return await usage.report(request)

    async def prices(request):
        setattr(request.state, USAGE_STATE, UsageAccess(actor='capture', tenant='default', projects=None, admin=False))
        return await usage.prices(request)

    async def session(request):
        return JSONResponse({'mode': 'development', 'authenticated': True})

    async def jobs(request):
        return JSONResponse({'jobs': []})

    app = Starlette(routes=[Route('/api/v1/usage', report), Route('/api/v1/usage/prices', prices),
                            Route('/api/session', session), Route('/api/health', session), Route('/api/jobs', jobs)])
    return CORSMiddleware(app, allow_origins=['*'], allow_methods=['GET'], allow_headers=['*'])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--harness-db', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--chromium', help='Chromium executable; defaults to Playwright browser')
    p.add_argument('--api-port', type=int, default=20402)
    p.add_argument('--vite-port', type=int, default=20403)
    p.add_argument('--serve-copy', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.serve_copy:
        import uvicorn
        uvicorn.run(make_app(args.serve_copy), host='127.0.0.1', port=args.api_port, log_level='warning')
        return
    if not all(20400 <= port <= 20420 for port in (args.api_port, args.vite_port)) or args.api_port == args.vite_port:
        p.error('Choose distinct ports in 20400–20420')
    from playwright.sync_api import expect, sync_playwright
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='amber-usage-capture-') as tmp:
        copy = Path(tmp) / 'harness.db'
        now = snapshot(args.harness_db, copy)
        # Never forward API keys or the user's daemon settings to the isolated servers.
        env = {k: v for k, v in os.environ.items() if not k.startswith('AMBER_') and not k.endswith('_API_KEY')}
        api_url = f'http://127.0.0.1:{args.api_port}'
        env.update(VITE_AMBERD_URL=api_url, VITE_DEMO_URL=api_url, VITE_AMBER_TOKEN='')
        server = subprocess.Popen([sys.executable, __file__, '--harness-db', str(copy), '--out', tmp,
                                   '--serve-copy', str(copy), '--api-port', str(args.api_port)], env=env)
        vite = None
        try:
            wait_http(api_url + '/api/health', server)
            vite = subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--port', str(args.vite_port),
                                     '--strictPort', '--host', '127.0.0.1'], cwd=APP, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            base = f'http://127.0.0.1:{args.vite_port}'
            wait_http(base + '/', vite)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(**({'executable_path': args.chromium} if args.chromium else {}))
                page = browser.new_page(viewport={'width': 1440, 'height': 900})
                page.clock.install(time=now.isoformat())
                page.goto(base + '/?view=usage')
                expect(page.get_by_role('heading', name='Usage & spend')).to_be_visible(timeout=30000)
                expect(page.get_by_role('heading', name='Daily cost by provider')).to_be_visible()
                expect(page.locator('.usage-basis')).not_to_contain_text('No model calls')
                page.screenshot(path=str(args.out / 'cost.png'))
                page.get_by_role('radio', name='Tokens').click()
                expect(page.get_by_role('heading', name='Daily processed tokens by provider')).to_be_visible()
                page.screenshot(path=str(args.out / 'tokens.png'))
                page.locator('#usage-prices').scroll_into_view_if_needed()
                page.screenshot(path=str(args.out / 'price-editor.png'))
                # Exercise the actual settings layout with both activity states at both requested sizes.
                for width, height in ((1440, 900), (1280, 800)):
                    page.set_viewport_size({'width': width, 'height': height})
                    page.get_by_role('heading', name='Totals', exact=True).scroll_into_view_if_needed()
                    for state in ('closed', 'open'):
                        trigger = page.get_by_role('button', name='Recent activity', exact=True)
                        if state == 'open':
                            trigger.click()
                            expect(trigger).to_have_attribute('aria-expanded', 'true')
                        output = page.locator('.usage-stat', has=page.get_by_text('Output', exact=True)).first
                        output.scroll_into_view_if_needed()
                        rect = output.bounding_box()
                        main = page.locator('.workspace-content').bounding_box()
                        assert rect and main and rect['x'] >= main['x'] and rect['x'] + rect['width'] <= main['x'] + main['width'], (width, state, rect, main)
                        if state == 'open':
                            dock = page.locator('.activity-popover').bounding_box()
                            assert dock and (rect['x'] >= dock['x'] + dock['width'] or rect['y'] + rect['height'] <= dock['y'] or rect['y'] >= dock['y'] + dock['height']), (width, rect, dock)
                        page.screenshot(path=str(args.out / f'layout-{width}-{state}.png'))
                        if state == 'open':
                            trigger.click()
                            expect(trigger).to_have_attribute('aria-expanded', 'false')
                    inputs = page.locator('#usage-prices input')
                    for i in range(inputs.count()):
                        field = inputs.nth(i)
                        field.scroll_into_view_if_needed()
                        box = field.bounding_box()
                        wrap = page.locator('#usage-prices .usage-table-wrap').bounding_box()
                        assert box and wrap and box['x'] >= wrap['x'] - 1 and box['x'] + box['width'] <= wrap['x'] + wrap['width'] + 1, (width, i, box, wrap)
                browser.close()
        finally:
            if vite is not None:
                vite.terminate()
                vite.wait(timeout=10)
            server.terminate()
            server.wait(timeout=10)
    print(f'Captured usage from {args.harness_db} to {args.out}')


if __name__ == '__main__':
    main()
