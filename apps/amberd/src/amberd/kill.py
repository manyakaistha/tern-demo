"""User kill: ``POST /api/jobs/{job_id}/kill`` and what it reports back.

The kill is the registered ``cancel_job`` tool (same validation, auth and ledger safety as every write route), called
with ``USER_KILL`` set so the engine records ``killed_by: "user"`` and refuses an already-terminal job. Everything said
afterwards is read from the committed ``JOB_CANCELLED`` event and the idempotency ledger (receipt-backed); no model is
asked to describe it.
"""
from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from amber_harness.engine import cancel_record, kill_notice

from amberd import assistant_outcomes as outcomes, assistant_store as db

# Set only by the REST kill route around its in-process ``cancel_job`` call; an MCP caller can never set it.
USER_KILL: ContextVar[bool] = ContextVar("amber_user_kill", default=False)
DEFAULT_REASON = "Stopped by the user"
LEAD = "Okay, this was killed by the user."


@contextlib.contextmanager
def user_kill() -> Iterator[None]:
    token = USER_KILL.set(True)
    try:
        yield
    finally:
        USER_KILL.reset(token)


def kill_warnings(rec: dict[str, Any] | None) -> list[dict[str, str]]:
    """Envelope warnings (the frozen contract's only free-form channel) that tell an MCP caller about a user kill."""
    notice = kill_notice(rec)
    if notice is None:
        return []
    out = [{"code": "KILLED_BY_USER", "message": notice}]
    if rec and rec["interrupted"]:
        out.append({"code": "INTERRUPTED", "message": "Stopped while in progress: "
                    + "; ".join(f"{i['label']} [{i['node_id']}]" for i in rec["interrupted"])[:1500]})
    if rec and rec["interrupted_mcp_calls"]:
        out.append({"code": "MCP_CALL_INTERRUPTED", "message": "Specialist calls abandoned mid-call: "
                    + "; ".join(f"{m['server']}/{m['tool']} [{m['node_id']}]" for m in rec["interrupted_mcp_calls"])[:1500]})
    return out


# ----------------------------------------------------------------------------- receipt-backed report
def _effect(row: Any) -> str:
    ref = row["external_ref"]
    return f"{row['connector']}/{row['action']} by step {row['node_id']}" + (f" (ref {ref})" if ref else "")


def report_facts(c: Any, job_id: str) -> dict[str, Any]:
    """What the kill interrupted, what had already finished, and what was left as drafts: ledger + event log only."""
    rec = cancel_record(c, job_id)
    job = c.execute("SELECT goal_text FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    done_steps = [r[0] for r in c.execute(
        "SELECT node_id FROM dag_nodes WHERE job_id=? AND status IN ('SUCCEEDED','SATISFIED') ORDER BY node_id", (job_id,))]
    ledger = c.execute("SELECT node_id, connector, action, mode, status, external_ref FROM idempotency_ledger"
                       " WHERE job_id=? ORDER BY rowid", (job_id,)).fetchall()
    sent = [_effect(r) for r in ledger if r["status"] == "COMMITTED" and r["mode"] == "COMMIT"]
    drafts = [_effect(r) for r in ledger if r["status"] == "COMMITTED" and r["mode"] == "DRAFT" and r["external_ref"]]
    local = [r for r in ledger if r["status"] == "COMMITTED" and r["mode"] == "DRAFT" and not r["external_ref"]]
    unsent = [_effect(r) for r in ledger if r["status"] == "PREPARED"]
    unknown = [_effect(r) for r in ledger if r["status"] == "UNKNOWN_OUTCOME"]
    not_started = c.execute("SELECT COUNT(*) FROM dag_nodes WHERE job_id=? AND status='CANCELLED'", (job_id,)).fetchone()[0]
    return {"rec": rec, "goal_text": job["goal_text"] if job else "", "done_steps": done_steps, "sent": sent,
            "drafts": drafts, "local_drafts": len(local), "unsent": unsent, "unknown": unknown,
            "cancelled_steps": not_started}


def _title(f: dict[str, Any]) -> str:
    goal = " ".join((f.get("goal_text") or "").split())[:80]
    return goal or "a job"


