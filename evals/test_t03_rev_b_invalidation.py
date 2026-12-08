"""T-03 (Day-2 fallback gate, part 2): Rev B selective invalidation on the scenario_alpha DAG.

The 34-node DAG comes from ``fixtures/scenario_alpha.json -> plan_graph`` (source data). The engine
is driven to the "Rev B lands" state through REAL executions (ledgered emails into a sandbox
mail.db, durable waits, real HITL tickets). Rev B is then delivered as a vendor reply whose
In-Reply-To is the Message-ID the vendor actually received (read from mail.db).

The engine never sees ``rev_b_in_reply_to_node`` / ``rev_b_reads_change``: it derives the split
from node_reads + the ledger + the graph. Only this eval compares against the oracle
(``fixtures/ground_truth.json -> phase2_after_rev_b.invalidation``):
  8 re-run / 3 satisfied / 3 pending / 20 untouched, stale approval -> STALE_NONCE with no state change.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_harness.clock import SimClock
from amber_harness.core import EngineError, state_as_of
from amber_harness.engine import Engine
from amber_harness.events import fold, projection_snapshot, state_hash
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.receipts import effect_record
from amber_harness.store import HarnessStore

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "fixtures/scenario_alpha.json").read_text())
ORACLE = json.loads((ROOT / "fixtures/ground_truth.json").read_text())["phase2_after_rev_b"]["invalidation"]
PG = SCENARIO["plan_graph"]
PREQUALIFIED = {v["vendor_id"] for v in SCENARIO["vendors"] if v.get("prequalified")}


class PoDraft:
    """erp.create_po_draft stand-in: ledgered DRAFT into the test's own erp sqlite file."""

    node_type, version, side_effecting = "erp.po_draft", "0.1.0", True

    ARGS = {"award": "SWG-480V-DC02"}

    async def preview(self, ctx, params, pending):  # the gate renders this exact DRAFT into the approval packet
        return [effect_record("erp", "create_po_draft", self.ARGS, "DRAFT")]

    async def run(self, ctx, params):
        await ctx.inputs()
        r = await ctx.side_effect("erp", "create_po_draft", self.ARGS, mode="DRAFT",
                                  compensation={"connector": "erp", "action": "void_po", "args": {}})
        return {"po_ref": r["external_ref"]}


