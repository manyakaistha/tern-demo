#!/usr/bin/env python
"""Seed a live amberd for Mission Control: the real Alpha flow (Job #1) and the late-submittals chase (Job #2).

    uv run --all-packages python scripts/seed_alpha.py --dir var/mission_control_seed [--token SECRET] [--finish]

It reuses the demo-world helpers (``scripts/world_procurement.py``, ``scripts/world_job2.py``): seven
real MCP server subprocesses plus amberd (which now also serves ``/api``), the rendered Alpha fixtures, real PDFs in the
blob store. Job #1 stops with the Rev B award ticket OPEN (the provisional Rev A ticket is SUPERSEDED, the old nonce
is STALE) so the UI can approve it live; ``--finish`` approves it. Specialist escalations (R-22: V-A's
arithmetic discrepancy, V-C's critical compliance findings) open before each award ticket; the driver's ``ticket()`` acknowledges
them as ``script:alpha-reviewer`` so the flow reaches the award ticket, and the actor shows as a script, never a person.
Job #2 runs to SUCCEEDED (5 emails in the ledger).
The script then prints the amberd URL and stays up until Ctrl+C.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import yaml
from amber_connectors_sdk.proc import kill_tree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from mcp import Client  # noqa: E402
from world_harness import ServerProc, call  # noqa: E402
from world_job2 import start_job as start_job2, submit_window  # noqa: E402
from world_procurement import (  # noqa: E402
    AMBERD, World, approve, receive, start_job, submit_context, ticket, until_state,
)


class FixedPortServerProc(ServerProc):
    """ServerProc on a caller-chosen port (so a crashed amberd can come back at the same URL)."""

    def __init__(self, module, tmp, args, env=None, *, port: int):
        super().__init__(module, tmp, args, env)
        self.port = port

    def start(self) -> None:
        self.log = open(self.tmp / f"{self.module}.log", "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", self.module, "serve", *self.args, "--port", str(self.port)],
            stdout=self.log, stderr=self.log, env={**os.environ, **self.env}, cwd=str(self.tmp))
        deadline = time.time() + float(os.environ.get("TERN_START_TIMEOUT", "40"))  # slow hosts (0.1 CPU) need more
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.module} exited:\n{(self.tmp / f'{self.module}.log').read_text()[-1500:]}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        kill_tree(self.proc)
        raise TimeoutError(f"{self.module} did not come up on {self.port}")


class SeedWorld(World):
    """World whose amberd config is a real copy (no symlinks: Windows needs privileges for those) and which serves /api."""

    def __init__(self, path, cleanup, token: str | None, *, amberd_port: int | None = None,
                 economics_dir: Path | None = None, extra_servers: bool = False):
        super().__init__(path, cleanup)
        self.token, self.amberd_port = token, amberd_port
        self.economics_dir = economics_dir or ROOT / "var/economics"
        self.extra_servers = extra_servers
        self.amberd_proc = None
        self.clock_file: Path | None = None  # set by the demo: amberd then runs on a FileClock

    def start_extra_servers(self):
        """Also run mcp-vault and mcp-vendor-intel so every server in config/servers.yaml that exists is up."""
        for server, args in (("mcp-vault", ["--blob-dir", str(self.blobs), "--db", str(self.path / "vault.db")]),
                             ("mcp-vendor-intel", ["--blob-dir", str(self.blobs), "--erp-db", str(self.erp)])):
            self.urls[server] = self.start(ServerProc(server.replace("-", "_"), self.path, args))

    def amberd_args(self):
        return ["--db", str(self.harness), "--blob-dir", str(self.blobs), "--config", str(self.path / "config"),
                "--economics-dir", str(self.economics_dir), "--retry-base-seconds", "0.02",
                *(["--clock-file", str(self.clock_file)] if self.clock_file else [])]

    def make_amberd(self):
        env = {"AMBER_TOKEN": self.token} if self.token else {}
        if self.amberd_port:
            return FixedPortServerProc("amberd.cli", self.path, self.amberd_args(), env=env, port=self.amberd_port)
        return ServerProc("amberd.cli", self.path, self.amberd_args(), env=env)

    def restart_amberd(self):
        """Start amberd again on the same db, blob dir and port (after a crash)."""
        self.amberd_proc = self.make_amberd()
        return self.start(self.amberd_proc)

    def start_amberd(self):
        config = self.path / "config"
        if config.exists():
            shutil.rmtree(config)
        (config / "templates").mkdir(parents=True)
        for f in (ROOT / "config/templates").iterdir():
            shutil.copy(f, config / "templates" / f.name)
        shutil.copy(ROOT / "config/pricing.yaml", config / "pricing.yaml")
        servers = yaml.safe_load((ROOT / "config/servers.yaml").read_text())
        for row in servers["servers"]:
            if row["server"] in self.urls:
                row.update(url=self.urls[row["server"]], enabled=True)
        (config / "servers.yaml").write_text(yaml.safe_dump(servers))
        return self.restart_amberd()


async def seed_job1(c, world: SeedWorld, *, finish: bool = False, manual_rev_b: bool = False) -> str:
    """Job #1: plan approval, RFQs, vendor responses. Stops before Rev B when ``manual_rev_b``; else Rev B lands
    and the award ticket is left open (approved when ``finish``)."""
    job = await start_job(c)
    await submit_context(c, job)
    await approve(c, await ticket(c, world, job, "Approve RFQs"))
    for vendor, name in (("V-A", "email_VA_quote.eml"), ("V-B", "email_VB_quote.eml"), ("V-C", "email_VC_quote.eml")):
        await receive(c, job, vendor, name)
    await receive(c, job, "V-X", "email_VX_unsolicited.eml")
    await receive(c, job, "V-D", "email_VD_nobid.eml", disposition="NO_BID")
    await ticket(c, world, job, "Approve V-C Rev A")
    if not manual_rev_b:
        await inject_rev_b(c, world, job, finish=finish)
    return job


async def inject_rev_b(c, world: SeedWorld, job: str, *, finish: bool = False):
    """Rev B vendor email (rendered fixture) through submit_external_event; waits for the Rev B award ticket."""
    result = await receive(c, job, "V-B", "email_VB_revB.eml", rev="B")
    updated = await ticket(c, world, job, "Approve V-B Rev B")
    if finish:
        await approve(c, updated)
        await until_state(c, job, lambda x: x["status"] == "SUCCEEDED", world=world)
    return result


async def seed_job2(c, world: SeedWorld) -> str:
    """Job #2: chase every submittal more than a week late (runs to SUCCEEDED, 5 emails in the ledger)."""
    created = await start_job2(c, request_id="mission-control-job2")
    job2 = created["job_id"]
    await submit_window(c, job2)
    await approve(c, await ticket(c, world, job2, "Approve 5 submittal follow-up"))
    await until_state(c, job2, lambda s: s["status"] == "SUCCEEDED", world=world)
    return job2


