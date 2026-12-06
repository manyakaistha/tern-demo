"""Shared harness for the Wave 2 / brief 3 subprocess e2e tests (no tests here).

A REAL ``mcp.Client`` over Streamable HTTP against a SUBPROCESS of each connector server: ephemeral free port (never the
fixed 87xx ports), every DB and the blob dir under pytest ``tmp_path``, advertised schemas == the contract defs, and EVERY
response validated with ``validate_boundary`` and ``unexpected_nulls == []``.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from amber_harness.mcp_pool import OPTIONAL_TOOLS
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill, kill_tree, terminate_tree
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

ROOT = Path(__file__).resolve().parents[1]


def link_or_copy(link: Path, target: Path) -> None:
    """Symlink where permitted; Windows without the symlink privilege gets a copy (read-only config)."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        if target.is_dir():
            shutil.copytree(target, link)
        else:
            shutil.copyfile(target, link)
KEY = [hashlib.sha256(f"amber-test-key-{i}".encode()).hexdigest() for i in range(40)]  # real ledger keys are sha256 hex


class ServerProc:
    """One ``python -m <module> serve`` subprocess on an ephemeral port (retries if the probed port is stolen)."""

    def __init__(self, module: str, tmp: Path, args: list[str], env: dict[str, str] | None = None):
        self.module, self.tmp, self.args, self.env = module, tmp, args, env or {}
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.log = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> None:
        for _attempt in range(4):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]
            self.log = open(self.tmp / f"{self.module}.log", "ab")
            self.proc = subprocess.Popen(
                [sys.executable, "-m", self.module, "serve", *self.args, "--port", str(self.port)],
                stdout=self.log, stderr=self.log, env={**os.environ, **self.env}, cwd=str(self.tmp))
            deadline = time.time() + 25
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    break  # died (port stolen?) -> retry on a new port
                try:
                    socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                    time.sleep(0.15)  # the answer must come from OUR process, not one that stole the probed port
                    if self.proc.poll() is None:
                        return
                    break
                except OSError:
                    time.sleep(0.1)
            if self.proc.poll() is None:
                kill_tree(self.proc)
            tail = (self.tmp / f"{self.module}.log").read_text()[-1500:]
            if "address already in use" not in tail.lower() and self.proc.poll() is None:
                raise TimeoutError(f"{self.module} did not come up:\n{tail}")
        raise RuntimeError(f"{self.module} failed to start:\n{(self.tmp / f'{self.module}.log').read_text()[-2000:]}")

    def kill9(self) -> None:
        assert self.proc is not None
        hard_kill(self.proc.pid)
        assert self.proc.wait(10) == HARD_KILL_RETURNCODE

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            terminate_tree(self.proc)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(self.proc)
        if self.log:
            self.log.close()


async def call(c: Client, server: str, tool: str, args: dict[str, Any], *, error: str | None = None) -> dict[str, Any]:
    r = await c.call_tool(tool, args, read_timeout_seconds=30)
    sc = r.structured_content
    assert sc is not None, (tool, r.content)
    validate_boundary(server, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    assert json.loads(r.content[0].text) == sc
    assert r.is_error == (sc["status"] == "ERROR")
    if error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == error, sc
    else:
        assert sc["status"] != "ERROR", sc
    return sc


async def assert_contract_schemas(c: Client, server: str) -> None:
    tools = {t.name: t for t in (await c.list_tools()).tools}
    want = set(registry()[server])  # flag-gated optional tools (mcp_pool.OPTIONAL_TOOLS) may be absent
    assert want - OPTIONAL_TOOLS.get(server, frozenset()) <= set(tools) <= want, (server, sorted(tools))
    for name, t in tools.items():
        assert t.input_schema == contract_input_schema(server, name), (server, name)
        assert t.output_schema == contract_output_schema(server, name), (server, name)
        assert t.output_schema["properties"]["result"] == {"$ref": f"#/$defs/{name}_out"}


def rows(db: Path, sql: str, *a: Any) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


