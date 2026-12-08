#!/usr/bin/env python
"""End-to-end smoke check of the hosted demo (``scripts/demo.py --public`` / ``--amber-script``).

    uv run --all-packages python scripts/smoke_hosted_demo.py --base http://127.0.0.1:7860 --token T [--reset]
    uv run --all-packages python scripts/smoke_hosted_demo.py --amberd http://127.0.0.1:8700 \
        --demo http://127.0.0.1:8710 --token T

Walks the visitor path on a fresh (empty) world: every Amber script step in order, the scripted chat prompts, staging
the award from chat and confirming it by typing ``confirm`` (a DRAFT PO receipt must come back), a crash followed by the
automatic restart, and optionally ``/demo/reset`` (the world must come back empty). ``--base`` goes through the UI
origin (the same /api and /demo proxy a browser uses); ``--amberd``/``--demo`` hit the services directly. Exits non-zero on
the first failed predicate.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

ARGS: argparse.Namespace


def req(method: str, url: str, body: dict | None = None, timeout: float | None = None) -> tuple[int, dict]:
    timeout = max(timeout or 0, ARGS.timeout)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {ARGS.token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def api(method, path, body=None):
    return req(method, ARGS.amberd + path, body)


def demo(method, path, body=None):
    return req(method, ARGS.demo + path, body)


def check(ok: bool, what: str, detail=None) -> None:
    print(("PASS " if ok else "FAIL ") + what + ("" if ok or detail is None else f"\n     {detail}"), flush=True)
    if not ok:
        sys.exit(1)


def wait(pred, what: str, timeout: float | None = None):
    deadline = time.time() + max(timeout or 0, ARGS.timeout)
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last:
                return last
        except (OSError, ValueError) as exc:
            last = exc
        time.sleep(1)
    check(False, what, last)


def chat(message: str, thread: str | None = None, page: dict | None = None) -> dict:
    body = {"message": message, "page_context": page or {"view": "chat"}, "input_mode": "text"}
    if thread:
        body["thread_id"] = thread
    code, reply = api("POST", "/api/assistant/chat", body)
    check(code == 200, f"chat 200: {message!r}", (code, reply))
    return reply


def main() -> int:
    global ARGS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", help="UI origin; /api and /demo are proxied through it")
    ap.add_argument("--amberd", default="http://127.0.0.1:8700")
    ap.add_argument("--demo", default="http://127.0.0.1:8710")
    ap.add_argument("--token", required=True)
    ap.add_argument("--reset", action="store_true", help="also POST /demo/reset and check the world comes back empty")
    ap.add_argument("--skip-crash", action="store_true")
    ap.add_argument("--timeout", type=float, default=120,
                    help="seconds per request / wait (raise it for a 0.1-CPU host such as Render free)")
    ARGS = ap.parse_args()
    if ARGS.base:
        ARGS.amberd = ARGS.demo = ARGS.base.rstrip("/")

    status = wait(lambda: (s := demo("GET", "/demo/status")[1]) and s.get("amberd") == "up" and s, "demo is up")
    check(status.get("mode") == "script", "demo runs the Amber script", status.get("mode"))
    steps = {s["id"]: s["state"] for s in status["script"]}
    check(steps.get("goal") == "ready" and steps.get("quotes") == "blocked", "fresh world: only first steps ready", steps)
    code, brief = api("GET", "/api/assistant/brief")
    check(code == 200 and brief["status"]["chat"]["available"], "scripted chat provider is available", brief.get("status"))
    check(brief["total_jobs"] == 0, "fresh world has no jobs", brief["total_jobs"])

    code, blocked = demo("POST", "/demo/script/quotes")
    check(code == 409, "an out-of-order step is refused", (code, blocked))

    t0 = time.time()
    for step in ("goal", "quotes", "status", "rev-b", "chase"):
        code, body = demo("POST", f"/demo/script/{step}")
        check(code == 200 and body.get("ok"), f"Amber step {step!r} ({time.time() - t0:.1f}s)", (code, body))
        print("     ->", json.dumps(body["result"])[:220])
    steps = {s["id"]: s["state"] for s in demo("GET", "/demo/status")[1]["script"]}
    check(all(steps[k] == "done" for k in ("goal", "quotes", "rev-b", "chase")) and steps["status"] == "ready",
          "every one-shot step is done; status stays repeatable", steps)

    first = chat("Brief me on what needs attention")
    check("a decision from you" in first["text"], "brief names the decisions", first["text"])
    thread = first["thread_id"]
    for prompt, expect in (("What decisions are waiting for review?", "waiting for your review"),
                           ("Why is this supplier recommended?", "is recommended at"),
                           ("What risks or flags did the specialists raise?", "specialists raised"),
                           ("What has Tern done?", "recorded work"),
                           ("What has changed on this job?", "revised quote")):
        reply = chat(prompt, thread)
        check(expect in reply["text"] and reply.get("guard", {}).get("removed", 0) == 0,
              f"chat answers {prompt!r}", (reply["text"], reply.get("guard")))
        print("     ->", reply["text"][:160])
    why = chat("Why is this supplier recommended?", thread)
    check("Tarnhollow" in why["text"], "after Revision B the recommendation is Tarnhollow (V-B)", why["text"])

    staged = chat("Stage the award approval", thread)
    approvals = [a for a in staged.get("actions", []) if a.get("kind") == "approve"]
    check(len(approvals) == 1 and approvals[0].get("state") == "staged" and staged.get("review"),
          "chat stages exactly one award review", staged.get("actions"))
    spoken = api("POST", "/api/assistant/chat", {"message": "confirm", "thread_id": thread, "input_mode": "voice",
                                                 "page_context": {"view": "chat"}})[1]
    check(not spoken.get("executed"), "a spoken confirm approves nothing", spoken.get("text"))
    done = chat("confirm", thread)
    receipts = done.get("executed") or []
    check(len(receipts) == 1 and receipts[0].get("status") == "APPROVED", "typed confirm approves the award",
          done.get("text"))
    job1 = demo("GET", "/demo/status")[1]["job1"]
    ledger = wait(lambda: [e for e in api("GET", f"/api/jobs/{job1}/ledger")[1]["entries"]
                           if e.get("action") == "create_po_draft"], "a DRAFT PO ledger entry appears", 60)
    print("     ->", json.dumps(ledger[0])[:220])
    check(len(ledger) == 1, "exactly one PO draft in the ledger", ledger)

    if not ARGS.skip_crash:
        code, body = demo("POST", "/demo/crash")
        check(code == 200, "crash kills amberd (kill -9)", body)
        wait(lambda: demo("GET", "/demo/status")[1].get("amberd") == "up", "amberd auto-resumes after the crash", 120)
        jobs = wait(lambda: api("GET", "/api/jobs")[1].get("jobs"), "jobs survive the crash", 60)
        check(len(jobs) == 2, "both jobs are still there after the restart", len(jobs))

    if ARGS.reset:
        code, body = demo("POST", "/demo/reset")
        check(code == 202, "reset accepted", body)

        def fresh():
            s = demo("GET", "/demo/status")[1]
            return s.get("amberd") == "up" and s.get("job1") is None and s
        wait(fresh, "world comes back after reset", 180)
        code, brief = api("GET", "/api/assistant/brief")
        check(code == 200 and brief["total_jobs"] == 0, "reset world is empty", brief.get("total_jobs"))
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
