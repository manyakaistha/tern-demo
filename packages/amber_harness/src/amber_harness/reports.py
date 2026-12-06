"""Build reports from persisted deterministic outputs and their evidence."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from amber_connectors_sdk.blobs import BlobIntegrityError
from amber_connectors_sdk.tools import ToolFailure, ToolOutcome
from amber_specialist_common.blobio import load_parsed_document
from amber_specialist_common.money import parse_amount
from amber_specialist_common.sources import SourceSet

from amber_harness.verify.narrative_numbers import unsupported_numbers

# a figure with its sign: ``($12,000)`` (balanced parens) | ``-$12,000`` | ``$-12,000`` | ``$4,500.25`` | ``12,000``
_MONEY_TOKEN = re.compile(r"\(\s*\$?\s*\d[\d,]*(?:\.\d+)?\s*\)|(?<![\w.])[-−–]?\$?[-−]?\s*\d[\d,]*(?:\.\d+)?")  # a minus must touch its figure ("A - $5" is a separator)
_ANCHORS = {"artifact_id", "anchor_type", "page", "bbox", "table_id", "row_index", "col_key",
            "sheet_cell", "email_id", "char_start", "char_end", "quoted_text"}


def _verified(citation: dict, blobs, sources: dict[str, SourceSet]) -> bool:
    if not citation.get("verified"):
        return False
    try:
        blobs.get(citation["artifact_id"])
    except (FileNotFoundError, BlobIntegrityError):
        return False
    source = sources.get(citation["artifact_id"])
    if source is not None:
        return any(source.cite(unit.uid, citation["quoted_text"], citation.get("col_key")) == citation["citation_id"]
                   for unit in source.units)
    # Jobs created before parsed references were recorded still have a
    # content-addressed citation issued by the specialist's verifier.
    body = {key: value for key, value in citation.items() if key in _ANCHORS}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return citation["citation_id"] == f"cit_{digest[:16]}"


def _supports_amount(citation: dict | None, amount: Any) -> bool:
    """True when a whole-dollar figure in the cited text equals ``amount`` (deterministic parse, never an LLM)."""
    if citation is None:
        return False
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return False
    figures = {parse_amount(token.group()) for token in _MONEY_TOKEN.finditer(citation.get("quoted_text") or "")}
    # signed and cents-exact; a cited figure with cents supports the integer-USD contract value it rounds to (half away
    # from zero, as quote extraction does and reports as a CENTS note); a sign mismatch never supports.
    return any(f is not None and (f == Decimal(str(amount)) or f.quantize(Decimal(1), rounding=ROUND_HALF_UP) == Decimal(str(amount)))
               for f in figures)


def _citation_ids(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set().union(*(_citation_ids(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(_citation_ids(child) for child in value))
    return {value} if isinstance(value, str) and value.startswith("cit_") else set()


def _without_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_nulls(child) for key, child in value.items() if child is not None}
    if isinstance(value, list):
        return [_without_nulls(child) for child in value if child is not None]
    return value


def _pdf(markdown: str) -> str:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen.canvas import Canvas
    from textwrap import wrap

    out = io.BytesIO()
    canvas = Canvas(out, pagesize=letter, invariant=1)
    y = 752
    for line in markdown.splitlines():
        for segment in wrap(line, width=100) or [""]:
            if y < 40:
                canvas.showPage()
                y = 752
            canvas.setFont("Courier", 9)
            canvas.drawString(32, y, segment)
            y -= 12
    canvas.save()
    return base64.b64encode(out.getvalue()).decode()


async def verified_report(engine, args: dict) -> ToolOutcome:
    job, kind = args["job_id"], args["report_kind"]
    if kind == "status_report":
        data = await engine.job_state(job)
        return _render(job, kind, args.get("format", "json"), data, [], False)

    rows = await engine.store.read(lambda c: c.execute(
        "SELECT node_id, status, output_ref FROM dag_nodes WHERE job_id=? ORDER BY node_id", (job,),
    ).fetchall())
    blobs = engine.store.blobs
    outputs = {node: (status, json.loads(blobs.get(ref))) for node, status, ref in rows if ref}
    quotes = {node: out for node, out in outputs.items() if node.startswith("quote:") and "compliance" in out[1]}
    citations = {}
    used = {}
    if kind in {"bid_tab", "award_packet"} and "level_bids" in outputs:
        bid_status, bid = outputs["level_bids"]
        used["level_bids"] = bid_status, bid["result"]
        citations.update({item["citation_id"]: item for item in bid["citations"]})
    if kind == "award_packet" and "recommend" in outputs:
        used["recommend"] = outputs["recommend"]
    required_evidence = set()
    unsupported = 0
    quote_results = {}
    succeeded_vendors: set[str] = set()
    reasons: list[str] = []
    flags: list[str] = []
    for node, (status, value) in quotes.items():
        quote_env = json.loads(blobs.get(value["result_ref"]))
        quote = quote_env["result"]
        quote_results[quote["vendor_id"]] = quote
        if status == "SUCCEEDED":
            succeeded_vendors.add(quote["vendor_id"])
        for citation in quote_env["citations"] + value.get("compliance_citations", []):
            citations[citation["citation_id"]] = citation
        if kind == "compliance_matrix":
            compliance = value["compliance"]
            used[node] = status, compliance
            unsupported += sum(
                not finding.get("spec_citation_id") or
                (finding.get("offered") is not None and not finding.get("vendor_citation_ids"))
                for finding in compliance["findings"]
            )
        if kind == "risk_register":
            risk_node = node.replace("quote:", "schedule_risk:", 1)
            forecast_status, forecast = outputs.get(risk_node, (None, {}))
            if "schedule" in forecast:
                lead = quote["lead_time"]
                unsupported += not bool(lead.get("citation_id"))
                used[node] = forecast_status, {"forecast": forecast["schedule"], "quoted_lead_time": lead}
            else:
                unsupported += 1
                reasons.append(f"vendor {quote['vendor_id']} is quoted but has no schedule forecast ({risk_node})")
    if "level_bids" in used:
        tabbed = {row["vendor_id"] for row in used["level_bids"][1]["bid_tab"]}
        for vendor in sorted(succeeded_vendors - tabbed):
            unsupported += 1
            reasons.append(f"vendor {vendor} has a succeeded quote but is missing from the bid tab")
        for row in used["level_bids"][1]["bid_tab"]:
            quote = quote_results.get(row["vendor_id"])
            if quote is None:
                unsupported += 1
                continue
            printed = quote["printed_total"]
            lines = quote["line_items"]
            for item in [printed, *lines]:
                if item.get("citation_id"):
                    required_evidence.add(item["citation_id"])
                    if not _supports_amount(citations.get(item["citation_id"]), item["amount"]):
                        unsupported += 1
                        reasons.append(f"vendor {row['vendor_id']} amount {item['amount']} is not supported by its cited text")
                else:
                    unsupported += 1
            if row["arithmetic_delta"]:
                flags.append(f"vendor {row['vendor_id']} printed total differs from its line-item sum by "
                             f"{row['arithmetic_delta']} (arithmetic_delta; surfaced, not blocking)")
            line_sum = sum(item["amount"] for item in lines)
            unsupported += row["printed_total"] != printed["amount"]
            unsupported += row["line_item_sum"] != line_sum
            unsupported += row["arithmetic_delta"] != line_sum - printed["amount"]
            unsupported += row["leveled_total"] != line_sum + sum(adder["amount"] for adder in row["adders"])
            unsupported += sum(not adder["citation_ids"] for adder in row["adders"])
        if "recommend" in used:
            rec = used["recommend"][1]
            if rec.get("recommended_vendor"):
                rows_by_vendor = {row["vendor_id"]: row for row in used["level_bids"][1]["bid_tab"]}
                selected = rows_by_vendor.get(rec["recommended_vendor"], {})
                unsupported += selected.get("leveled_total") != rec["recommended_total_usd"]
    if not used:
        raise ToolFailure("NOT_FOUND", f"No {kind} outputs are available", job_id=job)
    data = {node: value for node, (_, value) in used.items()}
    unready = any(status not in {"SUCCEEDED", "SATISFIED"} for status, _ in [*used.values(), *quotes.values()])
    referenced = _citation_ids(data) | required_evidence
    missing = referenced - citations.keys()
    selected = [citations[cid] for cid in sorted(referenced & citations.keys())]
    parsed_refs = {ref for _, value in quotes.values() for ref in value.get("parsed_doc_refs", [])}
    for name in ("spec", "allowances"):
        if name in outputs:
            parsed_refs.add(outputs[name][1]["result_ref"])
    sources = {}
    for ref in sorted(parsed_refs):
        doc = load_parsed_document(blobs, ref)
        sources[doc["artifact_id"]] = SourceSet([doc])
    tracked = [{**citation, "verified": _verified(citation, blobs, sources)} for citation in selected]
    return _render(job, kind, args.get("format", "json"), data, tracked, unready, len(missing) + unsupported, reasons, flags)


def _render(job: str, kind: str, fmt: str, raw: dict, citations: list[dict], stale: bool,
            missing: int = 0, reasons: list[str] | None = None, flags: list[str] | None = None) -> ToolOutcome:
    data = _without_nulls(raw)
    evidence = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)
    markdown = f"# {kind.replace('_', ' ').title()}\n\n```json\n{evidence}\n```\n"
    failures = missing + sum(not item["verified"] for item in citations)
    failures += len(unsupported_numbers(markdown, evidence))
    body = {"format": fmt}
    if fmt == "json":
        body["data"] = data
    elif fmt == "markdown":
        body["markdown"] = markdown
    else:
        body["pdf_b64"] = _pdf(markdown)
    return ToolOutcome(result={"report_kind": kind, "is_final": not stale and failures == 0, "stale": stale,
                               "body": body, "unverified_claims": failures}, citations=citations, job_id=job,
                       warnings=([{"code": "REPORT_INCOMPLETE", "message": reason[:400]} for reason in reasons or []]
                                 + [{"code": "ARITHMETIC_DELTA", "message": flag[:400]} for flag in flags or []]) or None)
