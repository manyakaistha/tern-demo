"""T-12 through amberd and standalone specialists over Streamable HTTP."""
from __future__ import annotations

import asyncio
import base64
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
import yaml
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wave2_procurement_e2e import (  # noqa: E402
    AMBERD, GT, World, approve, call, receive, rows, start_job, submit_context, ticket, until_state,
)
from test_connectors_harness import ServerProc  # noqa: E402
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE, hard_kill  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


class OutageWorld(World):
    def start(self, proc):
        if proc.module == "mcp_bid_leveler":
            self.leveler = proc
        if proc.module == "amberd.cli":
            config = self.path / "config" / "servers.yaml"
            body = yaml.safe_load(config.read_text())
            specialist = next(row for row in body["servers"] if row["server"] == "mcp-bid-leveler")
            specialist.update(failure_threshold=1, breaker_seconds=3)
            config.write_text(yaml.safe_dump(body))
        return super().start(proc)



async def test_t12_specialist_outage_parks_then_restarts_without_duplicate_effects(tmp_path):
    with ExitStack() as cleanup:
        world = OutageWorld(tmp_path, cleanup)
        world.start_specialists()
        endpoint = world.start_amberd()
        async with Client(endpoint) as client:
            caps = (await call(client, AMBERD, "list_capabilities", {}))["result"]["servers"]
            assert next(row["healthy"] for row in caps if row["server"] == "mcp-bid-leveler")
            job = await start_job(client, request_id="t12-outage")
            await submit_context(client, job)
            await approve(client, await ticket(client, world, job, "Approve RFQs"))
            await until_state(client, job, lambda s: s["node_counts"].get("WAITING", 0) >= 4, world=world)
            assert rows(world.mail, "SELECT COUNT(*) FROM mail_messages") == [(4,)]

            hard_kill(world.leveler.proc.pid)
            assert world.leveler.proc.wait(10) == HARD_KILL_RETURNCODE
            world.leveler.log.close()
            for vendor, name in (
                ("V-A", "email_VA_quote.eml"),
                ("V-B", "email_VB_quote.eml"),
                ("V-C", "email_VC_quote.eml"),
            ):
                await receive(client, job, vendor, name)
            await receive(client, job, "V-D", "email_VD_nobid.eml", disposition="NO_BID")
            unavailable = await ticket(client, world, job, "Specialist unavailable: mcp-bid-leveler")
            assert unavailable["severity"] == "HIGH"
            assert rows(world.harness,
                        "SELECT n.status FROM dag_nodes n JOIN hitl_requests h USING (job_id, node_id)"
                        " WHERE h.hitl_id=?", unavailable["hitl_id"]) == [("WAITING",)]
            caps = (await call(client, AMBERD, "list_capabilities", {}))["result"]["servers"]
            assert not next(row["healthy"] for row in caps if row["server"] == "mcp-bid-leveler")
            assert not rows(world.erp, "SELECT status FROM purchase_orders")

            state = await until_state(
                client, job, lambda st: len([
                    t for t in st["open_hitl"] if t["title"].startswith("Specialist unavailable: mcp-bid-leveler")
                ]) == 3, world=world)
            world.leveler.start()
            assert rows(world.harness, "SELECT status FROM hitl_requests WHERE hitl_id=?",
                        unavailable["hitl_id"]) == [("OPEN",)]
            # The restart keeps the same URL. Allow the first half-open call.
            await asyncio.sleep(3)
            for blocker in state["open_hitl"]:
                await approve(client, blocker)
            award = await ticket(client, world, job, "Approve V-C Rev A")
            await approve(client, award)
            await until_state(client, job, lambda s: s["status"] == "SUCCEEDED", world=world)
            assert rows(world.mail, "SELECT COUNT(*) FROM mail_messages") == [(4,)]
            assert rows(world.erp, "SELECT vendor_id,amount_usd,status FROM purchase_orders") == [
                ("V-C", GT["provisional_recommendation_before_rev_b"]["leveled_total_usd"], "DRAFT"),
            ]
            caps = (await call(client, AMBERD, "list_capabilities", {}))["result"]["servers"]
            assert next(row["healthy"] for row in caps if row["server"] == "mcp-bid-leveler")


async def test_external_event_resolves_vault_refs_from_shared_store(tmp_path):
    with ExitStack() as cleanup:
        world = World(tmp_path, cleanup)
        vault = ServerProc("mcp_vault", tmp_path, ["--db", str(tmp_path / "vault.db"), "--blob-dir", str(world.blobs)])
        world.urls["mcp-vault"] = world.start(vault)
        endpoint = world.start_amberd()
        async with Client(vault.url) as connector, Client(endpoint) as client:
            uploaded = (await call(connector, "mcp-vault", "vault_put", {
                "content_b64": base64.b64encode(b"synthetic evidence").decode(),
                "mime_type": "application/pdf", "logical_name": "specification",
            }))["result"]["artifact_id"]
            job = (await call(client, AMBERD, "create_procurement_job", {
                "goal_text": "Investigate an uploaded document", "client_request_id": "t12-vault",
            }))["result"]["job_id"]
            args = {
                "job_id": job, "event_kind": "document_uploaded", "dedupe_key": "t12-vault:upload",
                "payload": {}, "artifact_refs": [uploaded],
            }
            result = (await call(client, AMBERD, "submit_external_event", args))["result"]
            assert result["accepted"] and not result["duplicate"]
            assert (await call(client, AMBERD, "submit_external_event", args))["result"]["duplicate"]
            assert rows(world.harness, "SELECT artifact_id,logical_name,kind FROM artifacts WHERE job_id=?", job) == [
                (uploaded, "specification", "SOURCE_PDF"),
            ]