def render_report(job_id: str, f: dict[str, Any]) -> dict[str, Any]:
    """A stored assistant reply (the shape ``assistant_store.messages`` and the Tern UI render), built from facts only."""
    rec = f["rec"] or {}
    goal = " ".join((f["goal_text"] or "").split())[:140]
    reason = (rec.get("reason") or "").strip()
    lead = f"{LEAD} I stopped " + (f"“{goal}”" if goal else "this job") + "."
    text = lead + " Nothing further will run or be sent for it." + (f" Reason given: {reason}." if reason
                                                                     and reason != DEFAULT_REASON else "")
    interrupted = [f"{i['label']} (was {i.get('status', 'RUNNING').lower().replace('_', ' ')})"
                   for i in rec.get("interrupted", [])]
    interrupted += [f"A {m['tool'].replace('_', ' ')} call was cut off mid-way"
                    for m in rec.get("interrupted_mcp_calls", [])]
    done = [f"Sent or recorded: {e}" for e in f["sent"]]
    if f["done_steps"]:
        done.append(f"{len(f['done_steps'])} step(s) had finished: " + ", ".join(f["done_steps"][:12])
                    + ("…" if len(f["done_steps"]) > 12 else ""))
    drafts = [f"Left in place as a draft (not voided, not sent): {e}" for e in f["drafts"]]
    if f["local_drafts"]:
        drafts.append(f"{f['local_drafts']} local draft(s) discarded; no provider call was made")
    drafts += [f"Prepared but never sent: {e}" for e in f["unsent"]]
    drafts += [f"Outcome unknown, needs reconciliation (never re-sent): {e}" for e in f["unknown"]]
    sections = [
        {"heading": "Interrupted", "body": "" if interrupted else "Nothing was mid-step when it was stopped.",
         "bullets": interrupted[:10]},
        {"heading": "Already done", "body": "" if done else "Nothing had been completed or sent yet.", "bullets": done[:10]},
        {"heading": "Left as drafts", "body": "" if drafts else "No drafts were left behind.", "bullets": drafts[:10]},
    ]
    if f["cancelled_steps"]:
        sections.append({"heading": "Will not run", "body": f"{f['cancelled_steps']} remaining step(s) were cancelled.",
                         "bullets": []})
    for s in sections:
        s["title"] = s["heading"]
    receipt = f"JOB_CANCELLED#{rec.get('seq')}"
    return {"text": text, "summary": text, "sections": sections, "spoken_summary": f"{LEAD} Nothing further will run.",
            "suggestions": [], "actions": [], "guard": {"removed": 0, "source": "server_kill_report"},
            "outcome": outcomes.outcome("killed", text, [receipt]),
            "kill": {"job_id": job_id, "killed_by": rec.get("killed_by"), "cancelled_at": rec.get("cancelled_at"),
                     "event_seq": rec.get("seq")},
            "page_context": {"job_id": job_id}, "as_of": rec.get("cancelled_at")}


def post_report(c: Any, owner: tuple[str, str], job_id: str, *, extra_threads: tuple[str, ...] = ()) -> list[str]:
    """Insert the report into every thread of ``owner`` about ``job_id`` (thread job, a turn's page, or a receipt for
    it); if there is none, into the owner's most recent thread; if the owner has none, into a new thread."""
    db.install(c)
    f = report_facts(c, job_id)
    if f["rec"] is None:
        return []
    ids = [r[0] for r in c.execute(
        """SELECT t.id FROM assistant_threads t WHERE t.tenant=? AND t.actor=? AND (t.job_id=?
             OR EXISTS (SELECT 1 FROM assistant_messages m WHERE m.thread_id=t.id AND json_extract(m.page,'$.job_id')=?)
             OR EXISTS (SELECT 1 FROM assistant_messages m, json_each(m.reply,'$.executed') e
                        WHERE m.thread_id=t.id AND m.reply IS NOT NULL AND json_extract(e.value,'$.job_id')=?))
           ORDER BY t.updated_at DESC""", (*owner, job_id, job_id, job_id))]
    ids += [t for t in extra_threads if t not in ids and c.execute(
        "SELECT 1 FROM assistant_threads WHERE tenant=? AND actor=? AND id=?", (*owner, t)).fetchone()]
    if not ids:
        row = c.execute("SELECT id FROM assistant_threads WHERE tenant=? AND actor=? ORDER BY updated_at DESC LIMIT 1",
                        owner).fetchone()
        if row is not None:
            ids = [row[0]]
        else:
            tid = db.identifier()
            c.execute("INSERT INTO assistant_threads VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (tid, *owner, f"Stopped: {_title(f)}", db.now(), job_id, f"{_title(f)} was killed by the user"))
            ids = [tid]
    reply = render_report(job_id, f)
    stamp = db.now()
    for tid in ids:
        message_id = db.identifier()
        body = {**reply, "thread_id": tid, "message_id": message_id}
        already = c.execute("SELECT 1 FROM assistant_messages WHERE thread_id=? AND role='assistant'"
                            " AND json_extract(reply,'$.kill.event_seq')=?", (tid, f["rec"]["seq"])).fetchone()
        if already:  # idempotent: one report per thread per kill
            continue
        c.execute("INSERT INTO assistant_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (message_id, tid, "assistant", reply["text"], None, stamp, json.dumps({"job_id": job_id}),
                   json.dumps([job_id]), json.dumps(body)))
        c.execute("UPDATE assistant_threads SET updated_at=?, preview=? WHERE id=?",
                  (stamp, db.short(reply["text"], 160), tid))
    return ids
