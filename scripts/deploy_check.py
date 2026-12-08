#!/usr/bin/env python3
"""Read-only deployment configuration check; does not start a service or access model APIs."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.runtime import ConfigurationError, INTERNAL, read_server_config, required_servers  # noqa: E402
from deploy.runtime import load_secret_env  # noqa: E402


def check(config: Path, *, runtime: bool = False) -> tuple[int, dict]:
    try:
        entries = read_server_config(config, dict(os.environ))
        summary = {"enabled_servers": [row["server"] for row in entries],
                   "internal_specialists": sorted(INTERNAL.keys() & {row["server"] for row in entries}),
                   "external_connectors": sorted({row["server"] for row in entries} - set(INTERNAL)),
                   "required_servers": sorted(required_servers(dict(os.environ))),
                   "starts_services": False}
    except ConfigurationError as exc:
        return 2, {"ok": False, "error": str(exc), "starts_services": False}
    if runtime:
        proc = subprocess.run([sys.executable, str(ROOT / "deploy/runtime.py"), "check"], cwd=ROOT,
                              text=True, capture_output=True)
        if proc.returncode != 0:
            return proc.returncode, {"ok": False, "runtime_preflight": proc.stdout.strip(),
                                     "stderr": proc.stderr[-2000:], "starts_services": False}
        try:
            preflight = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return 2, {"ok": False, "error": "runtime preflight did not return JSON", "starts_services": False}
        if not preflight.get("ready"):
            return 2, {"ok": False, "runtime_preflight": preflight, "starts_services": False}
        state = Path(os.environ["AMBER_STATE_DIR"]).resolve()
        with tempfile.TemporaryDirectory(prefix="amber-deploy-check-") as temp:
            bundle = Path(temp)
            shutil.copyfile(config, bundle / "servers.yaml")
            shutil.copyfile(ROOT / "config/pricing.yaml", bundle / "pricing.yaml")
            shutil.copyfile(ROOT / "config/policy.yaml", bundle / "policy.yaml")
            shutil.copytree(ROOT / "config/templates", bundle / "templates")
            app_check = subprocess.run(["amberd", "check", "--config", str(bundle),
                                        "--db", str(state / "harness.db"), "--blob-dir", str(state / "blobs"),
                                        "--mail-db", str(state / "mail.db")], cwd=ROOT, text=True, capture_output=True)
            if app_check.returncode != 0:
                return 2, {"ok": False, "amberd_check": app_check.stdout.strip(), "stderr": app_check.stderr[-2000:],
                           "starts_services": False}
            try:
                summary["amberd_check"] = json.loads(app_check.stdout)
            except json.JSONDecodeError:
                return 2, {"ok": False, "error": "amberd check did not return JSON", "starts_services": False}
        summary["runtime_preflight"] = preflight
    return 0, {"ok": True, **summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(os.environ.get("AMBER_DEPLOY_SERVERS_FILE", "deploy/servers.production.yaml.example")))
    parser.add_argument("--runtime", action="store_true", help="also check production environment and mounted state; still read-only")
    args = parser.parse_args(argv)
    if args.runtime and os.environ.get("AMBER_SECRETS_FILE"):
        try:
            load_secret_env(Path(os.environ["AMBER_SECRETS_FILE"]))
        except (ConfigurationError, OSError) as exc:
            print(json.dumps({"ok": False, "error": str(exc), "starts_services": False}, indent=2))
            return 2
    code, result = check(args.config, runtime=args.runtime)
    print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
