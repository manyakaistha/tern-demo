"""Fault-injection tests for amberd readiness and liveness probes against real processes."""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import yaml
from amber_specialist_common.testing import ServerProc as SpecialistProc

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_production_profile import clean_env, cli, httpx, wait_http  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class _PortPool:
    def __init__(self, start: int = 19500, end: int = 19599) -> None:
        self._next = start
        self._end = end

    def acquire(self) -> int:
        while self._next <= self._end:
            candidate = self._next
            self._next += 1
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", candidate))
                except OSError:
                    continue
                return candidate
        raise RuntimeError("no free ports in 19500-19599")


_PORTS = _PortPool()


def _setup_installation(tmp_path: Path, *, with_specialist: bool = True):
    base_env = clean_env()
    ui_port = _PORTS.acquire()
    ui_origin = f"http://127.0.0.1:{ui_port}"
    state = tmp_path / "state"
    init = cli(
        [
            "bootstrap",
            "--state-dir", str(state),
            "--tenant-name", "Readiness tenant",
            "--project-name", "Readiness project",
            "--admin-subject", "ops@example.invalid",
            "--public-url", ui_origin,
        ],
        base_env,
    )
    assert init.returncode == 0, init.stderr
    meta = json.loads(init.stdout)
    secret = Path(meta["credential_file"]).read_text().strip()
    env = base_env | {
        line.split("=", 1)[0]: json.loads(line.split("=", 1)[1])
        for line in Path(meta["environment_file"]).read_text().splitlines()
    }
    env["AMBER_HEALTH_PROBE_SECONDS"] = "0.2"
    config = tmp_path / "config"
    shutil.copytree(ROOT / "config", config)
    doc = None
    if with_specialist:
        doc = SpecialistProc("mcp_doc_parser", tmp_path)
        doc.port = _PORTS.acquire()
        doc.url = f"http://127.0.0.1:{doc.port}/mcp"
        doc.start()
        cfg = yaml.safe_load((config / "servers.yaml").read_text())
        row = next(s for s in cfg["servers"] if s["server"] == "mcp-doc-parser")
        row.update(enabled=True, url=doc.url, failure_threshold=1, breaker_seconds=1)
        (config / "servers.yaml").write_text(yaml.safe_dump(cfg))
    (state / "harness").mkdir(mode=0o700, exist_ok=True)
    options = ["--db", str(state / "harness" / "harness.db"), "--blob-dir", str(state / "blobs"), "--config", str(config)]
    return state, env, options, {"Authorization": f"Bearer {secret}"}, doc


@contextmanager
def _run_amberd(tmp_path: Path, options: list[str], env: dict[str, str], *, name: str = "daemon"):
    daemon_port = _PORTS.acquire()
    origin = f"http://127.0.0.1:{daemon_port}"
    log = (tmp_path / f"{name}.log").open("w+")
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "amberd.cli", "serve",
            *options, "--port", str(daemon_port),
            "--economics-dir", str(tmp_path / "state" / "economics"),
        ],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=log,
    )
    try:
        wait_http(origin, proc)
        yield origin, proc
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        rc = proc.wait(30)
        log.flush()
        log.seek(0)
        shutdown_log = log.read()
        log.close()
        assert rc == 0, shutdown_log
        assert "amberd shutdown complete" in shutdown_log
        assert "Traceback (most recent call last)" not in shutdown_log


