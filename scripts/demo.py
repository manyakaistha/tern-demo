#!/usr/bin/env python
"""One-command Amber Computer demo (blueprint section 14.1), same on Windows and POSIX.

    uv run --all-packages python scripts/demo.py [--fresh] [--finish] [--manual-rev-b] [--live] [--ui dev|preview|none]
    make demo

Starts the nine MCP servers that exist for config/servers.yaml (doc-parser, bid-leveler, spec-compliance, schedule-risk,
email, erp, schedule, vault, vendor-intel; no mcp-notify server exists yet) and amberd against one blob directory, the
Mission Control UI (Vite), and a demo-control service (default 127.0.0.1:8710):

    GET  /demo/status          POST /demo/inject-rev-b      POST /demo/crash      POST /demo/resume
    POST /demo/advance {"days": N}   advance the simulated engine clock (quote-wait deadlines, reminders, escalations)
    GET  /demo/proof?job=<id>        the judge-readable proof export for a job (JSON; markdown at /demo/proof.md?job=)

It then drives Job #1 (Alpha procurement: plan approval, RFQs, vendor replies, Rev B flips the recommendation, the award
ticket stays OPEN for the presenter; ``--finish`` approves it; ``--manual-rev-b`` stops before Rev B so the presenter
clicks "Inject Rev B") and Job #2 (chase late submittals), prints the URLs, and stays up until Ctrl+C. Teardown kills
every child process tree (amber_connectors_sdk.proc). Replay is deterministic unless ``--live`` passes AMBER_* through.

``--amber-script`` (implied by ``--public``) seeds nothing at boot. Instead the Demo panel lists Amber's predecided inputs
(``AMBER_SCRIPT``), and a visitor sends them one at a time; each is a real inbound MCP call on amberd:

    GET  /demo/script               the steps, their Amber message and state
    POST /demo/script/<step>        send one step (goal, quotes, rev-b, chase, status)
    POST /demo/reset                tear the world down and boot a fresh, empty one (same ports and token)

``--public`` is the hosted-demo profile: the Amber script, the scripted chat provider (``AMBER_ASSISTANT_PROVIDER=demo``,
no model key), Vite preview on ``--ui-host``, and an automatic restart of amberd ``--auto-resume`` seconds after a crash.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from amber_connectors_sdk.proc import hard_kill, kill_tree, terminate_tree  # noqa: E402
from amber_harness.clock import FileClock, advance_clock_file, iso  # noqa: E402
from amber_harness.proof_export import build_proof, render_markdown  # noqa: E402
import httpx2  # noqa: E402
from mcp import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from seed_alpha import SeedWorld, inject_rev_b, seed_job1, seed_job2  # noqa: E402
from test_job2_late_submittals_e2e import start_job as start_job2, submit_window  # noqa: E402
from test_wave2_procurement_e2e import AMBERD, approve, receive, start_job, submit_context, ticket  # noqa: E402
from test_connectors_harness import call  # noqa: E402

UI_DIR = ROOT / "apps/mission_control"


def amberd_client(url: str, token: str) -> Client:
    """MCP client for amberd (which requires the bearer token) on a fresh transport."""
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)
    return Client(streamable_http_client(url, http_client=http))


def say(msg: str) -> None:
    print(msg, flush=True)


def mask(token: str) -> str:
    return token[:4] + "..." + token[-2:] if len(token) > 8 else "****"


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        return s.connect_ex(("127.0.0.1", port)) != 0


def wait_port(port: int, proc: subprocess.Popen, what: str, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{what} exited with {proc.returncode}")
        if not port_free(port):
            return
        time.sleep(0.2)
    raise TimeoutError(f"{what} did not open port {port}")


# Amber's predecided inputs (--amber-script). Each step is what Amber, the upstream assistant, sends Tern over the
# inbound MCP server; ``after`` lists the steps that must be done first. Approvals stay with the visitor except where a
# step says the demo script acknowledges something (recorded as a ``script:`` actor, never a person).
AMBER_SCRIPT = [
    {"id": "goal", "after": [], "tool": "create_procurement_job + submit_external_event",
     "title": "Amber asks Tern to buy the switchgear",
     "message": "Procure the Alpha 480V main switchgear package SWG-480V-DC02 (spec 26 23 00, UL 1558). Budget cap "
                "$1,450,000, planned award Jan 11, 2027. Invite V-A, V-B, V-C and V-D. Spec PDF and allowances "
                "workbook attached.",
     "outcome": "Tern plans the job and drafts the RFQ emails. Nothing goes out until a person approves them."},
    {"id": "quotes", "after": ["goal"], "tool": "submit_external_event x5",
     "title": "Amber forwards the supplier replies",
     "message": "Five supplier emails arrived: quotes from V-A (PDF), V-B (Excel) and V-C (scanned PDF), a no-bid from "
                "V-D, and an unsolicited email from V-X.",
     "outcome": "If you have not approved the RFQs yourself, the demo script approves them first. Tern parses and "
                "levels the quotes, checks them against the spec and opens an award review for you. Specialist "
                "escalations are acknowledged by the demo script."},
    {"id": "rev-b", "after": ["quotes"], "tool": "submit_external_event",
     "title": "Amber forwards V-B's Revision B",
     "message": "Tarnhollow Power Systems (V-B) sent Revision B of its quote, which fixes the 100 kA interrupting rating.",
     "outcome": "Only the steps that read V-B's quote re-run. The Revision A review is retired and a new award "
                "review opens."},
    {"id": "chase", "after": [], "tool": "create_procurement_job + submit_external_event",
     "title": "Amber asks Tern to chase late submittals",
     "message": "Chase every submittal more than a week late.",
     "outcome": "Tern drafts one follow-up per late submittal and waits for you to approve the batch."},
    {"id": "status", "after": ["goal"], "tool": "get_job_state", "repeatable": True,
     "title": "Amber checks on the switchgear job",
     "message": "What is the state of the switchgear job?",
     "outcome": "Tern returns the job status, open approvals and progress, the same answer any MCP client gets."},
]


class Demo:
    def __init__(self, world: SeedWorld | None, args, token: str):
        self.world, self.args, self.token = world, args, token
        self.lock = threading.Lock()
        self.phase = "starting"
        self.jobs: dict[str, str] = {}
        self.rev_b_injected = False
        self.crashes = 0
        self.crashed_at: float | None = None
        self.amberd_url = ""
        self.done: dict[str, dict] = {}       # script step id -> {"at": iso, "result": summary}
        self.running: str | None = None
        self.reset_requested = threading.Event()
        self.ui_started = False

    @property
    def amberd_up(self) -> bool:
        p = self.world.amberd_proc if self.world else None
        # Alive is not enough: right after a (re)start the process exists before it listens.
        return bool(p and p.proc and p.proc.poll() is None) and not port_free(self.args.amberd_port)

    def script(self) -> list[dict]:
        out = []
        for step in AMBER_SCRIPT:
            if self.running == step["id"]:
                state = "running"
            elif step["id"] in self.done and not step.get("repeatable"):
                state = "done"
            elif all(dep in self.done for dep in step["after"]):
                state = "ready"
            else:
                state = "blocked"
            out.append({k: v for k, v in step.items() if k != "repeatable"}
                       | {"state": state, "last": self.done.get(step["id"])})
        return out

    def status(self) -> dict:
        return {"phase": self.phase, "amberd": "up" if self.amberd_up else "down", "amberd_url": self.amberd_url,
                "job1": self.jobs.get("job1"), "job2": self.jobs.get("job2"), "manual_rev_b": self.args.manual_rev_b,
                "rev_b_injected": self.rev_b_injected, "crashes": self.crashes, "live_llm": self.args.live,
                "mode": "script" if self.args.amber_script else "auto", "public": self.args.public,
                "script": self.script() if self.args.amber_script else None}

    def _mcp(self, fn):
        async def go():
            async with amberd_client(self.amberd_url + "/mcp", self.token) as c:
                return await fn(c)
        return asyncio.run(go())

    # ---- actions (called from HTTP threads)
    def run_step(self, step_id: str) -> tuple[int, dict]:
        step = next((s for s in AMBER_SCRIPT if s["id"] == step_id), None)
        if step is None:
            return 404, {"error": f"unknown step {step_id!r}"}
        with self.lock:
            if not self.amberd_up:
                return 409, {"error": "amberd is down; resume first"}
            state = next(s["state"] for s in self.script() if s["id"] == step_id)
            if state != "ready":
                return 409, {"error": f"step {step_id!r} is {state}"}
            self.running = step_id
            try:
                result = self._mcp(lambda c: self._step(c, step_id))
            finally:
                self.running = None
            self.done[step_id] = {"at": iso(FileClock(self.world.clock_file).now()), "result": result}
            return 200, {"ok": True, "step": step_id, "result": result}

    async def _step(self, c, step_id: str) -> dict:
        world = self.world
        if step_id == "goal":
            self.jobs["job1"] = job = await start_job(c, request_id="amber-demo-alpha")
            await submit_context(c, job)
            await ticket(c, world, job, "Approve RFQs")
            self.phase = "job1: waiting for RFQ approval"
            return {"job_id": job, "waiting_for": "Approve RFQs"}
        if step_id == "quotes":
            job = self.jobs["job1"]
            state = (await call(c, AMBERD, "get_job_state", {"job_id": job}))["result"]
            rfq = next((t for t in state["open_hitl"] if t["title"].startswith("Approve RFQs")), None)
            if rfq:
                await approve(c, rfq)
            for vendor, name, extra in (("V-A", "email_VA_quote.eml", {}), ("V-B", "email_VB_quote.eml", {}),
                                        ("V-C", "email_VC_quote.eml", {}), ("V-X", "email_VX_unsolicited.eml", {}),
                                        ("V-D", "email_VD_nobid.eml", {"disposition": "NO_BID"})):
                await receive(c, job, vendor, name, **extra)
            award = await ticket(c, world, job, "Approve V-C Rev A")
            self.phase = "job1: award review open"
            return {"job_id": job, "rfqs_approved_by": "demo script" if rfq else "you", "emails": 5,
                    "waiting_for": award["title"]}
        if step_id == "rev-b":
            job = self.jobs["job1"]
            await inject_rev_b(c, world, job)
            self.rev_b_injected = True
            self.phase = "job1: Revision B award review open"
            return {"job_id": job, "waiting_for": "Approve V-B Rev B"}
        if step_id == "chase":
            created = await start_job2(c, request_id="amber-demo-chase")
            self.jobs["job2"] = job2 = created["job_id"]
            await submit_window(c, job2)
            t = await ticket(c, world, job2, "Approve 5 submittal follow-up")
            return {"job_id": job2, "waiting_for": t["title"]}
        if step_id == "status":
            state = (await call(c, AMBERD, "get_job_state", {"job_id": self.jobs["job1"]}))["result"]
            return {"job_id": state["job_id"], "status": state["status"],
                    "open_approvals": [t["title"] for t in state["open_hitl"]],
                    **{k: state[k] for k in ("progress", "outcome") if k in state}}
        raise KeyError(step_id)

    def inject(self) -> tuple[int, dict]:
        if self.args.amber_script:
            return self.run_step("rev-b")
        with self.lock:
            if not self.amberd_up:
                return 409, {"error": "amberd is down; resume first"}
            if "job1" not in self.jobs:
                return 409, {"error": "job #1 is not ready yet"}
            job = self.jobs["job1"]
            result = self._mcp(lambda c: receive(c, job, "V-B", "email_VB_revB.eml", rev="B"))
            self.rev_b_injected = True
            return 200, {"ok": True, "job_id": job, "result": result}

    def reset(self) -> tuple[int, dict]:
        if not self.args.amber_script:
            return 409, {"error": "reset is only available with --amber-script"}
        self.reset_requested.set()
        return 202, {"ok": True, "resetting": True}

    def advance(self, body: dict) -> tuple[int, dict]:
        """Advance the simulated engine clock (amberd runs on a FileClock) by days/hours; amberd ticks within ~0.5s."""
        kw = {k: float(body[k]) for k in ("days", "hours", "minutes") if k in body}
        if not kw or any(v <= 0 for v in kw.values()):
            return 400, {"error": 'body must carry a positive "days", "hours" or "minutes"'}
        with self.lock:
            before = FileClock(self.world.clock_file).now()
            after = advance_clock_file(self.world.clock_file, **kw)
            return 200, {"ok": True, "advanced": kw, "engine_clock_before": iso(before), "engine_clock_after": iso(after)}

    def proof(self, job: str | None, markdown: bool = False) -> tuple[int, dict | str]:
        job = job or self.jobs.get("job1")
        if not job:
            return 409, {"error": "no job yet"}
        try:
            proof = build_proof(self.world.harness, job, mail_db=self.world.mail, erp_db=self.world.erp)
        except KeyError as exc:
            return 404, {"error": str(exc)}
        return 200, render_markdown(proof) if markdown else proof

    def crash(self) -> tuple[int, dict]:
        with self.lock:
            if not self.amberd_up:
                return 409, {"error": "amberd is already down"}
            proc = self.world.amberd_proc.proc
            pid = proc.pid
            hard_kill(pid)
            rc = proc.wait(10)
            self.crashes += 1
            self.crashed_at = time.time()
            return 200, {"ok": True, "killed_pid": pid, "returncode": rc}

    def resume(self) -> tuple[int, dict]:
        with self.lock:
            if self.amberd_up:
                return 409, {"error": "amberd is already up"}
            self.world.restart_amberd()
            self.crashed_at = None
            return 200, {"ok": True, "pid": self.world.amberd_proc.proc.pid, "amberd_url": self.amberd_url}


def make_handler(demo: Demo):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep stdout quiet
            pass

        def _send(self, code: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authed(self) -> bool:
            if self.headers.get("Authorization") == f"Bearer {demo.token}":
                return True
            self._send(401, {"error": "bearer token required"})
            return False

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path not in ("/demo/status", "/demo/script", "/demo/proof", "/demo/proof.md"):
                self._send(404, {"error": "not found"})
            elif self._authed():
                if path == "/demo/status":
                    self._send(200, demo.status())
                    return
                if path == "/demo/script":
                    self._send(200, {"steps": demo.script() if demo.args.amber_script else []})
                    return
                if demo.world is None:
                    self._send(409, {"error": "the demo is resetting"})
                    return
                job = (parse_qs(query).get("job") or [None])[0]
                code, body = demo.proof(job, markdown=path.endswith(".md"))
                if isinstance(body, str):
                    data = body.encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "text/markdown; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send(code, body)

        def do_POST(self):
            path = self.path.split("?")[0]
            routes = {"/demo/inject-rev-b": demo.inject, "/demo/crash": demo.crash, "/demo/resume": demo.resume,
                      "/demo/reset": demo.reset}
            fn = routes.get(path)
            if path.startswith("/demo/script/"):
                step = path.removeprefix("/demo/script/")
                fn = lambda: demo.run_step(step)  # noqa: E731
            if path == "/demo/advance":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    body = {}
                fn = lambda: demo.advance(body if isinstance(body, dict) else {})  # noqa: E731
            if fn is None:
                self._send(404, {"error": "not found"})
            elif self._authed():
                if demo.world is None and path != "/demo/reset":
                    self._send(409, {"error": "the demo is resetting; try again in a few seconds"})
                    return
                try:
                    code, body = fn()
                except Exception as exc:  # report to the presenter instead of dropping the connection
                    code, body = 500, {"error": f"{type(exc).__name__}: {exc}"[:300]}
                self._send(code, body)
    return H


def start_ui(args, token: str, amberd_url: str, data: Path, cleanup: ExitStack) -> None:
    node = shutil.which("node")
    if node is None:
        raise SystemExit("node is required for the Mission Control UI (or pass --ui none)")
    if not (UI_DIR / "node_modules").exists():
        npm = shutil.which("npm")
        if npm is None:
            raise SystemExit("npm is required to install Mission Control dependencies")
        say("installing Mission Control dependencies (npm ci)...")
        subprocess.run([npm, "ci"], cwd=UI_DIR, check=True)
    vite = str(UI_DIR / "node_modules/vite/bin/vite.js")
    env = {**os.environ, "VITE_AMBERD_URL": amberd_url, "VITE_DEMO_URL": f"http://127.0.0.1:{args.demo_port}",
           "VITE_AMBER_TOKEN": token, **({"VITE_PUBLIC_DEMO": "1"} if args.public else {})}
    log = open(data / "ui.log", "ab")
    cleanup.callback(log.close)
    if args.ui == "preview":
        say("building Mission Control (vite build)...")
        subprocess.run([node, vite, "build"], cwd=UI_DIR, env=env, check=True, stdout=log, stderr=log)
    cmd = [node, vite, "preview" if args.ui == "preview" else "dev", "--host", args.ui_host,
           "--port", str(args.ui_port), "--strictPort"]
    proc = subprocess.Popen(cmd, cwd=UI_DIR, env=env, stdout=log, stderr=log)

    def stop():
        if proc.poll() is None:
            terminate_tree(proc)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
    cleanup.callback(stop)
    wait_port(args.ui_port, proc, "vite")
    say(f"ui pid={proc.pid}")


def boot(demo: Demo, data: Path, token: str, cleanup: ExitStack) -> None:
    """Start the MCP servers and amberd for one world; in auto mode also drive the scripted run."""
    args = demo.args
    world = SeedWorld(data, cleanup, token, amberd_port=args.amberd_port, economics_dir=data / "economics")
    world.clock_file = data / "clock.json"  # amberd's engine clock: real time + the offset /demo/advance writes
    world.clock_file.write_text('{"offset_seconds": 0}')
    world.start_specialists()
    world.start_extra_servers()
    for name, url in sorted(world.urls.items()):
        say(f"  {name:20s} {url}")
    demo.world = world
    demo.amberd_url = world.start_amberd().removesuffix("/mcp")
    say(f"amberd up at {demo.amberd_url} (pid {world.amberd_proc.proc.pid})")
    if args.amber_script:
        demo.phase = "ready (Amber script: send the first step from the Demo panel)"
        return

    async def drive():
        async with amberd_client(demo.amberd_url + "/mcp", token) as c:
            demo.phase = "job1"
            demo.jobs["job1"] = job1 = await seed_job1(c, world, finish=args.finish, manual_rev_b=True)
            say(f"job #1 {job1}: plan approved, RFQs sent, vendor responses in")
            if not args.manual_rev_b:
                demo.phase = "rev-b"
                await inject_rev_b(c, world, job1, finish=args.finish)
                demo.rev_b_injected = True
                say("job #1: Rev B landed, recommendation flipped, award ticket "
                    + ("approved" if args.finish else "OPEN for the presenter"))
            demo.phase = "job2"
            demo.jobs["job2"] = job2 = await seed_job2(c, world)
            say(f"job #2 {job2}: late-submittal chase SUCCEEDED")
    asyncio.run(drive())
    demo.phase = "ready" if not args.manual_rev_b else "ready (waiting for Inject Rev B)"


def wipe(data: Path) -> None:
    if data.exists():
        shutil.rmtree(data)
    data.mkdir(parents=True, exist_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=str(ROOT / "var/demo"), help="data dir (db, blobs, logs); default var/demo")
    ap.add_argument("--fresh", action="store_true", help="wipe the data dir first (required if it is not empty)")
    ap.add_argument("--token", default=os.environ.get("AMBER_TOKEN"), help="bearer token (default: $AMBER_TOKEN or random)")
    ap.add_argument("--finish", action="store_true", help="also approve the Rev B award ticket")
    ap.add_argument("--manual-rev-b", action="store_true", help="stop before Rev B; click Inject Rev B in the Demo panel")
    ap.add_argument("--amber-script", action="store_true",
                    help="seed nothing; the Demo panel sends Amber's predecided inputs one step at a time")
    ap.add_argument("--public", action="store_true",
                    help="hosted demo: --amber-script, scripted chat provider, --ui preview, auto-resume after a crash")
    ap.add_argument("--auto-resume", type=float, default=None, metavar="S",
                    help="restart amberd S seconds after a crash (default: 45 with --public, else off)")
    ap.add_argument("--live", action="store_true", help="live LLM: pass AMBER_* / provider env through (default: deterministic replay)")
    ap.add_argument("--ui", choices=("dev", "preview", "none"), default=None,
                    help="Vite dev server (default), build+preview (default with --public), or no UI")
    ap.add_argument("--ui-host", default=os.environ.get("MC_UI_HOST", "127.0.0.1"),
                    help="UI bind address (0.0.0.0 in a container)")
    ap.add_argument("--amberd-port", type=int, default=8700)
    ap.add_argument("--demo-port", type=int, default=8710)
    ap.add_argument("--ui-port", type=int, default=int(os.environ.get("PORT", 5173)))
    ap.add_argument("--no-hold", action="store_true", help="tear down right after the scripted run")
    args = ap.parse_args()
    if args.public:
        args.amber_script = True
        args.ui = args.ui or "preview"
        args.auto_resume = 45.0 if args.auto_resume is None else args.auto_resume
        os.environ.setdefault("AMBER_ASSISTANT_PROVIDER", "demo")
    args.ui = args.ui or "dev"

    data = Path(args.dir).resolve()
    if data.exists() and any(data.iterdir()) and not args.fresh:
        raise SystemExit(f"{data} is not empty; pass --fresh to wipe it")
    wipe(data)
    wanted = [("amberd", args.amberd_port), ("demo-control", args.demo_port)] + ([("ui", args.ui_port)] if args.ui != "none" else [])
    for name, port in wanted:
        if not port_free(port):
            raise SystemExit(f"port {port} ({name}) is already in use")

    if args.live:
        os.environ["AMBER_E2E_LIVE"] = "1"  # the specialist launcher is hermetic unless it opts in
    else:
        for key in [k for k in os.environ if (k.startswith("AMBER_") and not k.startswith(("AMBER_ASSISTANT_", "AMBER_TRANSCRIPTION_", "AMBER_WHISPER_"))) or k == "ANTHROPIC_API_KEY"]:
            del os.environ[key]
    token = args.token or secrets.token_urlsafe(24)
    for sig in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))

    mode = "LIVE LLM" if args.live else "deterministic replay"
    say(f"data dir: {data}\nmode: {mode}{' + Amber script' if args.amber_script else ''}   token: {mask(token)}"
        f"   chat: {os.environ.get('AMBER_ASSISTANT_PROVIDER') or 'not configured'}")
    demo = Demo(None, args, token)
    with ExitStack() as cleanup:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.demo_port), make_handler(demo))
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cleanup.callback(server.server_close)
            cleanup.callback(server.shutdown)
            while True:
                with ExitStack() as world_stack:
                    boot(demo, data, token, world_stack)
                    if args.ui != "none" and not demo.ui_started:
                        ui_logs = data.parent / f"{data.name}-ui"  # outside the data dir, which a reset wipes
                        ui_logs.mkdir(exist_ok=True)
                        start_ui(args, token, demo.amberd_url, ui_logs, cleanup)
                        demo.ui_started = True
                    say("")
                    if args.ui != "none":
                        say(f"Tern web app:    http://{args.ui_host}:{args.ui_port}")
                    say(f"amberd:          {demo.amberd_url}   (REST {demo.amberd_url}/api/jobs)")
                    say(f"demo control:    http://127.0.0.1:{args.demo_port}/demo/status")
                    say(f"token:           {mask(token)}  (bearer; AMBER_TOKEN)")
                    if args.amber_script:
                        say("Amber script: send Amber's inputs from the Demo panel (or POST /demo/script/<step>).")
                    elif args.manual_rev_b:
                        say("Rev B is NOT injected: click 'Inject Rev B' in Demo controls (or POST /demo/inject-rev-b).")
                    if args.no_hold:
                        break
                    say("Ctrl+C to stop.")
                    while not demo.reset_requested.wait(1):
                        if (args.auto_resume and demo.crashed_at and not demo.amberd_up
                                and time.time() - demo.crashed_at > args.auto_resume):
                            say("auto-resume: restarting amberd after a crash")
                            demo.resume()
                    say("reset requested: tearing the world down")
                    demo.phase = "resetting"
                    with demo.lock:
                        demo.world = None
                # world_stack closed: every MCP server and amberd stopped
                demo.reset_requested.clear()
                demo.jobs.clear()
                demo.done.clear()
                demo.rev_b_injected, demo.crashes, demo.crashed_at = False, 0, None
                wipe(data)
        except KeyboardInterrupt:
            say("\nstopping...")
    free = {name: port_free(port) for name, port in wanted}
    say(f"teardown complete; ports free: {free}")
    return 0 if all(free.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
