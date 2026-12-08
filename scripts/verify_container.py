#!/usr/bin/env python
"""Exercise a disposable, minimal production container with synthetic input only.

Does not qualify customer connectors or a complete procurement workflow. The output directory
must be new and remains on disk; only the precisely identified container is stopped/removed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]


def run(args, *, timeout=90, check=True):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=check)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def http(url, *, headers=None, data=None, method=None, timeout=15):
    req = request.Request(url, headers=headers or {}, data=data, method=method)
    try:
        res = request.urlopen(req, timeout=timeout)
    except error.HTTPError as exc:
        res = exc
    with res:
        return res.status, res.read(), dict(res.headers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True, help="new output directory")
    args = parser.parse_args()
    out = Path(args.out).resolve()
    if out.exists():
        parser.error("--out must not exist")
    out.mkdir(mode=0o700, parents=True)
    state, secrets = out / "state", out / "secrets"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host_port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{host_port}"
    image = run(["docker", "image", "inspect", args.image, "--format", "{{.Id}} {{.Config.User}}"]).stdout.strip()
    result = {"status": "FAILED", "image": image, "scope": "minimal staging profile; synthetic input; no customer connector or workflow qualified", "checks": []}
    cid = None
    token = ""
    vault = ""
    browser = None
    host_uid, host_gid = os.getuid(), os.getgid()
    owned_files = []
    service_env = secrets / "service.env"
    server_cfg = secrets / "servers.yaml"

    def check(name, value):
        require(value, name)
        result["checks"].append(name)
        print(name, flush=True)

    def chown(identity):
        run(["docker", "run", "--rm", "--user", "0:0", "--entrypoint", "chown",
             "--mount", f"type=bind,src={state},dst=/state",
             "--mount", f"type=bind,src={service_env},dst=/env",
             "--mount", f"type=bind,src={server_cfg},dst=/servers",
             args.image, "-R", identity, "/state", "/env", "/servers"], timeout=60)

    try:
        require(image.split()[-1] == "10001:10001", "image default user is not 10001:10001")
        clean = {k: v for k, v in os.environ.items() if not k.startswith("AMBER_")}
        boot = run([sys.executable, "-m", "amberd.cli", "bootstrap", "--state-dir", str(state),
                    "--secrets-dir", str(secrets), "--tenant-name", "Staging", "--project-name", "Synthetic project",
                    "--admin-subject", "operator@example.invalid", "--public-url", url], check=False)
        require(boot.returncode == 0, "bootstrap failed: " + boot.stderr[-500:])
        meta = json.loads(boot.stdout)
        key_file = Path(meta["credential_file"])
        token = key_file.read_text().strip()
        check("bootstrap created private separate credentials", bool(token) and token not in boot.stdout + boot.stderr)
        env_map = {line.split("=", 1)[0]: json.loads(line.split("=", 1)[1])
                   for line in Path(meta["environment_file"]).read_text().splitlines()}
        vault = env_map["AMBER_VAULT_KEYS"]
        env_map["AMBER_IDENTITY_DB"] = "/data/amber/identity.db"
        service_env.write_text("".join(f"{k}={json.dumps(v)}\n" for k, v in env_map.items()))
        os.chmod(service_env, 0o600)
        server_cfg.write_text('servers:\n  - {server: mcp-doc-parser, kind: specialist, enabled: true, url: "http://127.0.0.1:18711/mcp"}\n')
        os.chmod(server_cfg, 0o600)
        owned_files = [service_env, server_cfg]
        chown("10001:10001")
        name = "amber-verify-" + uuid.uuid4().hex[:12]
        docker_cmd = ["docker", "run", "-d", "--name", name, "--read-only", "--security-opt", "no-new-privileges:true",
                      "--cap-drop", "ALL", "--pids-limit", "256", "-p", f"127.0.0.1:{host_port}:8080",
                      "--tmpfs", "/tmp:size=128m,mode=1777", "--tmpfs", "/run/amber:size=8m,uid=10001,gid=10001,mode=0700",
                      "--tmpfs", "/var/cache/nginx:size=16m,uid=10001,gid=10001,mode=0700",
                      "--tmpfs", "/var/lib/nginx:size=8m,uid=10001,gid=10001,mode=0700",
                      "--tmpfs", "/var/log/nginx:size=8m,uid=10001,gid=10001,mode=0700",
                      "--mount", f"type=bind,src={state},dst=/data/amber",
                      "--mount", f"type=bind,src={service_env},dst=/run/secrets/amber.env,readonly",
                      "--mount", f"type=bind,src={server_cfg},dst=/run/secrets/servers.yaml,readonly",
                      "-e", "AMBER_ENV=production", "-e", "AMBER_STATE_DIR=/data/amber",
                      "-e", "AMBER_SECRETS_FILE=/run/secrets/amber.env", "-e", "AMBER_DEPLOY_SERVERS_FILE=/run/secrets/servers.yaml",
                      "-e", "AMBER_REQUIRED_SERVERS=mcp-doc-parser", "-e", "AMBER_DEPLOY_EDGE_PORT=8080", args.image]
        cid = run(docker_cmd).stdout.strip()
        check("container started as configured default uid", bool(cid) and run(["docker", "inspect", "--format", "{{.Config.User}}", cid]).stdout.strip() == "10001:10001")
        deadline = time.monotonic() + 120
        while True:
            try:
                code, _, _ = http(url + "/health/ready", timeout=3)
                if code == 200:
                    break
            except (OSError, error.URLError):
                pass
            check_state = run(["docker", "inspect", "--format", "{{.State.Running}}", cid]).stdout.strip()
            require(check_state == "true" and time.monotonic() < deadline, "container failed to become ready")
            time.sleep(.5)
        check("production readiness is healthy", True)
        check("unauthenticated jobs denied", http(url + "/api/jobs")[0] == 401)
        headers = {"Authorization": f"Bearer {token}", "X-Amber-Project": meta["project_id"]}
        status, body, _ = http(url + "/api/session", headers=headers)
        session = json.loads(body)
        check("authenticated session has expected project and tenant", status == 200 and session.get("tenant_id") == meta["tenant_id"]
              and any(p["project_id"] == meta["project_id"] for p in session.get("projects", [])))
        payload = json.dumps({"goal_text": "Review synthetic construction document", "client_request_id": "container-" + uuid.uuid4().hex,
                              "max_usd": 0.05, "dry_run": True}).encode()
        status, body, _ = http(url + "/api/jobs", headers={**headers, "Content-Type": "application/json"}, data=payload)
        created = json.loads(body)
        job = (created.get("result") or {}).get("job_id")
        check("scoped dry-run intake job created with minimum budget and no model credentials", status == 200 and bool(job))
        content = (b"Synthetic construction document for acceptance.\n" * 46000)[:2_000_000]
        boundary = "amber-" + uuid.uuid4().hex
        data = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.txt"\r\n'
                'Content-Type: text/plain\r\n\r\n').encode() + content + f"\r\n--{boundary}--\r\n".encode()
        status, body, _ = http(url + f"/api/jobs/{job}/attachments", headers={**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"}, data=data, timeout=60)
        check("proxy accepts and persists over-one-megabyte synthetic attachment", status == 201)
        attachment = json.loads(body)
        digest = hashlib.sha256(content).hexdigest()
        check("attachment metadata matches input", attachment.get("sha256") == digest and attachment.get("bytes") == len(content))
        status, downloaded, _ = http(url + attachment["blob_url"], headers=headers, timeout=30)
        check("uploaded evidence is readable by project", status == 200 and hashlib.sha256(downloaded).hexdigest() == digest)
        status, body, _ = http(url + "/api/operations", headers=headers)
        operations = json.loads(body)
        check("authenticated operations report readiness", status == 200 and operations.get("status") == "ready")
        browser = run([sys.executable, str(ROOT / "scripts/verify_session.py"), "--url", url,
                       "--credential-file", str(key_file), "--out", str(out / "browser-proof.json")], timeout=180, check=False)
        check("built UI session flow verified in Chromium", browser.returncode == 0 and json.loads((out / "browser-proof.json").read_text())["status"] == "PASSED")
        result.update(job_id=job, tenant_id=meta["tenant_id"], project_id=meta["project_id"],
                      attachment={"sha256": digest, "bytes": len(content), "artifact_id": attachment["artifact_id"]}, operations=operations)
        result["status"] = "PASSED"
    except Exception as exc:
        result["error"] = str(exc).replace(token, "[redacted]") if token else str(exc)
    finally:
        if cid:
            stop = run(["docker", "stop", "--time", "30", cid], timeout=45, check=False)
            logs = run(["docker", "logs", cid], timeout=15, check=False)
            log = (logs.stdout + logs.stderr).replace(token, "[redacted]").replace(vault, "[redacted]")
            (out / "container.log").write_text(log)
            inspect = run(["docker", "inspect", "--format", "{{.State.ExitCode}} {{.State.Running}}", cid], check=False)
            result["shutdown"] = {"docker_stop_exit": stop.returncode, "state": inspect.stdout.strip(),
                                  "daemon_shutdown_logged": "amberd shutdown complete" in log}
            if stop.returncode != 0 or inspect.stdout.strip() != "0 false" or not result["shutdown"]["daemon_shutdown_logged"]:
                result["status"] = "FAILED"
                result["shutdown_error"] = "container failed graceful shutdown"
            removed = run(["docker", "rm", cid], timeout=20, check=False)
            if removed.returncode:
                result["status"] = "FAILED"
                result["cleanup_error"] = "unable to remove stopped container"
        if owned_files:
            try:
                chown(f"{host_uid}:{host_gid}")
            except Exception:
                result["status"] = "FAILED"
                result["cleanup_error"] = "unable to restore ownership of test files"
        (out / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"status": result["status"], "output": str(out), "error": result.get("error"), "shutdown": result.get("shutdown")}))
    return 0 if result["status"] == "PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