async def seed(world: SeedWorld, finish: bool) -> dict[str, str]:
    amberd = world.start_amberd()
    async with Client(amberd) as c:
        job1 = await seed_job1(c, world, finish=finish)
        job2 = await seed_job2(c, world)
    return {"job1": job1, "job2": job2, "amberd": amberd.removesuffix("/mcp")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT / "var/mission_control_seed"))
    ap.add_argument("--token", default=os.environ.get("AMBER_TOKEN"), help="require this bearer token (default: $AMBER_TOKEN or open)")
    ap.add_argument("--finish", action="store_true", help="also approve the Rev B award ticket")
    ap.add_argument("--no-hold", action="store_true", help="exit (stopping every server) right after seeding")
    a = ap.parse_args()
    path = Path(a.dir).resolve()  # servers run with cwd=<dir>: relative paths would resolve inside it
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    with ExitStack() as cleanup:
        world = SeedWorld(path, cleanup, a.token)
        world.start_specialists()
        info = asyncio.run(seed(world, a.finish))
        print(json.dumps(info, indent=2), flush=True)
        print(f"VITE_AMBERD_URL={info['amberd']}", flush=True)
        if not a.no_hold:
            print("amberd is up; Ctrl+C to stop.", flush=True)
            try:
                asyncio.run(asyncio.sleep(10**9))
            except KeyboardInterrupt:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
