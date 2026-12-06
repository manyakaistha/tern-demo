"""``level_bids`` (pure Python, integer USD) and ``diff_revisions`` (deterministic, cited)."""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome
from amber_specialist_common import confidence as conf

from mcp_bid_leveler.allowances import load_allowances
from amber_specialist_common.records import QuoteRecord, load_quote_record


def _reason(trigger: str, severity: str, message: str, cids: list[str]) -> dict[str, Any]:
    return {"trigger_type": trigger, "severity": severity, "message": message[:400], "citation_ids": cids[:30]}


async def level_bids_impl(args: dict[str, Any], store: BlobStore) -> ToolOutcome:
    scope_items: list[str] = list(args["scope_items"])
    cap = args.get("budget_cap_usd")
    allowances, asrc, bad_allow = load_allowances(store, args["allowances_ref"], scope_items)
    records = [load_quote_record(store, r) for r in args["quote_refs"]]

    pool: dict[str, dict[str, Any]] = {c["citation_id"]: c for c in asrc.citation_objects()}
    for rec in records:
        for c in rec.citations:
            pool.setdefault(c["citation_id"], c)

    warnings: list[dict[str, str]] = []
    reasons: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    # one live quote per vendor: the highest revision supersedes the others (never leveled twice)
    live: dict[str, QuoteRecord] = {}
    for rec in records:
        if rec.disposition:
            excluded.append({"vendor_id": rec.vendor_id, "reason": rec.disposition})
            continue
        prev = live.get(rec.vendor_id)
        if prev is None or rec.rev > prev.rev:
            if prev is not None:
                warnings.append({"code": "SUPERSEDED_REVISION", "message": f"{rec.vendor_id} rev {prev.rev} superseded by rev {rec.rev}"})
            live[rec.vendor_id] = rec
        else:
            warnings.append({"code": "SUPERSEDED_REVISION", "message": f"{rec.vendor_id} rev {rec.rev} superseded by rev {prev.rev}"})
    disp_ids = {e["vendor_id"] for e in excluded}
    for vid in sorted(set(live) & disp_ids):          # a dispositioned vendor is never leveled, even with a quote
        del live[vid]

    tab: list[dict[str, Any]] = []
    referenced: set[str] = set()
    blocking = False
    for vid in sorted(live):
        q = live[vid].quote
        assert q is not None
        line_sum = sum(li["amount"] for li in q["line_items"])
        printed = q["printed_total"]["amount"]
        adders: list[dict[str, Any]] = []
        missing: list[str] = []
        ambiguous: list[str] = []
        for item in scope_items:
            sc = q["scope"].get(item)
            status = sc["status"] if sc else "MISSING"
            if status in ("EXCLUDED", "MISSING"):
                alw = allowances.get(item)
                if alw is None:
                    missing.append(item)
                    continue
                cids = list(sc["citation_ids"]) if sc else []
                adders.append({"scope_item": item, "amount": alw.amount, "reason": status,
                               "citation_ids": cids + [alw.citation_id]})
            elif status == "AMBIGUOUS":
                ambiguous.append(item)
        if missing:
            excluded.append({"vendor_id": vid, "reason": "INCOMPLETE"})
            blocking = True
            reasons.append(_reason("MISSING_DATA", "HIGH", f"{vid}: no cited Leveling Allowance for excluded/missing scope "
                                   f"{', '.join(missing)}; vendor not leveled (no guess)", []))
            continue
        if ambiguous:
            excluded.append({"vendor_id": vid, "reason": "INCOMPLETE"})
            blocking = True
            reasons.append(_reason("LOW_CONFIDENCE", "HIGH", f"{vid}: scope AMBIGUOUS for {', '.join(ambiguous)}; no adder applied "
                                   "and no silent zero, vendor needs resolution/clarification before leveling", []))
            continue
        total = line_sum + sum(a["amount"] for a in adders)
        row: dict[str, Any] = {"vendor_id": vid, "rev": q["rev"], "line_item_sum": line_sum, "printed_total": printed,
                               "arithmetic_ok": line_sum == printed, "arithmetic_delta": line_sum - printed,
                               "adders": adders, "leveled_total": total}
        tab.append(row)
        for a in adders:
            referenced.update(a["citation_ids"])
        if line_sum != printed:
            cids = [q["printed_total"]["citation_id"]] + [li["citation_id"] for li in q["line_items"]]
            referenced.update(cids)
            reasons.append(_reason("VENDOR_ARITHMETIC_DISCREPANCY", "MEDIUM",
                                   f"{vid}: line items sum to ${line_sum:,} but the printed total is ${printed:,} "
                                   f"(delta ${line_sum - printed:+,}); leveled on the line-item sum", cids))
        if cap is not None and total > cap:
            warnings.append({"code": "OVER_BUDGET_CAP", "message": f"{vid} leveled ${total:,} exceeds cap ${cap:,}"})
    ranking = [r["vendor_id"] for r in sorted(tab, key=lambda r: (r["leveled_total"], r["vendor_id"]))]
    excluded.sort(key=lambda e: e["vendor_id"])
    if bad_allow:
        warnings.append({"code": "ALLOWANCE_ROWS_UNRESOLVED", "message": f"no unique allowance row for: {', '.join(bad_allow)}"})
    unresolved = sorted(c for c in referenced if c not in pool)
    if unresolved:
        warnings.append({"code": "UNRESOLVED_CITATIONS", "message": f"{len(unresolved)} citation ids have no object in the quote inputs"})
    hitl = None
    if reasons:
        hitl = {"required": True, "blocking": blocking, "reasons": reasons}
    result = {"bid_tab": tab, "ranking": ranking, "excluded": excluded}
    coverage = 1.0 if not referenced else (len(referenced) - len(unresolved)) / len(referenced)
    confidence = conf.composite(extraction=conf.NATIVE_TEXT_QUALITY, citation_coverage=coverage, arithmetic=1.0,
                                cross_source_agreement=1.0, method="deterministic",
                                rationale="sums, adders and ranking recomputed in Python from cited line items and allowances")
    return ToolOutcome(result=result, status="NEEDS_HUMAN" if blocking else "OK", hitl=hitl,
                       citations=[pool[c] for c in sorted(referenced) if c in pool], warnings=warnings or None,
                       confidence=confidence)


