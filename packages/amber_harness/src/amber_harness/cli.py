"""amber-worker: run a plan on a harness.db until quiescent (used by the real-SIGKILL chaos evals).

    amber-worker run --db var/h.db --mail-db var/mail.db --plan plan.json --client-request-id X --goal "..."

Re-running the same command after a crash IS the resume path: create is idempotent on
client_request_id, the plan is only submitted once, dead leases are reclaimed, and the ledger
reconciles before any re-send. Prints one JSON summary line to stdout.
"""
# lint: allow-print
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from amber_connectors_sdk.sandbox_mail import SandboxMail

from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore


async def _run(a: argparse.Namespace) -> dict:
    mail = SandboxMail(a.mail_db)
    engine = Engine(HarnessStore(a.db), handlers=BUILTIN_HANDLERS, connectors={"email": mail},
                    retry_base_seconds=0.05)
    try:
        boot = await engine.start()
        job_id, created = await engine.create_job(goal_text=a.goal, client_request_id=a.client_request_id,
                                                  goal_spec={"job_type": "generic", "objective": a.goal})
        plan = json.loads(open(a.plan).read())
        await engine.submit_plan(job_id, plan, if_absent=True)
        await engine.run_until_quiescent(timeout=a.timeout)
        st = await engine.job_state(job_id)
        return {"job_id": job_id, "created": created, "status": st["status"], "node_counts": st["node_counts"],
                "reclaimed": boot["reclaimed"]}
    finally:
        await engine.close()
        mail.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    p = argparse.ArgumentParser(prog="amber-worker")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--db", required=True)
    r.add_argument("--mail-db", required=True)
    r.add_argument("--plan", required=True)
    r.add_argument("--client-request-id", required=True)
    r.add_argument("--goal", default="Wave-1 chaos plan: send RFQs through the ledger")
    r.add_argument("--timeout", type=float, default=60.0)
    a = p.parse_args(argv)
    print(json.dumps(asyncio.run(_run(a))), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
