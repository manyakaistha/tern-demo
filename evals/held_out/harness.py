"""Held-out suite harness (E7 feature 46): replay-fixture writer, freeze manifest, and the owner-only live run.

  python evals/held_out/harness.py --write     (re)write replay/<key>.json for every scenario (hand-authored answers)
  python evals/held_out/harness.py --freeze    pin sha256 of scenarios.py + every replay file in MANIFEST.json
  python evals/held_out/harness.py --check     fail if anything differs from the manifest (also asserted in CI)
  python evals/held_out/harness.py --live      OWNER ONLY, LIVE LLM: run every scenario's goal through the real planner,
                                               record cost to var/held_out_live.json (never run by tests or CI)

Frozen means: CI replays exactly these goals against exactly these model answers. Changing a scenario or an answer to make
a run pass is a manifest mismatch and fails ``test_held_out_suite_is_frozen``.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # so ``held_out`` imports when run as a script

from held_out import scenarios  # noqa: E402
from held_out.support import REPLAY_DIR, SERVERS, Identity  # noqa: E402

MANIFEST = HERE / "MANIFEST.json"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def catalog_for(profile: str, identity: Identity | None = None):
    from amber_harness.planner.capabilities import CapabilityCatalog
    return CapabilityCatalog(SERVERS, gate=identity.gate("auditor") if profile == "auditor" and identity else None)


def request_for(name: str, identity: Identity | None = None):
    from amber_harness.planner.adaptive import build_request
    goal, spec, profile, evidence, _ = scenarios.SCENARIOS[name]
    return build_request(goal, spec, catalog_for(profile, identity or (Identity() if profile == "auditor" else None)), evidence)


def key_for(name: str, identity: Identity | None = None) -> str:
    from amber_specialist_common.llm import MODEL, request_key
    return request_key(MODEL, *request_for(name, identity))


def write_replay() -> dict[str, str]:
    from amber_specialist_common.llm import MODEL, ReplayCache
    cache, ident, keys = ReplayCache(REPLAY_DIR), Identity(), {}
    for name, (*_, answer) in scenarios.SCENARIOS.items():
        k = key_for(name, ident)
        cache.put(k, {"key": k, "model": MODEL, "response": answer, "scenario": name, "usage": {},
                      "source": "hand-authored in replay format; not a live model recording"})
        keys[name] = k
    return keys


def stage_frozen_replay(destination: Path) -> Path:
    """Re-key the unchanged, pinned answers for the current prompt in a disposable directory.

    Prompt evolution must not require re-freezing or rewriting held-out answers. These remain hand-authored
    answers, never recordings of the current prompt or evidence of live model quality.
    """
    from amber_specialist_common.llm import MODEL, ReplayCache
    if problems := frozen_problems():
        raise ValueError(problems)
    cache, ident = ReplayCache(destination), Identity()
    for source in sorted(REPLAY_DIR.glob("*.json")):
        record = json.loads(source.read_text())
        key = key_for(record["scenario"], ident)
        cache.put(key, {**record, "key": key, "model": MODEL,
                        "source": "unchanged frozen hand-authored answer re-keyed for current prompt"})
    return destination


def manifest_now() -> dict[str, Any]:
    return {"scenarios": _digest(HERE / "scenarios.py"),
            "replay": {p.name: _digest(p) for p in sorted(REPLAY_DIR.glob("*.json"))}}


def frozen_problems() -> list[str]:
    """Differences between the working tree and MANIFEST.json (empty = frozen and unchanged)."""
    if not MANIFEST.is_file():
        return ["MANIFEST.json is missing: the suite has not been frozen"]
    want, now = json.loads(MANIFEST.read_text()), manifest_now()
    out = []
    if want["scenarios"] != now["scenarios"]:
        out.append("scenarios.py changed since the freeze")
    for name in sorted(set(want["replay"]) | set(now["replay"])):
        if want["replay"].get(name) != now["replay"].get(name):
            out.append(f"replay/{name} " + ("added" if name not in want["replay"] else "removed" if name not in now["replay"]
                                              else "changed") + " since the freeze")
    return out


async def run_live() -> dict[str, Any]:  # pragma: no cover - owner gate, needs a real key
    """OWNER GATE: ask the live model for each held-out goal, validate with the real deterministic pipeline, record outcome
    and token usage. Run with AMBER_LLM_PROVIDERS=anthropic and a key; writes var/held_out_live.json."""
    from amber_harness.llm import structured_llm_from_env
    from amber_harness.planner.adaptive import plan_adaptive

    router, ident, out = structured_llm_from_env(), Identity(), {}
    for name, (goal, spec, profile, evidence, _) in scenarios.SCENARIOS.items():
        r = await plan_adaptive(goal, spec, router, catalog=catalog_for(profile, ident),
                                gate=ident.gate("auditor" if profile == "auditor" else "pm"), available_servers=SERVERS,
                                evidence_text=evidence)
        u = r.usage[0] if r.usage else None
        out[name] = {"outcome": r.outcome, "errors": r.errors[:4],
                     "usage": None if u is None else {"calls": u.calls, "input_tokens": u.input_tokens,
                                                      "output_tokens": u.output_tokens, "models": u.models}}
    dest = HERE.parents[1] / "var" / "held_out_live.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, indent=1, sort_keys=True))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    for f in ("write", "freeze", "check", "live"):
        g.add_argument(f"--{f}", action="store_true")
    a = ap.parse_args()
    if a.write:
        sys.stderr.write(json.dumps(write_replay(), indent=1) + "\n")
    elif a.freeze:
        MANIFEST.write_text(json.dumps(manifest_now(), indent=1, sort_keys=True) + "\n")
    elif a.check:
        problems = frozen_problems()
        sys.stderr.write("\n".join(problems or ["frozen: OK"]) + "\n")
        return 1 if problems else 0
    else:
        sys.stderr.write(json.dumps(asyncio.run(run_live()), indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