# ---------------------------------------------------------------------------------------------- diff_revisions
ABSENT = {"absent": True}


async def diff_revisions_impl(args: dict[str, Any], store: BlobStore) -> ToolOutcome:
    old, new = (load_quote_record(store, args[k]) for k in ("old_quote_ref", "new_quote_ref"))
    if old.quote is None or new.quote is None:
        raise ToolFailure("INVALID_INPUT", "diff_revisions needs two quotes, not dispositions")
    if old.vendor_id != new.vendor_id:
        raise ToolFailure("INVALID_INPUT", f"different vendors: {old.vendor_id} vs {new.vendor_id}")
    a, b = old.quote, new.quote
    pool = {c["citation_id"]: c for c in old.citations + new.citations}
    changes: list[dict[str, Any]] = []

    def add(path: str, o: Any, n: Any, cids: list[str]) -> None:
        changes.append({"path": path, "old": o, "new": n, "citation_ids": list(dict.fromkeys(cids))})

    if a["rev"] != b["rev"]:
        add("rev", a["rev"], b["rev"], [])
    la = {li["line"]: li for li in a["line_items"]}
    lb = {li["line"]: li for li in b["line_items"]}
    for n in sorted(set(la) | set(lb)):
        x, y = la.get(n), lb.get(n)
        if x is None or y is None:
            add(f"line_items[{n}]", ABSENT if x is None else {"desc": x["desc"], "amount": x["amount"]},
                ABSENT if y is None else {"desc": y["desc"], "amount": y["amount"]}, [(x or y)["citation_id"]])
            continue
        for f in ("desc", "amount"):
            if x[f] != y[f]:
                add(f"line_items[{n}].{f}", x[f], y[f], [x["citation_id"], y["citation_id"]])
    pa, pb = a["printed_total"], b["printed_total"]
    if pa["amount"] != pb["amount"]:
        add("printed_total.amount", pa["amount"], pb["amount"], [pa["citation_id"], pb["citation_id"]])
    for item in sorted(set(a["scope"]) | set(b["scope"])):
        sa, sb = a["scope"].get(item), b["scope"].get(item)
        if (sa or {}).get("status") != (sb or {}).get("status"):
            add(f"scope.{item}.status", (sa or {}).get("status", "MISSING"), (sb or {}).get("status", "MISSING"),
                (sa or {}).get("citation_ids", []) + (sb or {}).get("citation_ids", []))
    for f in ("raw", "basis", "lo_weeks", "hi_weeks", "ship_date", "approval_deadline"):
        if a["lead_time"].get(f) != b["lead_time"].get(f):
            add(f"lead_time.{f}", a["lead_time"].get(f, ABSENT), b["lead_time"].get(f, ABSENT),
                [a["lead_time"]["citation_id"], b["lead_time"]["citation_id"]])
    for p in sorted(set(a["tech"]) | set(b["tech"])):
        ta, tb = a["tech"].get(p), b["tech"].get(p)
        if (ta or {}).get("value") != (tb or {}).get("value"):
            add(f"tech.{p}", ta["value"] if ta else ABSENT, tb["value"] if tb else ABSENT,
                (ta or {}).get("citation_ids", []) + (tb or {}).get("citation_ids", []))
    delta = sum(x["amount"] for x in b["line_items"]) - sum(x["amount"] for x in a["line_items"])
    used = {c for ch in changes for c in ch["citation_ids"]}
    unresolved = [c for c in used if c not in pool]
    result = {"vendor_id": old.vendor_id, "from_rev": a["rev"], "to_rev": b["rev"], "changes": changes,
              "line_item_sum_delta_usd": delta}
    coverage = 1.0 if not used else (len(used) - len(unresolved)) / len(used)
    return ToolOutcome(
        result=result, citations=[pool[c] for c in sorted(used) if c in pool],
        warnings=[{"code": "UNRESOLVED_CITATIONS", "message": f"{len(unresolved)} citation ids unresolved"}] if unresolved else None,
        confidence=conf.composite(extraction=conf.NATIVE_TEXT_QUALITY, citation_coverage=coverage, arithmetic=1.0,
                                  cross_source_agreement=1.0, method="deterministic"))
