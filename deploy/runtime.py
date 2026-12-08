"""Production-only process supervisor for the single-owner SQLite deployment.

Default invocation is preflight (`check`) and starts no services. `serve` requires a mounted
servers.yaml plus the production identity prerequisites. Stateful customer connectors are NEVER
started here: their local `serve` commands seed synthetic fixtures on empty databases.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
STATE_DEFAULT = Path(os.environ.get("AMBER_STATE_DIR", "/data/amber"))
PORTS = {
    "mcp-doc-parser": 18711,
    "mcp-bid-leveler": 18712,
    "mcp-spec-compliance": 18713,
    "mcp-schedule-risk": 18714,
}
INTERNAL = {
    "mcp-doc-parser": ["-m", "mcp_doc_parser", "--host", "127.0.0.1", "--port", str(PORTS["mcp-doc-parser"]), "--blob-dir"],
    "mcp-bid-leveler": ["-m", "mcp_bid_leveler", "--host", "127.0.0.1", "--port", str(PORTS["mcp-bid-leveler"])],
    "mcp-spec-compliance": ["-m", "mcp_spec_compliance", "--host", "127.0.0.1", "--port", str(PORTS["mcp-spec-compliance"])],
    "mcp-schedule-risk": ["-m", "mcp_schedule_risk", "serve", "--host", "127.0.0.1", "--port", str(PORTS["mcp-schedule-risk"]), "--blob-dir"],
}
DEFAULT_REQUIRED = ("mcp-doc-parser", "mcp-bid-leveler", "mcp-spec-compliance", "mcp-schedule-risk",
                    "mcp-email", "mcp-erp", "mcp-schedule")
REMOTE_CONNECTORS = frozenset({"mcp-email", "mcp-erp", "mcp-schedule", "mcp-vault", "mcp-vendor-intel", "mcp-notify"})
LOCAL_STATEFUL_FORBIDDEN = frozenset({"mcp-email", "mcp-erp", "mcp-schedule", "mcp-vault", "mcp-vendor-intel"})


class ConfigurationError(ValueError):
    pass


def required_servers(environ: dict[str, str]) -> set[str]:
    raw = environ.get("AMBER_REQUIRED_SERVERS", ",".join(DEFAULT_REQUIRED))
    names = {part.strip() for part in raw.split(",") if part.strip()}
    known = set(INTERNAL) | REMOTE_CONNECTORS
    if not names or names - known:
        raise ConfigurationError(f"AMBER_REQUIRED_SERVERS has unknown/empty entries: {sorted(names - known)}")
    return names


def load_secret_env(path: Path) -> None:
    """Load bootstrap's JSON-quoted KEY=value file as data, never as shell syntax."""
    if not path.is_file():
        raise ConfigurationError(f"secret environment file is not mounted: {path}")
    found: set[str] = set()
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, encoded = line.partition("=")
        if not sep or not name.replace("_", "").isalnum() or name[0].isdigit() or name in found:
            raise ConfigurationError(f"invalid or duplicate secret environment entry at line {line_no}")
        try:
            value = json.loads(encoded)
        except json.JSONDecodeError as exc:
            raise ConfigurationError(f"secret environment value at line {line_no} is not a JSON string") from exc
        if not isinstance(value, str):
            raise ConfigurationError(f"secret environment value at line {line_no} must be a JSON string")
        found.add(name)
        if name in os.environ and os.environ[name] != value:
            raise ConfigurationError(f"environment variable {name} conflicts with the mounted secret file")
        os.environ[name] = value


