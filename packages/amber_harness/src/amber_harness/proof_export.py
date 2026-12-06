"""R-36: a judge-readable proof export for one job (full payloads, no 300-char truncation).

Reads harness.db (and, when given, the provider files mail.db / erp.db) READ-ONLY, so it works against a live amberd or a
dead one. It lays out, for one job:

* ``timeline``: every event with its recorded wall time, actor, node, causation and FULL payload; timeouts also carry the
  engine-clock instant (``at``) they fired on, receipts carry engine-clock mint/expiry, waits carry their ``wake_at``;
* ``chains``: for every ledgered effect the evidence -> approval -> receipt -> effect chain (the approval node's recorded
  reads, the ticket and who resolved it, the receipt and the ledger key that consumed it, the provider row it produced);
* ``logical_sends``: effects counted by (connector, action, vendor, phase), NOT by idempotency key (informational);
* ``logical_actions``: the duplicate-detection identity, (connector, action, party/recipient set, phase, target_ref), NOT
  the idempotency key: five chases to five recipients are five actions, two sends to one recipient are one repeated action;
* ``provider_deltas``: exact rows in mail_messages / purchase_orders, joined both ways to the GLOBAL ledger;
* ``ownership``: every provider row is ``owned_by_target_job``, ``owned_by_other_job`` (provider files are shared between
  jobs) or ``unledgered_orphan`` (no committed ledger row in any job: the only bucket that fails);
* ``checks``: the predicates a judge can re-run (0 repeated logical actions, every committed effect has a consumed receipt
  and a provider row, no provider row without a ledger row in ANY job);
* ``trace`` (job events / spans / approvals / receipts / provider effects joined) and ``cost`` (MEASURED / ESTIMATE /
  UNAVAILABLE / INCONCLUSIVE, never a silent $0.00).

    uv run --all-packages python scripts/proof_export.py --db var/demo/harness.db --job job_... [--mail-db ..] [--erp-db ..]
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from amber_harness.completion import completion
from amber_harness.telemetry import _trace_bundle, cost_report


def _ro(path: str | Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _json(v: Any) -> Any:
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return v


def phase_of(node_id: str) -> tuple[str, str | None]:
    """(phase, vendor) of an effect node id such as ``rfq_send:V-B`` / ``remind:V-B`` / ``po_draft``."""
    head, _, vendor = node_id.partition(":")
    phase = {"rfq_send": "rfq", "remind": "reminder", "po_draft": "po_draft"}.get(head, head)
    return phase, vendor or None


def _table(path: str | Path, name: str) -> list[dict[str, Any]]:
    c = _ro(path)
    try:
        return [dict(r) for r in c.execute(f"SELECT * FROM {name} ORDER BY rowid")]  # noqa: S608 - fixed table names
    except sqlite3.Error:
        return []
    finally:
        c.close()


def _addr_set(v: Any) -> tuple[str, ...]:
    """Normalised, order-independent recipient set from a JSON list / comma string / list."""
    v = _json(v)
    if isinstance(v, str):
        v = [x for x in v.split(",")]
    if not isinstance(v, list | tuple):
        return ()
    return tuple(sorted({str(x).strip().lower() for x in v if str(x).strip()}))


def logical_identity(effect: dict[str, Any], provider_row: dict[str, Any] | None,
                     ticket_effect: dict[str, Any] | None) -> tuple[Any, ...]:
    """(connector, action, party_or_recipient_set, phase, target_ref) of one committed effect.

    Recipients come from the provider row (what was really delivered), else the approved ticket effect. For a non-mail
    effect (a PO) the party is the vendor. ``target_ref`` is the vendor the node is addressed to, else the node id, so the
    one ``chase`` node sending to five different parties is five logical actions."""
    recipients = _addr_set((provider_row or {}).get("to_addrs")) or _addr_set((ticket_effect or {}).get("to_addrs"))
    vendor = effect["vendor"] or (provider_row or {}).get("vendor_id") or (ticket_effect or {}).get("vendor_id")
    party = recipients or ((str(vendor),) if vendor else ())
    return (effect["connector"], effect["action"], party, effect["phase"], vendor or effect["node_id"])


def build_proof(harness_db: str | Path, job_id: str, *, mail_db: str | Path | None = None,
                erp_db: str | Path | None = None, baseline: dict[str, int] | None = None) -> dict[str, Any]:
    h = _ro(harness_db)
    try:
        job = h.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(f"job {job_id} not found")
        timeline = []
        for r in h.execute("SELECT * FROM event_log WHERE job_id=? ORDER BY seq", (job_id,)):
            body = _json(r["payload"])
            if isinstance(body, dict):
                body.pop("_proj", None)
            timeline.append({"seq": r["seq"], "recorded_at": r["created_at"], "event_type": r["event_type"],
                             "node_id": r["node_id"], "actor": r["actor"], "causation_seq": r["causation_seq"],
                             "payload": body})
        tickets = []
        for r in h.execute("SELECT * FROM hitl_requests WHERE job_id=? ORDER BY created_at, hitl_id", (job_id,)):
            diff = _json(r["proposed_diff"])
            effects = (diff.get("effects") or []) if isinstance(diff, dict) else []
            tickets.append({
                "hitl_id": r["hitl_id"], "node_id": r["node_id"], "title": r["title"], "status": r["status"],
                "trigger_type": r["trigger_type"], "severity": r["severity"], "created_at": r["created_at"],
                "resolved_by": r["resolved_by"], "resolved_at": r["resolved_at"],
                "effects": [{k: e.get(k) for k in ("node_id", "connector", "action", "mode", "to_addrs", "subject",
                                                   "vendor_id", "request_hash")} for e in effects]})
        receipts = {r["consumed_idem_key"]: dict(r) for r in h.execute(
            "SELECT * FROM dispatch_receipts WHERE job_id=? AND consumed_idem_key IS NOT NULL", (job_id,))}
        all_receipts = [dict(r) for r in h.execute("SELECT * FROM dispatch_receipts WHERE job_id=? ORDER BY minted_at",
                                                   (job_id,))]
        ticket_by_id = {t["hitl_id"]: t for t in tickets}
        waits = [dict(r) for r in h.execute("SELECT wait_id,node_id,wait_kind,wake_at,status,satisfied_by FROM waits"
                                            " WHERE job_id=? ORDER BY node_id, wait_id", (job_id,))]
        mail = _table(mail_db, "mail_messages") if mail_db else []
        erp = _table(erp_db, "purchase_orders") if erp_db else []
        mail_by_ref = {m["message_id"]: m for m in mail}
        po_by_ref = {p["po_number"]: p for p in erp}
        chains = []
        for r in h.execute("SELECT * FROM idempotency_ledger WHERE job_id=? ORDER BY prepared_at, node_id", (job_id,)):
            rc = receipts.get(r["idem_key"])
            reads = []
            if rc:
                reads = [dict(x) for x in h.execute(
                    "SELECT read_kind, read_key, version_ref FROM node_reads WHERE job_id=? AND node_id=? ORDER BY 1,2",
                    (job_id, rc["approval_node_id"]))]
            phase, vendor = phase_of(r["node_id"])
            ref = r["external_ref"]
            chains.append({
                "effect": {"node_id": r["node_id"], "connector": r["connector"], "action": r["action"], "mode": r["mode"],
                           "phase": phase, "vendor": vendor, "status": r["status"], "idem_key": r["idem_key"],
                           "prepared_at": r["prepared_at"], "committed_at": r["committed_at"], "external_ref": ref},
                "evidence": {"approval_node": rc["approval_node_id"] if rc else None,
                             "evidence_revision": rc["evidence_revision"] if rc else None, "reads": reads},
                "approval": ({k: ticket_by_id.get(rc["hitl_id"], {}).get(k) for k in
                              ("hitl_id", "title", "status", "resolved_by", "resolved_at")} if rc else None),
                "receipt": ({k: rc[k] for k in ("receipt_id", "approver", "minted_at", "expires_at", "consumed_at",
                                                "request_hash", "packet_hash", "status")} if rc else None),
                "provider_row": mail_by_ref.get(ref) or po_by_ref.get(ref)})
        committed = [c for c in chains if c["effect"]["status"] == "COMMITTED"]
        ticket_fx = {e["request_hash"]: e for t in tickets for e in t["effects"] if e.get("request_hash")}
        req_hash = {r["idem_key"]: r["request_hash"] for r in h.execute(
            "SELECT idem_key, request_hash FROM idempotency_ledger WHERE job_id=?", (job_id,))}
        idents = Counter(logical_identity(c["effect"], c["provider_row"], ticket_fx.get(req_hash.get(c["effect"]["idem_key"])))
                         for c in committed)
        actions = [{"connector": k[0], "action": k[1], "party": list(k[2]), "phase": k[3], "target_ref": k[4], "count": n}
                   for k, n in sorted(idents.items(), key=lambda kv: str(kv[0]))]
        sends = Counter((c["effect"]["connector"], c["effect"]["action"], c["effect"]["vendor"], c["effect"]["phase"])
                        for c in committed)
        logical = [{"connector": k[0], "action": k[1], "vendor": k[2], "phase": k[3], "count": n}
                   for k, n in sorted(sends.items(), key=lambda kv: tuple(str(x) for x in kv[0]))]
        committed_refs = {c["effect"]["external_ref"] for c in committed}
        # GLOBAL ledger: provider files are shared between jobs, so a row is an orphan only if NO job committed it
        owner: dict[str, str] = {}
        for r in h.execute("SELECT job_id, external_ref FROM idempotency_ledger WHERE status='COMMITTED'"
                           " AND external_ref IS NOT NULL ORDER BY prepared_at, idem_key"):
            owner.setdefault(r["external_ref"], r["job_id"])
        provider_rows = ([("mail_messages", m["message_id"]) for m in mail if m["direction"] == "OUTBOUND"]
                         + [("purchase_orders", p["po_number"]) for p in erp])
        buckets = {"owned_by_target_job": [], "owned_by_other_job": [], "unledgered_orphan": []}
        for table, ref in provider_rows:
            who = owner.get(ref)
            key = ("unledgered_orphan" if who is None else "owned_by_target_job" if who == job_id else "owned_by_other_job")
            buckets[key].append({"table": table, "ref": ref, **({"job_id": who} if who and who != job_id else {})})
        ownership = {"counts": {k: len(v) for k, v in buckets.items()}, **buckets}
        base = baseline or {}
        deltas = {
            "mail_messages": {"count": len(mail) - base.get("mail_messages", 0),
                              "outbound": sum(m["direction"] == "OUTBOUND" for m in mail),
                              "rows": [{k: m.get(k) for k in ("message_id", "direction", "to_addrs", "subject", "delivered",
                                                              "idempotency_key", "created_at")} for m in mail]},
            "purchase_orders": {"count": len(erp) - base.get("purchase_orders", 0),
                                "rows": [{k: p.get(k) for k in ("po_number", "vendor_id", "amount_usd", "status",
                                                                "idempotency_key", "created_at")} for p in erp]}}
        have_provider = bool(mail_db or erp_db)
        reopened = sum(1 for e in timeline if e["event_type"] == "NODE_INVALIDATED"
                       and (e["payload"] or {}).get("reason") == "receipt_expired")
        checks = {
            "repeated_logical_sends": sum(n > 1 for n in idents.values()),
            "committed_effects_without_consumed_receipt": sum(c["receipt"] is None for c in committed),
            "committed_effects_without_provider_row": sum(c["provider_row"] is None for c in committed) if have_provider else None,
            "provider_rows_without_ledger_row": len(buckets["unledgered_orphan"]) if have_provider else None,
            "receipts_minted": len(all_receipts), "receipts_consumed": len(receipts),
            "approvals_reopened_after_receipt_expiry": reopened}
        trace = _trace_bundle(h, job_id)
        cost = cost_report(h, job_id)
        outcome = completion(h, job_id)
        return {"job_id": job_id, "goal_text": job["goal_text"], "status": job["status"], "created_at": job["created_at"],
                "outcome": outcome["outcome"], "outcomes": {"met": outcome["met"], "handed_off": outcome["handed_off"]},
                "clock_note": ("recorded_at is wall time; engine-clock (simulated) instants are in waits.wake_at, "
                               "NODE_WOKEN.payload.at, receipts.minted_at/expires_at"),
                "waits": waits, "tickets": tickets, "chains": chains, "logical_sends": logical,
                "logical_actions": actions, "ownership": ownership, "trace": trace, "cost": cost,
                "provider_deltas": deltas, "checks": checks, "timeline": timeline}
    finally:
        h.close()


def render_markdown(proof: dict[str, Any]) -> str:
    out: list[str] = [f"# Proof export: {proof['job_id']}", "", f"- goal: {proof['goal_text']}",
                      f"- status: {proof['status']}   outcome: {proof['outcome']}", f"- {proof['clock_note']}", "",
                      "## Outcomes", ""]
    out += [f"- met: {x}" for x in proof["outcomes"]["met"]] + [f"- handed off: {x}" for x in proof["outcomes"]["handed_off"]]
    out += ["", "## Logical sends (connector / action / vendor / phase)", ""]
    out += [f"- {s['connector']}/{s['action']} vendor={s['vendor']} phase={s['phase']}: {s['count']}"
            for s in proof["logical_sends"]]
    out += ["", "## Logical actions (connector / action / party / phase / target)", ""]
    out += [f"- {a['connector']}/{a['action']} party={','.join(a['party']) or None} phase={a['phase']} "
            f"target={a['target_ref']}: {a['count']}" for a in proof["logical_actions"]]
    out += ["", "## Provider row ownership", ""] + [f"- {k}: {v}" for k, v in proof["ownership"]["counts"].items()]
    cost = proof["cost"]["total"]
    out += ["", "## Cost", "", f"- status: {cost['status']}  cost_usd: {cost['cost_usd']}  runs: {cost['runs']}  "
            f"pricing: {', '.join(cost['pricing_versions']) or None}  reason: {cost['reason']}"]
    tc = proof["trace"]["counts"]
    out += ["", "## Trace", "", f"- trace_id {proof['trace']['trace_id']}: {tc}"]
    out += ["", "## Evidence -> approval -> receipt -> effect", ""]
    for c in proof["chains"]:
        e, a, r = c["effect"], c["approval"], c["receipt"]
        out.append(f"### {e['node_id']} ({e['action']}, {e['mode']}, {e['status']})")
        out.append(f"- evidence: node {c['evidence']['approval_node']} read {len(c['evidence']['reads'])} inputs, "
                   f"revision {str(c['evidence']['evidence_revision'])[:12]}")
        out.append(f"- approval: {a['hitl_id'] if a else None} {a['title'] if a else ''} resolved_by={a['resolved_by'] if a else None}")
        out.append(f"- receipt: {r['receipt_id'] if r else None} minted {r['minted_at'] if r else None} "
                   f"expires {r['expires_at'] if r else None}")
        out.append(f"- effect: committed {e['committed_at']} ref {e['external_ref']}; provider row: "
                   f"{'yes' if c['provider_row'] else 'n/a'}")
    d = proof["provider_deltas"]
    out += ["", "## Provider row deltas", "",
            f"- mail_messages: +{d['mail_messages']['count']} ({d['mail_messages']['outbound']} outbound)",
            f"- purchase_orders: +{d['purchase_orders']['count']}"]
    out += [f"  - {p['po_number']} {p['vendor_id']} {p['amount_usd']} {p['status']}" for p in d["purchase_orders"]["rows"]]
    out += ["", "## Checks", ""] + [f"- {k}: {v}" for k, v in proof["checks"].items()]
    out += ["", "## Tickets", ""] + [f"- {t['hitl_id']} [{t['status']}] {t['title']} resolved_by={t['resolved_by']}"
                                     for t in proof["tickets"]]
    out += ["", "## Waits", ""] + [f"- {w['node_id']}: {w['status']} wake_at={w['wake_at']}" for w in proof["waits"]]
    out += ["", "## Timeline", "", "| seq | recorded_at | event | node | actor |", "|---|---|---|---|---|"]
    out += [f"| {e['seq']} | {e['recorded_at']} | {e['event_type']} | {e['node_id'] or ''} | {e['actor']} |"
            for e in proof["timeline"]]
    return "\n".join(out) + "\n"


def write_proof(proof: dict[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    j, m = d / f"proof_{proof['job_id']}.json", d / f"proof_{proof['job_id']}.md"
    j.write_text(json.dumps(proof, indent=2, sort_keys=True, default=str))
    m.write_text(render_markdown(proof))
    (d / f"trace_{proof['job_id']}.json").write_text(json.dumps(proof["trace"], indent=2, sort_keys=True, default=str))
    return j, m
