"""What a ``quote_ref`` blob is (the contracts leave this open, so it is pinned here and listed in the handback).

``quote_ref`` -> ``sha256:`` of canonical JSON that is ONE of:

1. the full ``extract_quote`` ENVELOPE (``{"schema_version", "result": QuoteExtraction, "citations": [...], ...}``)
   -> level_bids / diff_revisions can re-emit the citation objects behind every ``cit_`` id;
2. a bare ``QuoteExtraction`` (citation ids are then passed through but cannot be resolved; a warning says so);
3. a TAGGED record ``{"vendor_id": "V-X", "disposition": "NOT_PREQUALIFIED"|"NO_BID"|"LATE"|"INCOMPLETE",
   "quote": <1 or 2, optional>}``: the triage/no-bid decision from the system of record. The disposition decides
   ``excluded[]``; a quote inside it is never leveled or ranked.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure
from amber_schemas.validate import _def_validator
from amber_specialist_common.blobio import get_json
from jsonschema.exceptions import ValidationError

DISPOSITIONS = ("NO_BID", "NOT_PREQUALIFIED", "LATE", "INCOMPLETE")


@dataclass
class QuoteRecord:
    ref: str
    vendor_id: str
    quote: dict[str, Any] | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    disposition: str | None = None

    @property
    def rev(self) -> str:
        return self.quote["rev"] if self.quote else ""


def _unwrap(obj: dict[str, Any], ref: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if "schema_version" in obj and "result" in obj:
        if obj.get("status") == "ERROR":
            raise ToolFailure("INVALID_INPUT", f"{ref} is an ERROR envelope, not a quote")
        return obj["result"], list(obj.get("citations", []))
    return obj, []


def load_quote_record(store: BlobStore, ref: str) -> QuoteRecord:
    obj = get_json(store, ref, "quote")
    if not isinstance(obj, dict):
        raise ToolFailure("INVALID_INPUT", f"{ref} is not a JSON object")
    if "disposition" in obj:
        if obj["disposition"] not in DISPOSITIONS or not isinstance(obj.get("vendor_id"), str):
            raise ToolFailure("INVALID_INPUT", f"{ref}: tagged record needs vendor_id and disposition in {DISPOSITIONS}")
        rec = QuoteRecord(ref, obj["vendor_id"], disposition=obj["disposition"])
        if "quote" in obj:
            rec.quote, rec.citations = _unwrap(obj["quote"], ref)
        return rec
    q, cits = _unwrap(obj, ref)
    try:
        _def_validator("QuoteExtraction").validate(q)
    except ValidationError as e:
        raise ToolFailure("INVALID_INPUT", f"{ref} is not a QuoteExtraction: {e.message}") from None
    return QuoteRecord(ref, q["vendor_id"], quote=q, citations=cits)