def read_server_config(path: Path, environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ConfigurationError(f"mounted connector configuration is missing: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot read connector configuration {path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("servers"), list):
        raise ConfigurationError("servers.yaml must contain a top-level servers list")
    entries: dict[str, dict[str, Any]] = {}
    for row in raw["servers"]:
        if not isinstance(row, dict) or not isinstance(row.get("server"), str):
            raise ConfigurationError("every server entry must have a server name")
        name = row["server"]
        if name in entries:
            raise ConfigurationError(f"duplicate server entry: {name}")
        entries[name] = row
    env = dict(os.environ if environ is None else environ)
    needed = required_servers(env)
    missing = sorted(needed - set(entries))
    disabled = sorted(n for n in needed if not entries[n].get("enabled"))
    if missing or disabled:
        raise ConfigurationError(f"required servers must be present and enabled; missing={missing}, disabled={disabled}")
    output = []
    for name, row in entries.items():
        if not row.get("enabled"):
            continue
        if name in INTERNAL:
            row = {**row, "url": f"http://127.0.0.1:{PORTS[name]}/mcp"}
        elif name in REMOTE_CONNECTORS:
            url = row.get("url")
            parsed = urlsplit(url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ConfigurationError(f"{name} must use an http(s) URL without embedded credentials")
            if ".sandbox.invalid" in url or "localhost" == parsed.hostname or parsed.hostname in {"127.0.0.1", "::1"}:
                raise ConfigurationError(f"{name} points at a local/synthetic endpoint; production connectors must be external")
        elif name in LOCAL_STATEFUL_FORBIDDEN:
            raise ConfigurationError(f"{name} local runtime is forbidden: it seeds or serves synthetic data; configure an external MCP URL")
        else:
            raise ConfigurationError(f"enabled server is not in the deploy allowlist: {name}")
        output.append(row)
    return output


def validate_prerequisites(environ: dict[str, str], state_dir: Path) -> list[str]:
    problems: list[str] = []
    if environ.get("AMBER_ENV") != "production":
        problems.append("AMBER_ENV=production is required for service startup")
    if environ.get("AMBER_TOKEN") or environ.get("AMBER_ALLOW_STATIC_TOKEN"):
        problems.append("static bearer-token mode is not accepted; configure production identity sessions")
    if environ.get("AMBER_EVAL_FIXTURES") or environ.get("AMBER_CLOCK_FILE") or environ.get("AMBER_FIXTURE"):
        problems.append("eval fixtures and injected clocks are forbidden in production")
    identity = environ.get("AMBER_IDENTITY_DB", "")
    if not identity:
        problems.append("AMBER_IDENTITY_DB is required; bootstrap identity before starting")
    elif Path(identity).resolve() != (state_dir / "identity.db").resolve():
        problems.append(f"AMBER_IDENTITY_DB must be {state_dir / 'identity.db'} so identity state is persisted")
    elif not Path(identity).is_file():
        problems.append(f"identity database does not exist: {identity}; run amberd bootstrap first")
    if not environ.get("AMBER_VAULT_KEYS"):
        problems.append("AMBER_VAULT_KEYS is required for the encrypted identity vault")
    public = environ.get("AMBER_PUBLIC_URL", "")
    parsed = urlsplit(public)
    if not parsed.hostname or parsed.scheme not in {"http", "https"}:
        problems.append("AMBER_PUBLIC_URL must be an http(s) origin")
    elif parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        problems.append("AMBER_PUBLIC_URL may use http only for a loopback host; use https behind TLS in production")
    if environ.get("AMBER_RATE_LIMIT_PER_MINUTE", "").isdigit() is False or int(environ.get("AMBER_RATE_LIMIT_PER_MINUTE", "0") or 0) < 1:
        problems.append("AMBER_RATE_LIMIT_PER_MINUTE must be a positive integer")
    if environ.get("AMBER_MIN_FREE_DISK_MB", "").isdigit() is False or int(environ.get("AMBER_MIN_FREE_DISK_MB", "0") or 0) < 1:
        problems.append("AMBER_MIN_FREE_DISK_MB must be a positive integer")
    if not state_dir.is_dir() or not os.access(state_dir, os.W_OK):
        problems.append(f"state directory must exist and be writable by uid 10001: {state_dir}")
    min_free = int(environ.get("AMBER_MIN_FREE_DISK_MB", "0") or 0)
    if state_dir.exists() and min_free > 0:
        free_mb = shutil.disk_usage(state_dir).free // (1024 * 1024)
        if free_mb < min_free:
            problems.append(f"state filesystem has {free_mb} MB free; production requires {min_free} MB")
    return problems


def prepare(environ: dict[str, str] | None = None) -> tuple[Path, list[dict[str, Any]]]:
    env = dict(os.environ if environ is None else environ)
    state = Path(env.get("AMBER_STATE_DIR", str(STATE_DEFAULT))).resolve()
    if not state.exists():
        raise ConfigurationError(f"state directory is not mounted/created: {state}")
    if problems := validate_prerequisites(env, state):
        raise ConfigurationError("production prerequisites are incomplete:\n- " + "\n- ".join(problems))
    config_path = Path(env.get("AMBER_DEPLOY_SERVERS_FILE", "/run/secrets/servers.yaml"))
    servers = read_server_config(config_path, env)
    return state, servers


def preflight() -> int:
    state = Path(os.environ.get("AMBER_STATE_DIR", str(STATE_DEFAULT))).resolve()
    problems = validate_prerequisites(dict(os.environ), state)
    config = Path(os.environ.get("AMBER_DEPLOY_SERVERS_FILE", "/run/secrets/servers.yaml"))
    try:
        read_server_config(config, dict(os.environ))
    except ConfigurationError as exc:
        problems.append(str(exc))
    if problems:
        print(json.dumps({"mode": "PREFLIGHT_ONLY", "ready": False, "problems": problems}, indent=2))
        return 0
    print(json.dumps({"mode": "PREFLIGHT_ONLY", "ready": True, "starts_services": False,
                      "note": "preflight passed; invoke serve to start the production stack"}, indent=2))
    return 0


def _wait_http(url: str, child: subprocess.Popen, timeout_s: float = 30,
               should_stop: Any = None) -> None:
    deadline = time.monotonic() + timeout_s
    last_error = "no response"
    while time.monotonic() < deadline:
        if should_stop is not None and should_stop():
            raise InterruptedError("startup interrupted by shutdown signal")
        if child.poll() is not None:
            raise RuntimeError(f"{child.args!r} exited during startup with {child.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status < 500:
                    return
        except urllib.error.HTTPError as exc:
            # An MCP server answers only on its mount path, so `/` returns 404. Any non-5xx reply proves it is serving.
            if exc.code < 500:
                return
            last_error = str(exc)
        except (OSError, urllib.error.URLError) as exc:
            last_error = str(exc)
        time.sleep(0.2)
    raise TimeoutError(f"service did not become ready at {url}: {last_error}")


def _spawn(argv: list[str], env: dict[str, str], name: str) -> subprocess.Popen:
    print(f"starting {name}", flush=True)
    return subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, start_new_session=True)


def _specialist_environment(name: str, state: Path) -> dict[str, str]:
    """Give OCR/analysis workers only runtime paths, never identity or connector secrets."""
    home = Path("/tmp/amber-specialists") / name
    home.mkdir(parents=True, exist_ok=True)
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    env.update({"HOME": str(home), "TMPDIR": str(home), "AMBER_BLOB_DIR": str(state / "blobs")})
    return env


def serve() -> int:
    try:
        state, servers = prepare()
    except ConfigurationError as exc:
        print(f"production startup refused: {exc}", file=sys.stderr)
        return 78
    (state / "blobs").mkdir(parents=True, exist_ok=True)
    (state / "economics").mkdir(parents=True, exist_ok=True)
    generated = Path("/run/amber/config")
    generated.mkdir(parents=True, exist_ok=True)
    (generated / "servers.yaml").write_text(yaml.safe_dump({"servers": servers}, sort_keys=False), encoding="utf-8")
    shutil.copy2(ROOT / "config" / "pricing.yaml", generated / "pricing.yaml")
    shutil.copy2(ROOT / "config" / "policy.yaml", generated / "policy.yaml")
    shutil.copytree(ROOT / "config" / "templates", generated / "templates", dirs_exist_ok=True)
    env = dict(os.environ)
    # Delegate SQLite, identity, URL, and production-flag checks to amberd's read-only preflight too.
    checked = subprocess.run(["amberd", "check", "--config", str(generated),
                              "--db", str(state / "harness.db"), "--blob-dir", str(state / "blobs"),
                              "--mail-db", str(state / "mail.db")], env=env, text=True, capture_output=True)
    if checked.returncode != 0:
        print("amberd check refused production startup:", file=sys.stderr)
        print(checked.stdout[-3000:], file=sys.stderr)
        print(checked.stderr[-3000:], file=sys.stderr)
        return 78
    env.update({"AMBER_BLOB_DIR": str(state / "blobs"), "AMBER_ERP_DB": str(state / "external-erp-snapshot.db"),
                "AMBER_SCHEDULE_DB": str(state / "external-schedule-snapshot.db")})
    children: list[tuple[str, subprocess.Popen]] = []
    stopping = False

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for name in INTERNAL:
            if name not in {row["server"] for row in servers}:
                continue
            args = [sys.executable, *INTERNAL[name]]
            if name in {"mcp-doc-parser", "mcp-schedule-risk"}:
                args.append(str(state / "blobs"))
            child = _spawn(args, _specialist_environment(name, state), name)
            children.append((name, child))
            _wait_http(f"http://127.0.0.1:{PORTS[name]}/", child, should_stop=lambda: stopping)

        args = ["amberd", "serve", "--db", str(state / "harness.db"), "--blob-dir", str(state / "blobs"),
                "--config", str(generated), "--host", "127.0.0.1", "--port", "8700",
                "--economics-dir", str(state / "economics"), "--mail-db", str(state / "mail.db")]
        amberd = _spawn(args, env, "amberd")
        children.append(("amberd", amberd))
        _wait_http("http://127.0.0.1:8700/health/ready", amberd, 90, should_stop=lambda: stopping)

        nginx = _spawn(["nginx", "-g", "daemon off;"], env, "mission-control-edge")
        children.append(("nginx", nginx))
        while not stopping:
            exited = [(name, p.returncode) for name, p in children if p.poll() is not None]
            if exited:
                print(f"required process exited: {exited}", file=sys.stderr)
                return 1
            time.sleep(0.5)
        return 0
    except InterruptedError:
        return 0
    except (OSError, RuntimeError, TimeoutError) as exc:
        print(f"production service failed: {exc}", file=sys.stderr)
        return 1
    finally:
        for name, proc in reversed(children):
            if proc.poll() is None:
                proc.send_signal(signal.SIGQUIT if name == "nginx" else signal.SIGTERM)
        deadline = time.monotonic() + 20
        for _name, proc in reversed(children):
            if proc.poll() is None:
                try:
                    proc.wait(max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(5)


def health() -> int:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8700/health/ready", timeout=8) as response:
            body = json.loads(response.read())
            if response.status == 200 and body.get("status") in {"ready", "ok", "live"}:
                return 0
    except (OSError, ValueError, urllib.error.URLError):
        pass
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "serve", "health"), nargs="?", default="check")
    args = parser.parse_args(argv)
    if args.mode != "health" and os.environ.get("AMBER_SECRETS_FILE"):
        try:
            load_secret_env(Path(os.environ["AMBER_SECRETS_FILE"]))
        except (ConfigurationError, OSError) as exc:
            if args.mode == "serve":
                print(f"production startup refused: {exc}", file=sys.stderr)
                return 78
            print(json.dumps({"mode": "PREFLIGHT_ONLY", "ready": False, "starts_services": False,
                              "problems": [str(exc)]}, indent=2))
            return 0
    return {"check": preflight, "serve": serve, "health": health}[args.mode]()


if __name__ == "__main__":
    raise SystemExit(main())
