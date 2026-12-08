"""User-path verification for the Mission Control Usage page against contract-shaped fixtures.

Starts a stdlib mock of the usage API (docs/production/USAGE_API.md) and the Vite dev server, then drives Chromium:
cost/tokens toggle, hourly/daily bucket switch (checked on the request query), unpriced rows never shown as $0,
price editor validation and save, and the empty state. Screenshots and a JSON report go to --out.

    uv run --no-project --with playwright python scripts/verify_usage_dashboard.py --out artifacts/usage-dashboard

--serve-only starts the mock and Vite and waits, for manual inspection.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures" / "usage_api"
APP = ROOT / "apps" / "mission_control"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def check_contract(doc: dict) -> None:
    """The fixtures must satisfy the contract's identities, or the page is being tested against impossible data."""
    rows = [doc["totals"], *doc["by_provider"], *doc["by_model"]]
    for r in rows:
        assert r["total_tokens"] == r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"] + r["output_tokens"], r
        assert abs(r["cost_usd"] - (r["billed_usd"] + r["imputed_usd"])) < 1e-5, r
        assert abs(r["cost_usd"] - sum(r["cost_by_type"].values())) < 1e-5, r
    for m in doc["by_model"]:
        if not m["priced"]:
            assert m["cost_usd"] == 0 and m["unpriced_calls"] == m["calls"], m
    t = doc["totals"]
    assert abs(sum(s["cost_usd"] for s in doc["series"]) - t["cost_usd"]) < 1e-4
    assert sum(s["total_tokens"] for s in doc["series"]) == t["total_tokens"]
    assert {u["model"] for u in doc["unpriced"]} == {m["model"] for m in doc["by_model"] if not m["priced"]}


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp() if "+" in s else datetime.strptime(s.replace(".000Z", "Z"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


class Mock:
    def __init__(self) -> None:
        self.mode = "populated"
        self.prices = load("prices.json")
        self.version = 3
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def usage(self, q: dict[str, str]) -> dict:
        bucket = q.get("bucket", "day")
        doc = copy.deepcopy(load("usage_empty.json" if self.mode == "empty" else f"usage_{bucket}.json"))
        if self.mode == "unpriced_only":  # the same fixture, restricted to the unpriced model's provider
            keep = {u["provider"] for u in doc["unpriced"]}
            doc["by_model"] = [m for m in doc["by_model"] if m["provider"] in keep]
            doc["by_provider"] = [p for p in doc["by_provider"] if p["provider"] in keep]
            doc["series"] = [s for s in doc["series"] if s["provider"] in keep]
            doc["by_job"] = []
            doc["totals"] = {k: v for k, v in doc["by_provider"][0].items() if k != "provider"}
        # Re-base the recorded window onto the requested one so the fixture lines up with "now" in the browser.
        shift = parse(q["to"]) - parse(doc["window"]["to"])
        doc["window"] = {"from": q["from"], "to": q["to"], "bucket": bucket}
        for s in doc["series"]:
            s["bucket_start"] = iso(parse(s["bucket_start"]) + shift)
        doc["pricing_version"] = self.prices["pricing_version"]
        return doc

    def put_prices(self, body: dict) -> tuple[int, dict]:
        for model, p in (body.get("models") or {}).items():
            for k in ("input", "output", "cache_read", "cache_write"):
                v = p.get(k)
                if v is None and k == "cache_write":
                    continue
                if not isinstance(v, (int, float)) or v < 0:
                    return 422, {"error": {"code": "INVALID_PRICE", "message": f"{model}.{k} must be a non-negative number"}}
        models, mappings = self.prices["models"], self.prices["mappings"]
        for model in body.get("reset") or []:
            if models.get(model, {}).get("source") == "override":
                del models[model]
            mappings.pop(model, None)
        for model, p in (body.get("models") or {}).items():
            models[model] = {**p, "source": "override", "source_note": "set in Mission Control"}
        mappings.update(body.get("mappings") or {})
        self.version += 1
        self.prices["pricing_version"] = f"anthropic-2026-11-03+overrides-{self.version}"
        return 200, self.prices


def serve_mock(port: int) -> tuple[ThreadingHTTPServer, Mock]:
    mock = Mock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # quiet
            pass

        def send(self, status: int, body: object) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            with mock.lock:
                mock.requests.append({"method": "GET", "path": url.path, "query": q})
                if url.path == "/api/session":
                    return self.send(200, {"mode": "development", "authenticated": True})
                if url.path == "/api/health":
                    return self.send(200, {"ok": True})
                if url.path == "/api/jobs":
                    return self.send(200, {"jobs": []})
                if url.path == "/api/v1/usage":
                    return self.send(200, mock.usage(q))
                if url.path == "/api/v1/usage/prices":
                    return self.send(200, mock.prices)
                if url.path == "/__mock/requests":
                    return self.send(200, mock.requests)
            self.send(404, {"error": {"code": "NOT_FOUND", "message": f"mock has no {url.path}"}})

        def do_PUT(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            with mock.lock:
                mock.requests.append({"method": "PUT", "path": self.path, "body": body})
                if self.path == "/api/v1/usage/prices":
                    return self.send(*mock.put_prices(body))
            self.send(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            with mock.lock:
                if self.path == "/__mock/mode":
                    mock.mode = body["mode"]
                    return self.send(200, {"mode": mock.mode})
            self.send(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, mock


def wait_http(url: str, proc: subprocess.Popen, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:  # e.g. the port is taken: never test against someone else's server
            raise RuntimeError(f"vite exited with {proc.returncode} before serving {url}")
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except Exception:
            time.sleep(0.3)
    raise TimeoutError(url)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "artifacts" / "usage-dashboard")
    ap.add_argument("--mock-port", type=int, default=20401)
    ap.add_argument("--vite-port", type=int, default=20400)
    ap.add_argument("--chromium", default="/usr/bin/chromium")
    ap.add_argument("--serve-only", action="store_true")
    args = ap.parse_args()
    assert 20400 <= args.mock_port <= 20420 and 20400 <= args.vite_port <= 20420, "use ports 20400-20420"
    for name in ("usage_day.json", "usage_hour.json", "usage_empty.json"):
        check_contract(load(name))
    args.out.mkdir(parents=True, exist_ok=True)

    server, mock = serve_mock(args.mock_port)
    mock_url = f"http://127.0.0.1:{args.mock_port}"
    env = {**os.environ, "VITE_AMBERD_URL": mock_url, "VITE_DEMO_URL": mock_url, "VITE_AMBER_TOKEN": ""}
    vite = subprocess.Popen(["node", "node_modules/vite/bin/vite.js", "--port", str(args.vite_port), "--strictPort", "--host", "127.0.0.1"],
                            cwd=APP, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{args.vite_port}"
    try:
        wait_http(base + "/", vite)
        if args.serve_only:
            print(f"Usage page: {base}/?view=usage   mock: {mock_url}   (Ctrl+C to stop)")
            vite.wait()
            return 0
        return drive(base, mock, args)
    finally:
        vite.terminate()
        vite.wait(timeout=10)
        server.shutdown()


def usage_requests(mock: Mock) -> list[dict]:
    with mock.lock:
        return [r for r in mock.requests if r["path"] == "/api/v1/usage"]


def drive(base: str, mock: Mock, args) -> int:
    from playwright.sync_api import expect, sync_playwright

    day, hour = load("usage_day.json"), load("usage_hour.json")
    money = lambda v: "<$0.01" if 0 < v < 0.01 else f"${v:,.2f}"
    out: Path = args.out
    report: dict = {"data": "fixtures/usage_api/*.json served by the mock in this script", "checks": {}, "screenshots": []}
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.chromium, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/?view=usage")

        # 1. Cost view, daily (default).
        expect(page.get_by_role("heading", name="Usage & spend", exact=True)).to_be_visible(timeout=30000)
        expect(page.get_by_role("heading", name="Daily cost by provider")).to_be_visible()
        expect(page.get_by_test_id("usage-total")).to_have_text(money(day["totals"]["cost_usd"]))
        assert usage_requests(mock)[-1]["query"]["bucket"] == "day"
        expect(page.locator(".usage-basis")).to_contain_text("API estimate")
        expect(page.locator(".usage-basis")).to_contain_text("unpriced")
        expect(page.locator(".usage-legend")).to_contain_text("Claude Code")
        expect(page.locator(".usage-legend")).to_contain_text("Codex")
        groq_chip = page.locator(".usage-legend li", has_text="Groq")
        expect(groq_chip).to_contain_text("Unpriced")
        assert "$0.00" not in groq_chip.inner_text()
        bars = page.locator(".usage-chart .recharts-bar-rectangle").count()
        assert bars > 10, bars
        fills = page.evaluate("()=>[...new Set([...document.querySelectorAll('.usage-chart .recharts-bar-rectangle path')].map(e=>e.getAttribute('fill')))]")
        assert "#d97757" in fills, fills
        breakdown = page.get_by_role("table", name="Usage breakdown")
        unpriced_row = breakdown.locator("tr", has_text="llama-4-scout")
        expect(unpriced_row).to_contain_text("Unpriced")
        assert "$0.00" not in unpriced_row.inner_text()
        expect(breakdown.locator("tr", has_text="gpt-5.5-codex")).to_contain_text("API estimate")
        expect(breakdown.locator("tr", has_text="claude-haiku-5-5")).to_contain_text("Billed")
        expect(breakdown.locator("tr", has_text="Replay cache")).to_contain_text("Replay")
        unpriced_table = page.get_by_role("table", name="Unpriced models")
        expect(unpriced_table).to_contain_text("llama-4-scout")
        expect(page.get_by_text("Tokens by type")).to_be_visible()
        expect(page.get_by_text("Cost by type")).to_be_visible()
        expect(page.locator(".usage-stat", has_text="Cache savings")).to_contain_text(money(day["totals"]["cache_savings_usd"]))
        expect(page.locator(".usage-stat", has_text="Cache hit rate")).to_contain_text("%")
        page.screenshot(path=str(out / "cost-daily.png"), full_page=True)
        report["screenshots"].append("cost-daily.png")
        report["checks"]["cost_daily"] = {"total": money(day["totals"]["cost_usd"]), "bars": bars, "claude_code_fill": "#d97757", "unpriced_not_zero": True}

        # 2. Tokens view, hourly: toggle metric and bucket; the request must carry bucket=hour.
        page.get_by_role("radiogroup", name="Usage metric").get_by_role("radio", name="Tokens").click()
        expect(page.get_by_role("heading", name="Daily processed tokens by provider")).to_be_visible()
        expect(page.get_by_text("Cost by type")).to_have_count(0)
        n_before = len(usage_requests(mock))
        page.get_by_role("radiogroup", name="Usage period").get_by_role("radio", name="Hourly").click()
        expect(page.get_by_role("heading", name="Hourly processed tokens by provider")).to_be_visible()
        deadline = time.time() + 10
        while len(usage_requests(mock)) == n_before and time.time() < deadline:
            time.sleep(0.1)
        last = usage_requests(mock)[-1]["query"]
        assert last["bucket"] == "hour", last
        span_h = (parse(last["to"]) - parse(last["from"])) / 3600
        assert span_h == 24, span_h
        total_tokens = hour["totals"]["total_tokens"]
        expect(page.get_by_test_id("usage-total")).to_have_text(f"{total_tokens/1e6:.1f}M")
        page.screenshot(path=str(out / "tokens-hourly.png"), full_page=True)
        report["screenshots"].append("tokens-hourly.png")
        report["checks"]["tokens_hourly"] = {"request": last, "window_hours": span_h, "total_tokens": total_tokens}

        # 3. Price editor: Set price on the unpriced model, enter an invalid value, nothing is sent.
        page.get_by_role("radiogroup", name="Usage metric").get_by_role("radio", name="Cost").click()
        page.get_by_role("table", name="Unpriced models").get_by_role("button", name="Set price").click()
        prices = page.get_by_role("table", name="Model prices")
        expect(prices.get_by_role("combobox", name="New model ID")).to_have_value("llama-4-scout")
        expect(page.locator(".usage-savebar")).to_contain_text("Not saved")
        prices.get_by_role("textbox", name="Input price for llama-4-scout").fill("-1")
        prices.get_by_role("textbox", name="Output price for llama-4-scout").fill("0.34")
        prices.get_by_role("textbox", name="Cache read price for llama-4-scout").fill("0.02")
        expect(prices.get_by_role("alert")).to_have_text("Use non-negative numbers for prices.")
        save = page.get_by_role("button", name="Save changes")
        expect(save).to_be_disabled()
        expect(page.locator(".usage-savebar")).to_contain_text("1 to fix")
        invalid = prices.locator("input[aria-invalid=true]")
        expect(invalid).to_have_count(1)
        expect(invalid).to_have_attribute("aria-label", "Input price for llama-4-scout")
        page.locator("#usage-prices").scroll_into_view_if_needed()
        page.screenshot(path=str(out / "price-editor-invalid.png"), full_page=False)
        page.locator("#usage-prices").screenshot(path=str(out / "price-editor-invalid-panel.png"))
        report["screenshots"] += ["price-editor-invalid.png", "price-editor-invalid-panel.png"]
        assert not any(r["method"] == "PUT" for r in mock.requests)
        # Other validation paths.
        prices.get_by_role("textbox", name="Input price for llama-4-scout").fill("abc")
        expect(prices.get_by_role("alert")).to_have_text("Use non-negative numbers for prices.")
        prices.get_by_role("combobox", name="Map llama-4-scout to").fill("llama-4-scout")
        expect(prices.get_by_role("alert")).to_have_text("Map to a different model.")
        prices.get_by_role("combobox", name="Map llama-4-scout to").fill("")
        prices.get_by_role("textbox", name="Input price for llama-4-scout").fill("")
        expect(prices.get_by_role("alert")).to_have_text("Input is required.")
        # Refresh re-reads usage and prices but keeps an unsaved draft.
        n_before = len(usage_requests(mock))
        page.get_by_role("button", name="Refresh usage").click()
        deadline = time.time() + 10
        while len(usage_requests(mock)) == n_before and time.time() < deadline:
            time.sleep(0.1)
        assert len(usage_requests(mock)) > n_before
        expect(page.get_by_role("button", name="Refresh usage")).to_be_enabled()
        expect(prices.get_by_role("combobox", name="New model ID")).to_have_value("llama-4-scout")
        expect(page.locator(".usage-savebar")).to_contain_text("Not saved")
        # Discard restores the saved state.
        page.get_by_role("button", name="Discard changes").click()
        expect(prices.get_by_role("combobox", name="New model ID")).to_have_count(0)
        expect(page.locator(".usage-savebar")).to_contain_text("All prices saved")
        # Valid save sends exactly the changed model, then the page re-reads prices and usage.
        page.get_by_role("button", name="+ Add model price").click()
        prices.get_by_role("combobox", name="New model ID").fill("llama-4-scout")
        prices.get_by_role("textbox", name="Input price for llama-4-scout").fill("0.11")
        prices.get_by_role("textbox", name="Output price for llama-4-scout").fill("0.34")
        prices.get_by_role("textbox", name="Cache read price for llama-4-scout").fill("0.02")
        prices.get_by_role("button", name="Reset price for claude-haiku-5-5 to automatic").click()
        expect(page.locator(".usage-savebar")).to_contain_text("Not saved · 2 changes")
        save.click()
        expect(page.locator(".usage-savebar")).to_contain_text("Saved")
        put = [r for r in mock.requests if r["method"] == "PUT"]
        assert len(put) == 1, put
        assert put[0]["body"] == {"models": {"llama-4-scout": {"input": 0.11, "output": 0.34, "cache_read": 0.02, "cache_write": None, "cache_write_1h": None}},
                                  "reset": ["claude-haiku-5-5"]}, put[0]["body"]
        expect(page.locator("#usage-prices .usage-kicker")).to_have_text("anthropic-2026-11-03+overrides-4")
        # The server-side 422 is surfaced through the typed client as an ApiError.
        status = page.evaluate("""async()=>{const {usage,ApiError}=await import('/src/api.ts');
          try{await usage.savePrices({models:{x:{input:-1,output:1,cache_read:0,cache_write:null}}});return 0}catch(e){return e instanceof ApiError?e.status:-1}}""")
        assert status == 422, status
        report["checks"]["price_editor"] = {"invalid_blocks_save": True, "messages": ["Use non-negative numbers for prices.", "Map to a different model.", "Input is required."],
                                            "put_body": put[0]["body"], "server_422_surfaces_as_ApiError": True}

        # 3b. A window whose only usage is unpriced must not read as $0. Prices were reset above, so restore the fixture's.
        mock.prices = load("prices.json")
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{args.mock_port}/__mock/mode", data=b'{"mode":"unpriced_only"}', method="POST",
                                                      headers={"Content-Type": "application/json"}))
        page.get_by_role("radiogroup", name="Usage period").get_by_role("radio", name="Daily").click()
        page.get_by_role("button", name="Refresh usage").click()
        expect(page.get_by_test_id("usage-total")).to_have_text("Unpriced")
        expect(page.locator(".usage-basis")).to_contain_text("No priced usage")
        expect(page.locator(".usage-empty")).to_contain_text("No priced usage in this window.")
        # Prices changed on the server (the fixture was restored): a clean editor follows them, with no phantom draft.
        expect(page.locator(".usage-savebar")).to_contain_text("All prices saved")
        expect(page.get_by_role("table", name="Model prices")).not_to_contain_text("llama-4-scout")
        expect(page.locator(".usage-stat", has_text="Cost")).to_contain_text("Unpriced")
        assert "$0.00" not in page.get_by_test_id("usage-total").inner_text()
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=str(out / "unpriced-only.png"), full_page=False)
        report["screenshots"].append("unpriced-only.png")
        report["checks"]["unpriced_only_window"] = {"headline": "Unpriced", "never_zero_dollars": True}

        # 4. Empty window.
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{args.mock_port}/__mock/mode", data=b'{"mode":"empty"}', method="POST",
                                                      headers={"Content-Type": "application/json"}))
        page.get_by_role("button", name="Refresh usage").click()
        expect(page.locator(".usage-empty")).to_contain_text("No activity in this window.")
        expect(page.get_by_role("table", name="Usage breakdown")).to_contain_text("No activity in this window.")
        expect(page.get_by_test_id("usage-total")).to_have_text("$0.00")
        expect(page.locator(".usage-basis")).to_have_text("No model calls in this window")
        expect(page.get_by_role("table", name="Unpriced models")).to_have_count(0)
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=str(out / "empty.png"), full_page=True)
        report["screenshots"].append("empty.png")
        report["checks"]["empty"] = {"chart_and_table_empty_state": True}

        # Navigation entry: the top bar reaches the page.
        page.goto(base + "/?view=jobs")
        page.get_by_role("button", name="Settings", exact=True).click()
        page.get_by_role("navigation", name="Settings sections").get_by_role("button", name="Usage & spend").click()
        expect(page.get_by_role("heading", name="Usage & spend", exact=True)).to_be_visible()
        report["checks"]["nav_entry"] = {"settings_section_visible": True}
        browser.close()
    report["page_errors"] = errors
    assert not errors, errors
    (out / "usage-verification.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
