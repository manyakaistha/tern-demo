"""The #25 days-scenario stack: the REAL ``procure_package`` template (quote waits, reminder gate, escalation, award
approval, PO draft, dispatch gate, receipts) over a sandbox stack: ``SandboxMail`` (mail.db), a sandbox ERP file
(erp.db, ``purchase_orders``) whose outage is a flag file, stub specialists, and a ``FileClock`` the driver advances.

Run as a worker process (so a test can ``kill -9`` it at a quiescent boundary and restart it on the same files):

    python r1_days_scenario.py --dir D [--actions actions.json] [--no-run] [--hold]

Every start is a resume: the job is created idempotently, the plan submitted once, dead leases reclaimed. It prints one
JSON line (``READY ...``) when quiescent; with ``--hold`` it then blocks until it is killed.
"""
# lint: allow-print
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.clock import FileClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import ApproveAward, DraftPurchaseOrder, VendorRfqEmail
from amber_harness.store import HarnessStore
from amber_harness.templates import compile_template, load_templates

ROOT = Path(__file__).resolve().parents[1]
VENDORS = ["V-A", "V-B"]
CLIENT_REQUEST_ID = "days-scenario-0001"
GOAL_SPEC = {"job_type": "procure_package", "objective": "Alpha 480V main switchgear package", "package_id": "PKG-480V-DC02",
             "spec_section": "26 23 00", "budget_cap_usd": 2_000_000, "vendor_pool": VENDORS}


class Endpoint:
    """Stands in for an McpEndpoint for ``_park_on_outage`` and the PO draft's pre-dispatch probe (only ``server``,
    ``breaker_open`` and ``check_health`` are read)."""

    def __init__(self, server: str, down_flag: Path | None = None) -> None:
        self.server, self._flag = server, down_flag

    @property
    def breaker_open(self) -> bool:
        return bool(self._flag and self._flag.exists())

    async def check_health(self) -> bool:
        return not self.breaker_open


