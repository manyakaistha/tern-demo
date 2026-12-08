#!/usr/bin/env python
"""Exercise runtime sign-in against an already running local production UI.

Pass --url, --credential-file and --out. Credentials are read from the private file and never printed.
Requires Node.js, Chromium and playwright-core; PLAYWRIGHT_CORE_PATH may point at its module directory.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

JS = r'''
const fs = require('fs');
const { chromium } = require(process.env.AMBER_VERIFY_PLAYWRIGHT);
(async () => {
  const credential = fs.readFileSync(process.env.AMBER_VERIFY_CREDENTIAL_FILE, 'utf8').trim();
  if (!credential) throw new Error('Empty credential file');
  const browser = await chromium.launch({executablePath: process.env.AMBER_VERIFY_CHROMIUM, headless:true, args:['--no-sandbox']});
  const result = {checks: []};
  const record = (name) => result.checks.push(name);
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(process.env.AMBER_VERIFY_URL, {waitUntil:'domcontentloaded'});
    const input = page.getByLabel('Access credential');
    await input.waitFor({timeout:30000});
    await input.fill('invalid-credential-for-verification');
    await page.getByRole('button', {name:'Sign in'}).click();
    await page.getByRole('alert').waitFor();
    record('invalid credential refused');
    await input.fill(credential);
    await page.getByRole('button', {name:'Sign in'}).click();
    await page.getByRole('button', {name:'Sign out'}).waitFor({timeout:30000});
    record('valid credential signs in');
    const stored = await page.evaluate(() => JSON.stringify({local: {...localStorage}, session: {...sessionStorage}}));
    if (stored.includes(credential)) throw new Error('credential persisted in web storage');
    record('credential absent from local and session storage');
    const other = await context.newPage();
    await other.goto(process.env.AMBER_VERIFY_URL, {waitUntil:'domcontentloaded'});
    await other.getByLabel('Access credential').waitFor({timeout:30000});
    record('new tab requires sign-in');
    await other.close();
    await page.reload({waitUntil:'domcontentloaded'});
    await page.getByLabel('Access credential').waitFor({timeout:30000});
    record('refresh requires sign-in');
    await page.getByLabel('Access credential').fill(credential);
    await page.getByRole('button', {name:'Sign in'}).click();
    await page.getByRole('button', {name:'Sign out'}).waitFor({timeout:30000});
    await page.getByRole('button', {name:'Sign out'}).click();
    await page.getByLabel('Access credential').waitFor({timeout:30000});
    record('sign-out clears session');
    result.status = 'PASSED';
  } catch (error) {
    result.status = 'FAILED';
    result.error = 'Browser verification failed; inspect service and UI configuration.';
  } finally { await browser.close(); }
  process.stdout.write(JSON.stringify(result));
  if (result.status !== 'PASSED') process.exitCode = 1;
})().catch(() => { process.stdout.write(JSON.stringify({status:'FAILED',error:'Browser failed to start'})); process.exitCode=1; });
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("verification requires a loopback HTTP URL")
    module = os.environ.get("PLAYWRIGHT_CORE_PATH", str(Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright-core"))
    env = dict(os.environ, AMBER_VERIFY_PLAYWRIGHT=module, AMBER_VERIFY_CREDENTIAL_FILE=str(Path(args.credential_file).resolve()),
               AMBER_VERIFY_URL=args.url, AMBER_VERIFY_CHROMIUM=args.chromium)
    try:
        proc = subprocess.run(["node", "-"], input=JS, text=True, capture_output=True, env=env, timeout=180)
        result = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        result = {"status": "FAILED", "error": "Browser runner unavailable or timed out"}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"status": result["status"], "output": str(out)}))
    return 0 if result["status"] == "PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
