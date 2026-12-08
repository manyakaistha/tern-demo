"""Demo-world helpers (started servers, amberd calls, the Alpha fixtures), taken from the main repo's
test_job2_late_submittals_e2e.py without its tests. The hosted demo imports these; it does not run pytest."""
from __future__ import annotations

import json
import sys
from contextlib import ExitStack
from pathlib import Path

import yaml
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from world_harness import ROOT, link_or_copy, ServerProc, call, rows  # noqa: E402
from world_procurement import AMBERD, World, approve, artifact, ticket, until_state  # noqa: E402


AS_OF = "2027-03-01"
GOAL = {"job_type": "chase_late_submittals", "objective": "Chase every submittal more than a week late",
        "package_id": "SWG-480V-DC02", "spec_section": "26 23 00"}
# Seeded log: 40 rows; 9 open and >7 days late across 5 next-action parties (boundary decoys excluded).
EXPECTED_COUNTS = {"ARCHITECT": 2, "ENGINEER": 1, "GC": 2, "OWNER": 1, "V-A": 3}
EXPECTED_PARTIES = sorted(EXPECTED_COUNTS)  # T-15: exactly 5 emails, one per party with something overdue
SUBMITTAL_DDL_FIELDS = "submittal_id,due_date,status,ball_in_court,responsible_vendor_id,title"


class Job2World(World):
    def start_servers(self):
        for server, args in (("mcp-erp", ["--blob-dir", str(self.blobs), "--db", str(self.erp)]),
                             ("mcp-schedule", ["--blob-dir", str(self.blobs), "--db", str(self.path / "schedule.db")]),
                             ("mcp-email", ["--blob-dir", str(self.blobs), "--db", str(self.mail),
                                            "--erp-db", str(self.erp)])):
            self.urls[server] = self.start(ServerProc(server.replace("-", "_"), self.path, args))

    def start_amberd(self, env=None):
        config = self.path / "config"
        if not config.exists():
            config.mkdir()
            link_or_copy(config / "templates", ROOT / "config/templates")
            link_or_copy(config / "pricing.yaml", ROOT / "config/pricing.yaml")
            servers = yaml.safe_load((ROOT / "config/servers.yaml").read_text())
            for row in servers["servers"]:
                if row["server"] in self.urls:
                    row.update(url=self.urls[row["server"]], enabled=True)
            (config / "servers.yaml").write_text(yaml.safe_dump(servers))
        self.amberd = ServerProc("amberd.cli", self.path, [
            "--db", str(self.harness), "--blob-dir", str(self.blobs), "--config", str(config),
            "--retry-base-seconds", "0.02"], env=env)
        return self.start(self.amberd)


async def start_job(c, *, request_id, overrides=GOAL):
    return (await call(c, AMBERD, "create_procurement_job", {
        "goal_text": "Chase every submittal more than a week late", "client_request_id": request_id,
        "goal_overrides": overrides}))["result"]


async def submit_window(c, job, *, as_of=AS_OF, days=7):
    body = json.dumps({"as_of_date": as_of, "overdue_days": days}).encode()
    return (await call(c, AMBERD, "submit_external_event", {
        "job_id": job, "event_kind": "document_uploaded", "dedupe_key": f"window:{as_of}:{days}",
        "payload": {"kind": "submittal_context",
                    "artifacts": [artifact("submittal_context", body, "SOURCE_EMAIL", "application/json")]}}))["result"]


def mail_rows(world):
    return rows(world.mail, "SELECT direction,to_addrs,subject,body_text,idempotency_key FROM mail_messages ORDER BY rowid")


def log_snapshot(world):
    return rows(world.erp, f"SELECT {SUBMITTAL_DDL_FIELDS},last_activity_at FROM submittals ORDER BY submittal_id")


