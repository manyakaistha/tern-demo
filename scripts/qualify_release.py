#!/usr/bin/env python3
"""Run the local release gates sequentially and retain commands, logs, and outcomes.

No live providers are called. The fresh-environment verification command is mandatory.
An image build/run is a separate gate: add --image IMAGE once the deployment image exists.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path, help="New evidence directory")
    p.add_argument("--image", help="Built image to smoke-test after code and connected scenario gates")
    p.add_argument("--require-browser", action="store_true", help="Fail the browser gate rather than skip missing tooling")
    a = p.parse_args()
    out = a.out.resolve()
    if out.exists() and any(out.iterdir()):
        p.error("--out must be new or empty")
    out.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AMBER_", "VITE_"))
           and k not in {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GROQ_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY"}}
    env["AMBER_REQUIRE_BROWSER"] = "1" if a.require_browser else "0"
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    diff = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=ROOT, capture_output=True, check=True).stdout
    files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "--",
                            "apps", "packages", "servers", "scripts", "config", "deploy", "evals", "tests", ".github",
                            "Dockerfile", ".dockerignore", "pyproject.toml", "uv.lock"],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    manifest = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                for name in sorted(set(files)) if (ROOT / name).is_file()}
    (out / "source-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    report = {"created_at": datetime.now(UTC).isoformat(), "head": sha,
              "tracked_diff_sha256": hashlib.sha256(diff).hexdigest(),
              "source_manifest_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
              "scope": "local non-live release qualification; external provider acceptance is separate",
              "browser_required": a.require_browser, "gates": [], "status": "RUNNING"}
    commands = [
        ("fresh_workspace_gate", ["bash", "scripts/verify.sh", "-q"]),
        ("frontend_build", ["npm", "run", "build"], ROOT / "apps/mission_control"),
        ("connected_resilience", ["uv", "run", "--all-packages", "python", "scripts/reliability_demo.py", "--dir", str(out / "resilience")]),
    ]
    if a.image:
        commands.extend([
            ("image_user", ["docker", "run", "--rm", "--entrypoint", "id", a.image, "-u"]),
            ("image_unconfigured_refusal", ["docker", "run", "--rm", a.image]),
            # Configured container through its own ingress: bootstrap, readiness, auth denial, scoped session, upload,
            # browser sign-in, graceful shutdown. Startup bugs hide from the two smoke checks above.
            ("image_configured_ingress", ["uv", "run", "--all-packages", "python", "scripts/verify_container.py",
                                          "--image", a.image, "--out", str(out / "container")]),
        ])
    def save() -> None:
        (out / "qualification.json").write_text(json.dumps(report, indent=2) + "\n")
    save()
    for item in commands:
        name, command = item[:2]
        cwd = item[2] if len(item) == 3 else ROOT
        print(f"Running {name}; log: {out / (name + '.log')}", flush=True)
        with (out / (name + ".log")).open("w") as log:
            try:
                run = subprocess.run(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=3600, check=False)
                code = run.returncode
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.write(f"Runner failed: {type(exc).__name__}\n")
                code = None
        expected = 78 if name == "image_unconfigured_refusal" else 0
        ok = code == expected
        if name == "image_user" and ok:
            ok = (out / (name + ".log")).read_text().strip() == "10001"
        report["gates"].append({"name": name, "command": command, "cwd": str(cwd), "exit_code": code,
                                "expected_exit_code": expected, "verdict": "VERIFIED" if ok else "NOT VERIFIED",
                                "log": str(out / (name + ".log"))})
        if not ok:
            report["status"] = "NOT VERIFIED"
            save()
            print(json.dumps({"status": report["status"], "failed_gate": name, "report": str(out / "qualification.json")}))
            return 1
        save()
    report["status"] = "VERIFIED"
    report["image_scope"] = ("nonroot, fail-closed refusal and configured-ingress acceptance with synthetic input" if a.image
                             else "NOT VERIFIED: no image supplied")
    save()
    print(json.dumps({"status": report["status"], "report": str(out / "qualification.json")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
