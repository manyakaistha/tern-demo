#!/usr/bin/env python
"""Read-only preflight for the Amber release gate: is this host worth running the gate on?

    uv run python .claude/skills/verify-amber/scripts/doctor.py            # human report, exit 1 on any FAIL
    uv run python .claude/skills/verify-amber/scripts/doctor.py --gate     # WARN also fails (use before the release gate)
    uv run python .claude/skills/verify-amber/scripts/doctor.py --json     # machine-readable

Checks: CPU load (contention makes the V-C OCR node time out), tesseract on PATH, uv, node, stray
pytest/amberd/MCP-server processes started by someone else, and the working-tree state.
Standard library only; never kills or writes anything (cleanup is a separate, explicit step).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

WIN = sys.platform == "win32"
TESSERACT_DIRS = [r"C:\Program Files\Tesseract-OCR"]
CPU_FAIL_PCT = 50.0  # sustained CPU above this on an idle gate host means someone else is working
CPU_WARN_PCT = 25.0
# command-line fragments that identify gate-relevant processes
STRAY_PATTERNS = re.compile(r"pytest|amberd|amber_harness|\bmcp[_-][a-z_-]+|report_economics|verify\.sh|codegen\.py", re.I)


# only interpreter/launcher executables count (the desktop app's own paths also contain these words)
STRAY_NAMES = re.compile(r"(python|pythonw|uv|uvx|pytest|amberd|bash|sh)(\.exe)?$|^mcp[-_]", re.I)


def run(cmd: list[str], timeout: float = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, f"{type(e).__name__}: {e}"


def ps(script: str) -> tuple[int, str]:
    exe = shutil.which("powershell") or "powershell"
    return run([exe, "-NoProfile", "-NonInteractive", "-Command", script], timeout=60)


def check_load() -> dict:
    ncpu = os.cpu_count() or 1
    if WIN:
        samples = []
        for _ in range(3):
            rc, out = ps("(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average")
            if rc == 0 and out.replace(".", "", 1).isdigit():
                samples.append(float(out))
        if not samples:
            return {"name": "load", "status": "WARN", "detail": "could not read Win32_Processor.LoadPercentage"}
        pct = max(samples)
        detail = f"CPU {pct:.0f}% (samples {samples}) on {ncpu} logical CPUs"
    else:
        load1, load5, _ = os.getloadavg()
        pct = 100.0 * load1 / ncpu
        detail = f"load1={load1:.2f} load5={load5:.2f} on {ncpu} CPUs ({pct:.0f}% of capacity)"
    status = "FAIL" if pct >= CPU_FAIL_PCT else "WARN" if pct >= CPU_WARN_PCT else "OK"
    if status != "OK":
        detail += "; host is busy, the V-C OCR node will time out. Wait for idle, do not run the gate"
    return {"name": "load", "status": status, "detail": detail, "cpu_pct": round(pct, 1)}


def check_tesseract() -> dict:
    path = shutil.which("tesseract")
    if not path and WIN:
        for d in TESSERACT_DIRS:
            if os.path.exists(os.path.join(d, "tesseract.exe")):
                return {"name": "tesseract", "status": "FAIL",
                        "detail": f'installed in {d} but NOT on PATH. PowerShell: $env:Path += ";{d}"'}
    if not path:
        return {"name": "tesseract", "status": "FAIL", "detail": "tesseract not on PATH: OCR tests fail or skip"}
    rc, out = run([path, "--version"])
    return {"name": "tesseract", "status": "OK" if rc == 0 else "FAIL",
            "detail": f"{path}: {out.splitlines()[0] if out else rc}"}


def check_tool(name: str, args: list[str], required: bool) -> dict:
    path = shutil.which(name)
    if not path:
        return {"name": name, "status": "FAIL" if required else "WARN", "detail": f"{name} not on PATH"}
    rc, out = run([path, *args])
    return {"name": name, "status": "OK" if rc == 0 else "FAIL", "detail": f"{out.splitlines()[0] if out else rc}"}


def list_processes() -> list[dict]:
    """Every process as {pid, ppid, name, cmd}. Windows: CIM; POSIX: ps."""
    procs = []
    if WIN:
        rc, out = ps("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress")
        if rc != 0 or not out:
            return []
        data = json.loads(out)
        for d in data if isinstance(data, list) else [data]:
            procs.append({"pid": d["ProcessId"], "ppid": d["ParentProcessId"], "name": d["Name"] or "",
                          "cmd": d["CommandLine"] or ""})
    else:
        rc, out = run(["ps", "-eo", "pid=,ppid=,args="])
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit():
                procs.append({"pid": int(parts[0]), "ppid": int(parts[1]), "name": parts[2].split()[0], "cmd": parts[2]})
    return procs


def check_strays() -> dict:
    procs = list_processes()
    if not procs:
        return {"name": "strays", "status": "WARN", "detail": "could not list processes"}
    by_pid = {p["pid"]: p for p in procs}
    mine, pid = set(), os.getpid()
    while pid in by_pid and pid not in mine:  # this doctor and its ancestors (shell, uv launcher, the agent)
        mine.add(pid)
        pid = by_pid[pid]["ppid"]
    hits = [p for p in procs if p["pid"] not in mine and "doctor.py" not in p["cmd"]
            and STRAY_NAMES.match(p["name"]) and STRAY_PATTERNS.search(p["cmd"])
            and not re.search(r"powershell|Get-CimInstance|Select-String", p["cmd"], re.I)]
    n_pytest = sum(1 for p in hits if re.search(r"pytest", p["cmd"]))
    n_amberd = sum(1 for p in hits if re.search(r"amberd", p["cmd"]))
    sample = [f"pid {p['pid']}: {p['cmd'][:110]}" for p in hits[:8]]
    if not hits:
        return {"name": "strays", "status": "OK", "count": 0,
                "detail": "no other pytest/amberd/mcp-server/report_economics processes"}
    return {"name": "strays", "status": "FAIL", "count": len(hits), "pytest": n_pytest, "amberd": n_amberd,
            "detail": f"{len(hits)} other gate-relevant process(es) ({n_pytest} pytest, {n_amberd} amberd): "
                      "another run is active or an orphan survived. Identify the owner before touching them",
            "processes": sample}


def check_tree() -> dict:
    rc, out = run(["git", "status", "--porcelain"])
    if rc != 0:
        return {"name": "git", "status": "WARN", "detail": f"git status failed: {out}"}
    _, head = run(["git", "rev-parse", "--short", "HEAD"])
    _, branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if out:
        lines = out.splitlines()
        return {"name": "git", "status": "WARN", "paths": lines[:10],
                "detail": f"{branch}@{head}: working tree DIRTY ({len(lines)} paths); a green gate would not describe a commit"}
    return {"name": "git", "status": "OK", "detail": f"{branch}@{head}: clean"}


def check_eol() -> dict:
    """Line-ending drift is invisible to `git status`: a checkout made before .gitattributes, with
    core.autocrlf=true, keeps CRLF working copies that git still calls clean. The committed fixture
    PDFs then differ from HEAD and T-04 / specialist / connector tests fail for no code reason."""
    rc, out = run(["git", "ls-files", "--eol"])
    if rc != 0:
        return {"name": "eol", "status": "WARN", "detail": f"git ls-files --eol failed: {out}"}
    drift = []
    for line in out.splitlines():
        meta, _, path = line.partition("\t")  # the attr column may contain spaces; the path follows a tab
        cols = meta.split()
        if path and len(cols) >= 2 and cols[1] != "w/" and cols[0][2:] != cols[1][2:]:
            drift.append(path)
    if drift:
        return {"name": "eol", "status": "FAIL", "paths": drift[:10],
                "detail": f"{len(drift)} tracked file(s) differ from the index only by line endings. With a clean "
                          "tree, re-materialize: git ls-files -z | xargs -0 rm -f && git checkout HEAD -- ."}
    return {"name": "eol", "status": "OK", "detail": "working-tree line endings match the index"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gate", action="store_true", help="treat WARN as FAIL (use before the release gate)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    checks = [check_load(), check_tesseract(), check_tool("uv", ["--version"], True),
              check_tool("node", ["--version"], False), check_strays(), check_tree(), check_eol()]
    bad = {"FAIL", "WARN"} if a.gate else {"FAIL"}
    failed = [c["name"] for c in checks if c["status"] in bad]
    if a.json:
        print(json.dumps({"ok": not failed, "failed": failed, "checks": checks}, indent=2))
    else:
        for c in checks:
            print(f"[{c['status']:<4}] {c['name']:<9} {c['detail']}")
            for line in c.get("processes", []) + c.get("paths", []):
                print(f"         {line}")
        print("DOCTOR: " + ("OK, host is worth driving" if not failed else "NOT OK -> " + ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