class SandboxErp:
    """ledgered ERP stand-in with provider-side dedupe; an outage is the existence of ``<dir>/erp_down``."""

    name = "erp"

    def __init__(self, path: Path, down_flag: Path) -> None:
        self.path, self.flag = path, down_flag
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS purchase_orders(po_number TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE,"
                      " vendor_id TEXT, erp_item_id TEXT, budget_code TEXT, amount_usd INTEGER, status TEXT, terms TEXT,"
                      " created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))")

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str) -> dict[str, Any]:
        if self.flag.exists():
            raise ConnectorUnavailable("erp unavailable (injected outage)")
        po = f"PO-DC02-{idempotency_key[:6]}"
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT OR IGNORE INTO purchase_orders(po_number,idempotency_key,vendor_id,erp_item_id,budget_code,"
                      "amount_usd,status,terms) VALUES (?,?,?,?,?,?,?,?)",
                      (po, idempotency_key, args["vendor_id"], args["erp_item_id"], args["budget_code"], args["amount_usd"],
                       "DRAFT" if mode == "DRAFT" else "ISSUED", json.dumps(args["terms"], default=str)))
        return {"external_ref": po, "po_number": po}

    async def lookup(self, action: str, *, idempotency_key: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as c:
            r = c.execute("SELECT po_number FROM purchase_orders WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return {"external_ref": r[0], "po_number": r[0]} if r else None


class Stub:
    side_effecting = False
    version = "0.1.0"

    def __init__(self, node_type: str, fn: Any) -> None:
        self.node_type, self.fn = node_type, fn

    async def run(self, ctx: Any, params: dict[str, Any]) -> dict[str, Any]:
        return await self.fn(ctx, params)


async def _directory(ctx, params):
    return {"result": {"vendors": [{"vendor_id": v, "prequalified": True, "status": "ACTIVE", "rfq_email": f"bids@{v.lower()}.example",
                                    "db_ref": f"erp:{v}"} for v in VENDORS]}}


async def _need_date(ctx, params):
    return {"result": {"need_date": "2027-03-01"}}


_ARTIFACT_OF = {"spec": "specification", "allowances": "allowances"}


async def _digest(ctx, params):
    ins = await ctx.inputs()
    if ctx.node_id in _ARTIFACT_OF:
        return {"artifact": (await ctx.read_artifact(_ARTIFACT_OF[ctx.node_id])).artifact_id}
    return {"result": {"prices": {k: v["price"] for k, v in sorted(ins.items()) if k.startswith("quote:")}}}


async def _context(ctx, params):
    await ctx.inputs()
    return json.loads((await ctx.read_artifact("procurement_context")).data)


PARSE_LOG = "parse_log.jsonl"


async def _quote(ctx, params):
    vendor = params["vendor_id"]
    a = await ctx.read_artifact(f"quote:{vendor}")  # raises NOT_FOUND unless a real quote exists
    with open(Path(ctx.engine.store.path).parent / PARSE_LOG, "a") as f:
        f.write(json.dumps({"node": ctx.node_id, "vendor": vendor, "rev": a.revision}) + "\n")
    return {"vendor_id": vendor, "price": json.loads(a.data)["price"], "rev": a.revision}


async def _forecast(ctx, params):
    q = await ctx.upstream(params["quote"])
    return {"vendor_id": q["vendor_id"], "p80": "2027-02-01"}


async def _recommend(ctx, params):
    ins = await ctx.inputs()
    quotes = sorted((v for k, v in ins.items() if k.startswith("quote:")), key=lambda q: (q["price"], q["vendor_id"]))
    best = quotes[0]
    return {"recommended_vendor": best["vendor_id"], "recommended_rev": best["rev"], "recommended_price_usd": best["price"],
            "owner_adders_usd": 24_000, "recommended_total_usd": best["price"] + 24_000, "recommended_terms": {"quote_rev": best["rev"]},
            "dates": {"planned_award_date": "2026-12-10", "order_by_date": None, "as_of": "2026-12-01", "as_of_clock": "engine"},
            "flags": [], "award_citation_ids": [], "infeasible": None}


def handlers(d: Path) -> dict[str, Any]:
    eps = {"mcp-email": Endpoint("mcp-email"), "mcp-erp": Endpoint("mcp-erp", d / "erp_down")}
    return {**BUILTIN_HANDLERS, "email.rfq": VendorRfqEmail(eps), "procurement.award_approval": ApproveAward(),
            "procurement.po_draft": DraftPurchaseOrder(eps),
            **{h.node_type: h for h in (Stub("scn.directory", _directory), Stub("scn.need_date", _need_date),
                                        Stub("scn.digest", _digest), Stub("scn.context", _context), Stub("scn.quote", _quote),
                                        Stub("scn.forecast", _forecast), Stub("scn.recommend", _recommend))}}


def compile_plan(handler_types: set[str]) -> dict[str, Any]:
    """The real template, with only the specialist-backed node types swapped for stubs."""
    t = load_templates(ROOT / "config/templates")["procure_package"]
    plan = compile_template(t, GOAL_SPEC)
    for n in plan["nodes"]:
        if n["type"] == "mcp.call":
            n["type"] = {"directory": "scn.directory", "need_date": "scn.need_date"}.get(n["id"], "scn.digest")
        else:
            n["type"] = {"procurement.context": "scn.context", "procurement.quote": "scn.quote",
                         "procurement.forecast": "scn.forecast", "decide.recommend": "scn.recommend"}.get(n["type"], n["type"])
    assert {n["type"] for n in plan["nodes"]} <= handler_types, {n["type"] for n in plan["nodes"]} - handler_types
    return plan


def make_engine(d: Path) -> tuple[Engine, SandboxMail]:
    mail = SandboxMail(d / "mail.db")
    eng = Engine(HarnessStore(d / "harness.db"), handlers=handlers(d), clock=FileClock(d / "clock.json"),
                 connectors={"email": mail, "erp": SandboxErp(d / "erp.db", d / "erp_down")}, retry_base_seconds=0.05)
    return eng, mail


# ---- driver helpers shared with the test -------------------------------------------------------------------------
def context_event() -> dict[str, Any]:
    return {"event_kind": "document_uploaded", "dedupe_key": "days-context", "payload": {"kind": "procurement_context"},
            "artifacts": [
                {"logical_name": "procurement_context", "kind": "SOURCE_EMAIL", "mime_type": "application/json",
                 "content": json.dumps({"scope_items": [], "award_date": "2026-12-10", "budget_code": "BC-26-23-00",
                                        "erp_item_id": "EQ-SWG-480V"})},
                {"logical_name": "specification", "kind": "SOURCE_PDF", "mime_type": "text/plain", "content": "SYNTHETIC spec"},
                {"logical_name": "allowances", "kind": "SOURCE_XLSX", "mime_type": "text/plain", "content": "SYNTHETIC allowances"}]}


def quote_event(vendor: str, price: int, rev: str = "A") -> dict[str, Any]:
    return {"event_kind": "vendor_email", "dedupe_key": f"email:{vendor}:{rev}",
            "payload": {"vendor_id": vendor, "kind": "vendor_response", "message_id": f"<{vendor}-{rev}@vendor.example>"},
            "artifacts": [{"logical_name": f"quote:{vendor}", "kind": "SOURCE_EMAIL", "mime_type": "application/json",
                           "revision": rev, "content": json.dumps({"price": price})}]}


async def _apply(eng: Engine, job_id: str, actions: list[dict[str, Any]]) -> list[Any]:
    out: list[Any] = []
    for a in actions:
        if a["op"] == "run":
            await eng.run_until_quiescent(timeout=60)
        elif a["op"] == "event":
            out.append(await eng.submit_external_event(job_id=job_id, **a["event"]))
        elif a["op"] == "approve":
            st = await eng.job_state(job_id)
            t = next(t for t in st["open_hitl"] if t["title"].startswith(a["title"]))
            out.append(await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                                              option_id=a.get("option_id", "approve"), resolved_by="script:days-driver"))
    return out


async def work(a: argparse.Namespace) -> dict[str, Any]:
    d = Path(a.dir)
    eng, mail = make_engine(d)
    try:
        boot = await eng.start()
        job_id, _ = await eng.create_job(goal_text="Procure the Alpha switchgear package (days scenario)",
                                         client_request_id=CLIENT_REQUEST_ID, goal_spec=GOAL_SPEC)
        await eng.submit_plan(job_id, compile_plan(set(eng.handlers)), if_absent=True)
        actions = json.loads(Path(a.actions).read_text()) if a.actions else []
        await _apply(eng, job_id, actions)
        if not a.no_run:
            await eng.run_until_quiescent(timeout=60)
        st = await eng.job_state(job_id)
        return {"job_id": job_id, "status": st["status"], "node_counts": st["node_counts"], "outcome": st.get("outcome"),
                "open_titles": [t["title"] for t in st["open_hitl"]], "reclaimed": boot["reclaimed"]}
    finally:
        if not a.hold:
            await eng.close()
            mail.close()
        else:
            print("READY " + json.dumps(await _summary(eng)), flush=True)
            while True:  # held at a quiescent boundary until the driver kill -9s this process
                time.sleep(3600)


async def _summary(eng: Engine) -> dict[str, Any]:
    jid = await eng.store.read(lambda c: c.execute("SELECT job_id FROM jobs").fetchone()[0])
    st = await eng.job_state(jid)
    return {"job_id": jid, "status": st["status"], "open_titles": [t["title"] for t in st["open_hitl"]]}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dir", required=True)
    p.add_argument("--actions")
    p.add_argument("--no-run", action="store_true")
    p.add_argument("--hold", action="store_true")
    a = p.parse_args()
    summary = asyncio.run(work(a))
    print("DONE " + json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