class SandboxErp:
    name = "erp"

    def __init__(self, path: Path):
        self.c = sqlite3.connect(path)
        self.c.execute("CREATE TABLE IF NOT EXISTS po(idempotency_key TEXT UNIQUE, po_number TEXT, status TEXT)")

    async def act(self, action, args, *, idempotency_key, mode):
        n = f"PO-DC02-{idempotency_key[:6]}"
        self.c.execute("INSERT OR IGNORE INTO po VALUES (?,?,?)", (idempotency_key, n, mode))
        self.c.commit()
        return {"external_ref": n, "po_number": n}

    async def lookup(self, action, *, idempotency_key):
        r = self.c.execute("SELECT po_number FROM po WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return {"external_ref": r[0], "po_number": r[0]} if r else None


def node_spec(nid: str) -> dict:
    """Map plan_graph node ids onto node types + params (what the template compiler will do in Wave 3)."""
    kind, _, vendor = nid.partition(":")
    addr = [f"bids@{vendor.lower()}.example"] if vendor else ["pm@alpha-dc02.example"]
    if kind.startswith("hitl_"):
        return {"type": "hitl.approval", "params": {"trigger_type": "IRREVERSIBLE_ACTION" if kind == "hitl_award"
                                                    else "CRITICAL_NON_COMPLIANCE" if kind == "hitl_compliance"
                                                    else "IRREVERSIBLE_ACTION", "title": nid}}
    if kind in ("rfq_send", "reminder", "clarify"):
        return {"type": "email.send", "params": {"to_addrs": addr, "subject": f"{kind} SWG-480V-DC02 ({vendor})",
                                                 "body_text": f"{kind} for {vendor}",
                                                 "action": {"rfq_send": "send_rfq"}.get(kind, kind)}}
    if kind == "notify":
        return {"type": "email.send", "params": {"to_addrs": addr, "subject": "Award summary", "action": "notify"}}
    if kind == "await_bids":
        return {"type": "wait.event", "params": {"where": {"event_kind": "vendor_email", "kind": "quote",
                                                           "prequalified": True}, "quorum": 3, "distinct": "vendor_id"}}
    if kind in ("await_reply", "await_doc", "await_revision"):
        return {"type": "wait.event", "params": {"where": {"event_kind": "vendor_email"}, "reply_to": f"clarify:{vendor}"}}
    if kind in ("parse", "triage"):
        return {"type": "artifact.read", "params": {"logical_name": f"quote:{vendor}"}}
    if kind == "po_draft":
        return {"type": "erp.po_draft"}
    return {"type": "derive"}


def build_plan() -> dict:
    nodes = sorted({n for e in PG["edges"] for n in e})
    return {"nodes": [{"id": n, **node_spec(n)} for n in nodes], "edges": PG["edges"]}


def quote(vendor: str, rev: str, text: str) -> dict:
    return {"logical_name": f"quote:{vendor}", "kind": "SOURCE_PDF", "mime_type": "application/pdf",
            "revision": rev, "content": f"SYNTHETIC quote {vendor} rev {rev}: {text}"}


@pytest.fixture
async def world(tmp_path):
    mail = SandboxMail(tmp_path / "mail.db")
    erp = SandboxErp(tmp_path / "erp.db")
    eng = Engine(HarnessStore(tmp_path / "harness.db"), handlers={**BUILTIN_HANDLERS, "erp.po_draft": PoDraft()},
                 connectors={"email": mail, "erp": erp}, clock=SimClock())
    await eng.start()
    yield eng, mail, tmp_path
    await eng.close()
    mail.close()


async def approve_open(eng, job_id, node_id, option_id="approve"):
    st = await eng.job_state(job_id)
    t = next(t for t in st["open_hitl"] if t["title"] == node_id)
    return await eng.resolve_hitl(hitl_id=t["hitl_id"], decision_nonce=t["decision_nonce"], decision="approve",
                                  option_id=option_id, resolved_by="pm@alpha")


def sent_to(tmp: Path, vendor: str, kind: str) -> str:
    """The Message-ID the vendor actually received (vendor's view of mail.db)."""
    m = sqlite3.connect(tmp / "mail.db")
    rows = m.execute("SELECT message_id FROM mail_messages WHERE to_addrs LIKE ? AND subject LIKE ?",
                     (f"%{vendor.lower()}.example%", f"{kind}%")).fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


async def vendor_email(eng, job_id, vendor, msg_id, *, kind, artifacts=(), in_reply_to=None):
    payload = {"vendor_id": vendor, "kind": kind, "message_id": msg_id, "prequalified": vendor in PREQUALIFIED}
    if in_reply_to:
        payload["in_reply_to"] = in_reply_to
    return await eng.submit_external_event(job_id=job_id, event_kind="vendor_email", dedupe_key=f"email:{msg_id}",
                                           payload=payload, artifacts=list(artifacts), actor=f"vendor:{vendor}")


def statuses(tmp: Path) -> dict[str, str]:
    return dict(sqlite3.connect(tmp / "harness.db").execute("SELECT node_id, status FROM dag_nodes"))


def starts(tmp: Path, logical: bool = False) -> Counter:
    """Logical executions per node: NODE_STARTED minus suspensions (a node that waits on a human or an
    event is resumed by a 2nd start of the SAME execution; that is not a re-run)."""
    db = sqlite3.connect(tmp / "harness.db")
    c = Counter(r[0] for r in db.execute("SELECT node_id FROM event_log WHERE event_type='NODE_STARTED'"))
    if logical:
        c.subtract(Counter(r[0] for r in db.execute("SELECT node_id FROM event_log WHERE event_type='NODE_WAITING'")))
    return +c


@pytest.mark.anyio
async def test_rev_b_reruns_exactly_the_dirty_nodes(world):
    eng, mail, tmp = world
    job_id, _ = await eng.create_job(goal_text="Get the 480V main switchgear package SWG-480V-DC02 ordered by 2027-03-15",
                                     client_request_id="alpha-revb-0001",
                                     goal_spec={"job_type": "procure_package", "objective": "SWG-480V-DC02",
                                                "required_on_site_date": "2027-12-01"})
    await eng.submit_plan(job_id, build_plan())
    assert len(statuses(tmp)) == 34

    # ---- day 0: plan approval, RFQs out through the ledger, quorum wait
    await eng.run_until_quiescent()
    await approve_open(eng, job_id, "hitl_plan")
    await eng.run_until_quiescent()
    assert statuses(tmp)["await_bids"] == "WAITING"

    # ---- days 3-8: no-bid, quotes, a duplicate webhook, an unsolicited bid
    await vendor_email(eng, job_id, "V-D", "<vd-nobid@v-d.example>", kind="no_bid")
    await vendor_email(eng, job_id, "V-A", "<va-q@v-a.example>", kind="quote", artifacts=[quote("V-A", "A", "16pp")])
    r = await vendor_email(eng, job_id, "V-B", "<vb-q@v-b.example>", kind="quote", artifacts=[quote("V-B", "A", "65kAIC")])
    dup = await vendor_email(eng, job_id, "V-B", "<vb-q@v-b.example>", kind="quote", artifacts=[quote("V-B", "A", "65kAIC")])
    assert dup["duplicate"] is True and dup["event_seq"] == r["event_seq"]
    await vendor_email(eng, job_id, "V-X", "<vx-q@v-x.example>", kind="quote", artifacts=[quote("V-X", "A", "cheap")])
    r = await vendor_email(eng, job_id, "V-C", "<vc-q@v-c.example>", kind="quote", artifacts=[quote("V-C", "A", "scan")])
    assert r["woken_nodes"] == ["await_bids"]  # quorum: 3 distinct prequalified quoters
    await eng.run_until_quiescent()

    # ---- days 9-11: replies to our in-thread clarifications
    await vendor_email(eng, job_id, "V-C", "<vc-ds@v-c.example>", kind="datasheet",
                       in_reply_to=sent_to(tmp, "V-C", "clarify"),
                       artifacts=[{"logical_name": "datasheet:V-C", "content": "SYNTHETIC data sheet V-C"}])
    await vendor_email(eng, job_id, "V-A", "<va-ok@v-a.example>", kind="confirm", in_reply_to=sent_to(tmp, "V-A", "clarify"))
    await eng.run_until_quiescent()
    await approve_open(eng, job_id, "hitl_compliance:V-B", option_id="request_100kA_requote")
    await eng.run_until_quiescent()

    # ---- the moment Rev B lands must match the scenario exactly (reached by real runs)
    expect = {n: PG["status_when_rev_b_lands"].get(n, PG["status_when_rev_b_lands"]["_default"]) for n in statuses(tmp)}
    assert statuses(tmp) == expect
    before_starts, before_logical = starts(tmp), starts(tmp, logical=True)
    before = await eng.job_state(job_id)
    old = next(t for t in before["open_hitl"] if t["title"] == "hitl_award")

    # ---- day 13: V-B Rev B replies In-Reply-To the clarification Tarnhollow received
    res = await vendor_email(eng, job_id, "V-B", "<vb-revb@v-b.example>", kind="quote",
                             in_reply_to=sent_to(tmp, "V-B", "clarify"), artifacts=[quote("V-B", "B", "100kAIC +52600")])
    inv = res["_invalidation"]
    assert inv["seeds"] == ORACLE["seeds"]
    assert sorted(res["invalidated_nodes"]) == ORACLE["rerun_nodes"]                   # 8 re-run
    assert sorted(inv["satisfied"]) == ORACLE["satisfied_causal_nodes"]               # 3 satisfied
    assert sorted(inv["pending"]) == ORACLE["pending_downstream_nodes"]               # 3 pending
    assert inv["irreversible"] == ORACLE["committed_side_effects_invalidated"] == []
    assert len(res["superseded_artifacts"]) == 1
    now = statuses(tmp)
    assert sorted(n for n, s in now.items() if s == "SATISFIED") == ORACLE["satisfied_causal_nodes"]
    assert all(now[n] == "PENDING" for n in ORACLE["pending_downstream_nodes"])
    untouched = sorted(set(now) - set(ORACLE["rerun_nodes"]) - set(ORACLE["satisfied_causal_nodes"])
                       - set(ORACLE["pending_downstream_nodes"]))
    assert untouched == ORACLE["untouched_nodes"] and len(untouched) == 20
    assert all(now[n] == expect[n] for n in untouched)

    # ---- get_job_state_out has no SATISFIED key: the outward view must still satisfy the contract
    from amber_schemas.validate import validate_tool_result
    mid = await eng.job_state(job_id)
    validate_tool_result("amber-computer", "get_job_state", mid)
    assert "SATISFIED" not in mid["node_counts"] and "3 SATISFIED" in mid["summary"]

    # ---- the stale approval is refused with NO state change
    db = sqlite3.connect(tmp / "harness.db")
    assert db.execute("SELECT status FROM hitl_requests WHERE hitl_id=?", (old["hitl_id"],)).fetchone() == ("SUPERSEDED",)
    seq0 = db.execute("SELECT MAX(seq) FROM event_log").fetchone()[0]
    with pytest.raises(EngineError) as ei:
        await eng.resolve_hitl(hitl_id=old["hitl_id"], decision_nonce=old["decision_nonce"], decision="approve",
                               resolved_by="pm@alpha")
    assert ei.value.code == "STALE_NONCE"
    assert db.execute("SELECT MAX(seq) FROM event_log").fetchone()[0] == seq0

    # ---- re-run: exactly the 8 dirty nodes execute once more; untouched nodes never start
    await eng.run_until_quiescent()
    delta = starts(tmp) - before_starts
    assert sorted(delta) == ORACLE["rerun_nodes"] and set(delta.values()) == {1}, delta
    new = next(t for t in (await eng.job_state(job_id))["open_hitl"] if t["title"] == "hitl_award")
    assert new["hitl_id"] != old["hitl_id"]
    await approve_open(eng, job_id, "hitl_award")
    await eng.run_until_quiescent()

    final = await eng.job_state(job_id)
    assert final["status"] == "SUCCEEDED", final
    total = starts(tmp, logical=True) - before_logical
    assert sorted(total) == sorted(ORACLE["rerun_nodes"] + ORACLE["pending_downstream_nodes"])
    assert all(total[n] == 1 for n in total)
    m = sqlite3.connect(tmp / "mail.db")
    assert m.execute("SELECT COUNT(*) FROM mail_messages WHERE subject LIKE 'clarify%(V-B)'").fetchone()[0] == 1
    assert m.execute("SELECT COUNT(*) FROM mail_messages WHERE subject LIKE 'rfq_send%'").fetchone()[0] == 4
    assert m.execute("SELECT COUNT(*) FROM mail_messages WHERE to_addrs LIKE '%v-x.example%'").fetchone()[0] == 0

    # ---- event log is the source of truth; time travel shows the pre-Rev-B world
    events = list(db.execute("SELECT seq, payload FROM event_log WHERE job_id=? ORDER BY seq", (job_id,)))
    assert state_hash(fold(events)) == state_hash(projection_snapshot(db, job_id))
    past = await eng.store.read(lambda c: state_as_of(c, job_id, res["event_seq"] - 1))
    assert past["nodes"]["hitl_award"]["status"] == "WAITING" and past["nodes"]["await_revision:V-B"]["status"] == "WAITING"
