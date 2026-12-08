"""Production deployment preflight invariants; no live services or model providers are used."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.runtime import (  # noqa: E402
    ConfigurationError,
    DEFAULT_REQUIRED,
    INTERNAL,
    load_secret_env,
    read_server_config,
    validate_prerequisites,
)


def config(path: Path, *, local_erp: bool = False, disabled: str | None = None) -> None:
    rows = []
    for name in DEFAULT_REQUIRED:
        local = name in INTERNAL or local_erp and name == "mcp-erp"
        port = 18711 + list(INTERNAL).index(name) if name in INTERNAL else 8722
        rows.append({"server": name, "kind": "specialist" if name in INTERNAL else "connector",
                     "enabled": name != disabled,
                     "url": f"http://127.0.0.1:{port}/mcp" if local
                     else f"https://{name}.customer.example.org/mcp"})
    path.write_text(yaml.safe_dump({"servers": rows}), encoding="utf-8")


def test_preflight_rewrites_stateless_specialists_and_keeps_external_connectors(tmp_path: Path) -> None:
    path = tmp_path / "servers.yaml"
    config(path)
    rows = read_server_config(path, {"AMBER_REQUIRED_SERVERS": ",".join(DEFAULT_REQUIRED)})
    by_name = {row["server"]: row for row in rows}
    assert by_name["mcp-doc-parser"]["url"] == "http://127.0.0.1:18711/mcp"
    assert by_name["mcp-erp"]["url"] == "https://mcp-erp.customer.example.org/mcp"
    assert set(by_name) == set(DEFAULT_REQUIRED)


def test_preflight_refuses_fixture_or_loopback_connector(tmp_path: Path) -> None:
    path = tmp_path / "servers.yaml"
    config(path, local_erp=True)
    with pytest.raises(ConfigurationError, match="local/synthetic endpoint"):
        read_server_config(path, {"AMBER_REQUIRED_SERVERS": ",".join(DEFAULT_REQUIRED)})


def test_preflight_requires_every_required_server_enabled(tmp_path: Path) -> None:
    path = tmp_path / "servers.yaml"
    config(path, disabled="mcp-schedule")
    with pytest.raises(ConfigurationError, match="must be present and enabled"):
        read_server_config(path, {"AMBER_REQUIRED_SERVERS": ",".join(DEFAULT_REQUIRED)})


def test_production_prerequisites_fail_closed_without_identity_and_tls(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    env = {"AMBER_ENV": "production", "AMBER_IDENTITY_DB": str(state / "identity.db"),
           "AMBER_PUBLIC_URL": "https://amber.example.org", "AMBER_RATE_LIMIT_PER_MINUTE": "120",
           "AMBER_MIN_FREE_DISK_MB": "128", "AMBER_VAULT_KEYS": "primary:ZmFrZQ=="}
    problems = validate_prerequisites(env, state)
    assert any("identity database does not exist" in problem for problem in problems)
    assert any("state directory" in problem for problem in problems) is False
    env["AMBER_PUBLIC_URL"] = "http://amber.example.org"
    assert any("http only for a loopback host" in problem for problem in validate_prerequisites(env, state))


def test_no_argument_is_preflight_only_and_never_starts_processes(tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("AMBER_")}
    env["AMBER_STATE_DIR"] = str(tmp_path / "not-created")
    proc = subprocess.run([sys.executable, str(ROOT / "deploy/runtime.py")], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0
    result = json.loads(proc.stdout)
    assert result["mode"] == "PREFLIGHT_ONLY"
    assert result["ready"] is False
    assert "starts_services" not in result or result["starts_services"] is False


def test_deploy_check_emits_machine_readable_refusal(tmp_path: Path) -> None:
    path = tmp_path / "servers.yaml"
    config(path, disabled="mcp-erp")
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/deploy_check.py"), "--config", str(path)], cwd=ROOT,
                          capture_output=True, text=True, timeout=10)
    assert proc.returncode == 2
    result = json.loads(proc.stdout)
    assert result["ok"] is False
    assert "mcp-erp" in result["error"]


def test_secret_environment_is_parsed_as_json_data_not_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "must-not-exist"
    key = "AMBER_TEST_DATA_ONLY"
    monkeypatch.delenv(key, raising=False)
    secret_file = tmp_path / "secrets.env"
    secret_file.write_text(f'{key}={json.dumps(f"$(touch {marker})")}\n', encoding="utf-8")
    load_secret_env(secret_file)
    assert os.environ[key] == f"$(touch {marker})"
    assert marker.exists() is False


def test_secret_environment_rejects_unquoted_values(tmp_path: Path) -> None:
    secret_file = tmp_path / "secrets.env"
    secret_file.write_text("AMBER_VALUE=plain-text\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not a JSON string"):
        load_secret_env(secret_file)


@pytest.mark.parametrize("status,ready", [(404, True), (405, True), (503, False)])
def test_startup_wait_treats_any_non_5xx_reply_as_serving(status: int, ready: bool) -> None:
    """MCP servers mount only `/mcp`, so the supervisor's probe of `/` gets 404. That must count as up (a real
    container never became ready when HTTPError 404 was treated as unreachable); a 5xx must not."""
    import http.server
    import threading

    from deploy.runtime import _wait_http

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        if ready:
            _wait_http(url, child, timeout_s=5)
        else:
            with pytest.raises(TimeoutError):
                _wait_http(url, child, timeout_s=1.5)
    finally:
        child.terminate()
        child.wait(10)
        server.shutdown()