def _wait_ready_state(origin: str, headers: dict[str, str], *, expect_code: int, failing_check: str | None = None,
                      timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    expected_status = "ready" if expect_code == 200 else "not_ready"
    last_ready = None
    last_ops = None
    while time.monotonic() < deadline:
        ready = httpx.get(origin + "/health/ready", timeout=5)
        ops = httpx.get(origin + "/api/operations", headers=headers, timeout=5)
        last_ready = (ready.status_code, ready.text)
        last_ops = (ops.status_code, ops.text)
        if ready.status_code == expect_code and ops.status_code == expect_code:
            ready_body = ready.json()
            ops_body = ops.json()
            if ready_body.get("status") == expected_status and ops_body.get("status") == expected_status:
                checks = ops_body.get("checks", {})
                if failing_check is None and all(checks.values()):
                    return ops_body
                if failing_check is not None and checks.get(failing_check) is False:
                    return ops_body
        time.sleep(0.1)
    raise AssertionError(
        f"readiness did not reach {expect_code} (failing_check={failing_check}); "
        f"last_ready={last_ready}, last_ops={last_ops}"
    )


def _assert_live(origin: str) -> None:
    live = httpx.get(origin + "/health/live", timeout=5)
    assert live.status_code == 200 and live.json() == {"status": "live"}


def test_readiness_scheduler_stall_fault(tmp_path: Path) -> None:
    state, prod_env, options, headers, doc = _setup_installation(tmp_path, with_specialist=True)
    stall_file = tmp_path / "scheduler.stall"
    try:
        refused_port = _PORTS.acquire()
        refused = cli(
            ["serve", *options, "--port", str(refused_port)],
            prod_env | {"AMBER_SCHEDULER_STALL_FILE": str(stall_file)},
        )
        assert refused.returncode == 2 and "PRODUCTION_CONFIG" in refused.stderr
        assert "AMBER_SCHEDULER_STALL_FILE" in refused.stderr

        test_env = prod_env | {
            "AMBER_ENV": "test",
            "AMBER_SCHEDULER_STALL_FILE": str(stall_file),
            "AMBER_SCHEDULER_STALL_SECONDS": "0.3",
        }
        with _run_amberd(tmp_path, options, test_env, name="scheduler-stall") as (origin, _):
            healthy = _wait_ready_state(origin, headers, expect_code=200)
            assert healthy["checks"]["scheduler"] is True
            _assert_live(origin)

            stall_file.write_text("stalled\n", encoding="utf-8")
            try:
                degraded = _wait_ready_state(origin, headers, expect_code=503, failing_check="scheduler")
                assert degraded["checks"] == {
                    "scheduler": False,
                    "database": True,
                    "disk": True,
                    "required_services": True,
                }
                _assert_live(origin)
            finally:
                if stall_file.exists():
                    stall_file.unlink()

            recovered = _wait_ready_state(origin, headers, expect_code=200)
            assert all(recovered["checks"].values())
            _assert_live(origin)
    finally:
        if doc is not None:
            doc.stop()


def test_readiness_storage_failure_fault(tmp_path: Path) -> None:
    state, prod_env, options, headers, doc = _setup_installation(tmp_path, with_specialist=True)
    harness_dir = state / "harness"
    db_path = harness_dir / "harness.db"
    lock_script = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "c.execute('BEGIN EXCLUSIVE')\n"
        "print('LOCKED', flush=True)\n"
        "sys.stdin.readline()\n"
        "c.execute('ROLLBACK')\n"
        "c.close()\n"
    )
    try:
        with _run_amberd(tmp_path, options, prod_env, name="storage-failure") as (origin, _):
            healthy = _wait_ready_state(origin, headers, expect_code=200)
            assert healthy["checks"]["database"] is True
            _assert_live(origin)

            # 1. Exclusive SQLite lock held by an external process.
            locker = subprocess.Popen(
                [sys.executable, "-c", lock_script, str(db_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert locker.stdout is not None and locker.stdout.readline().strip() == "LOCKED"
                degraded = _wait_ready_state(origin, headers, expect_code=503, failing_check="database")
                assert degraded["checks"] == {
                    "scheduler": True,
                    "database": False,
                    "disk": True,
                    "required_services": True,
                }
                _assert_live(origin)
            finally:
                if locker.stdin is not None:
                    locker.stdin.write("release\n")
                    locker.stdin.flush()
                    locker.stdin.close()
                assert locker.wait(10) == 0

            recovered = _wait_ready_state(origin, headers, expect_code=200)
            assert all(recovered["checks"].values())
            _assert_live(origin)

            # 2. Read-only harness state directory via chmod 0500, then restored to 0700.
            if os.name != "nt" and os.geteuid() != 0:
                os.chmod(harness_dir, 0o500)
                try:
                    degraded = _wait_ready_state(origin, headers, expect_code=503, failing_check="database")
                    assert degraded["checks"] == {
                        "scheduler": True,
                        "database": False,
                        "disk": True,
                        "required_services": True,
                    }
                    _assert_live(origin)
                finally:
                    os.chmod(harness_dir, 0o700)

                recovered = _wait_ready_state(origin, headers, expect_code=200)
                assert all(recovered["checks"].values())
                _assert_live(origin)
    finally:
        if doc is not None:
            doc.stop()


def test_readiness_low_free_space_fault(tmp_path: Path) -> None:
    state, prod_env, options, headers, doc = _setup_installation(tmp_path, with_specialist=True)
    try:
        free_mb = shutil.disk_usage(state).free // (1024 * 1024)
        impossible_mb = free_mb + 102_400  # 100 GiB above current free space; disk is never filled
        low_space_env = prod_env | {"AMBER_MIN_FREE_DISK_MB": str(impossible_mb)}

        with _run_amberd(tmp_path, options, low_space_env, name="low-disk-fault") as (origin, _):
            _assert_live(origin)
            degraded = _wait_ready_state(origin, headers, expect_code=503, failing_check="disk")
            assert degraded["checks"] == {
                "scheduler": True,
                "database": True,
                "disk": False,
                "required_services": True,
            }
            assert degraded["storage_free_bytes"] < degraded["minimum_free_bytes"]
            _assert_live(origin)

        with _run_amberd(tmp_path, options, prod_env, name="low-disk-recovered") as (origin, _):
            recovered = _wait_ready_state(origin, headers, expect_code=200)
            assert all(recovered["checks"].values())
            assert recovered["storage_free_bytes"] >= recovered["minimum_free_bytes"]
            _assert_live(origin)
    finally:
        if doc is not None:
            doc.stop()
