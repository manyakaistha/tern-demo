#!/usr/bin/env python
"""Run neutral procurement disruption scenarios against a sandbox adapter."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import time
import traceback
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

import yaml

ROOT = Path(__file__).resolve().parents[1]


class Adapter(Protocol):
    async def start(self) -> None: ...
    async def inject_event(self, event: dict) -> None: ...
    async def advance_clock(self, days: float) -> None: ...
    async def approve(self, title: str, option: str | None = None) -> None: ...
    async def observe(self, *, until: dict | None = None) -> dict: ...


AdapterFactory = Callable[[Path], AbstractAsyncContextManager[Adapter]]


def passed(criterion: dict, value) -> bool:
    if "equals" in criterion:
        return value == criterion["equals"]
    if "contains" in criterion:
        return criterion["contains"] in value
    if "ticket_prefix" in criterion:
        return any(title.startswith(criterion["ticket_prefix"]) for title, _ in value)
    if "ticket_status" in criterion:
        prefix, status = criterion["ticket_status"]
        return any(title.startswith(prefix) and actual == status for title, actual in value)
    if "ledger_node" in criterion:
        return value.count([criterion["ledger_node"], "COMMITTED"]) == 1
    raise ValueError(f"No scoring rule for {criterion['description']!r}")


async def run_case(case: dict, path: Path, adapter_factory: AdapterFactory) -> dict:
    started = time.monotonic()
    result = {"scenario": case["id"], "result": "NOT SUPPORTED", "reason": case.get("unsupported", ""),
              "criteria": [{"criterion": c["description"], "observed": None, "pass": None} for c in case["criteria"]],
              "model_calls": 0, "tokens": 0}
    if not case.get("unsupported"):
        try:
            checkpoints = {}
            async with adapter_factory(path) as adapter:
                await adapter.start()
                for step in case["timeline"]:
                    match step["action"]:
                        case "event":
                            await adapter.inject_event(step)
                        case "advance":
                            await adapter.advance_clock(step["days"])
                        case "approve":
                            await adapter.approve(step["title"], step.get("option"))
                        case "wait_ticket" | "wait_reminder":
                            snapshot = await adapter.observe(until=step)
                            if "save" in step:
                                checkpoints[step["save"]] = snapshot
                        case _:
                            raise ValueError(f"Unknown timeline action: {step['action']}")
                observed = await adapter.observe()
            result.update(observations=observed, checkpoints=checkpoints)
            for criterion, scored in zip(case["criteria"], result["criteria"], strict=True):
                snapshot = checkpoints[criterion["at"]] if "at" in criterion else observed
                value = snapshot[criterion["field"]]
                scored.update(observed=value, **{"pass": passed(criterion, value)})
            failed = [c for c in result["criteria"] if not c["pass"]]
            reason = ". ".join(f"{c['criterion']} (observed {json.dumps(c['observed'])})" for c in failed)
            result.update(result="FAIL" if failed else "PASS", reason=reason or "All criteria met")
        except Exception as exc:
            (path / "error.log").write_text(traceback.format_exc())
            message = str(exc).splitlines()
            result.update(result="FAIL", reason=f"{type(exc).__name__}: {message[0]}" if message else type(exc).__name__)
    result["runtime_seconds"] = round(time.monotonic() - started, 3)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new or empty output directory")
    parser.add_argument("--scenario", action="append", help="scenario id; repeat to select multiple")
    args = parser.parse_args()
    path = args.output.resolve() if args.output else Path(tempfile.mkdtemp(prefix="amber-disruptions-"))
    if path.exists() and any(path.iterdir()):
        parser.error("output directory must be empty")
    path.mkdir(parents=True, exist_ok=True)
    for key in list(os.environ):
        if key.startswith("AMBER_") or key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            os.environ.pop(key)
    # The command selects the sandbox implementation. run_case only requires the protocol.
    from disruption_amber_adapter import amber_adapter

    cases = [yaml.safe_load(p.read_text()) for p in sorted((ROOT / "evals/disruptions/scenarios").glob("*.yaml"))]
    if args.scenario:
        missing = set(args.scenario) - {c["id"] for c in cases}
        if missing:
            parser.error(f"unknown scenarios: {sorted(missing)}")
        cases = [c for c in cases if c["id"] in args.scenario]
    started = time.monotonic()
    results = []
    for case in cases:
        case_dir = path / case["id"]
        case_dir.mkdir()
        result = asyncio.run(run_case(case, case_dir, amber_adapter))
        results.append(result)
        print(f"{result['scenario']}: {result['result']} — {result['reason']}", flush=True)
    report = {"mode": "Synthetic fixtures, deterministic extraction, scripted approvals, zero model calls and tokens.",
              "runtime_seconds": round(time.monotonic() - started, 3), "scenarios": results}
    (path / "scorecard.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = ["# Disruption suite", "", report["mode"], "", "| Scenario | Result | Reason | Runtime (s) |", "|---|---|---|---:|"]
    lines += [f"| {r['scenario']} | {r['result']} | {r['reason'].replace('|', '/')} | {r['runtime_seconds']:.3f} |" for r in results]
    lines += ["", f"Total runtime {report['runtime_seconds']:.3f} seconds.", "", "## Criterion observations", ""]
    for r in results:
        lines += [f"### {r['scenario']}", ""]
        lines += [f"- {c['criterion']} · {json.dumps(c['observed'])} ({c['pass']})" for c in r["criteria"]]
        lines.append("")
    (path / "scorecard.md").write_text("\n".join(lines))
    print(f"Scorecard: {path}")
    return 0 if all(r["result"] == "PASS" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
