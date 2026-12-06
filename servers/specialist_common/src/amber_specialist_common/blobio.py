"""Resolve ``sha256:`` refs through the frozen BlobStore, mapping failures to typed tool errors."""
from __future__ import annotations

import json
from typing import Any

from amber_connectors_sdk.blobs import BlobIntegrityError, BlobStore
from amber_connectors_sdk.tools import ToolFailure
from amber_schemas.validate import _def_validator
from jsonschema.exceptions import ValidationError


def get_json(store: BlobStore, ref: str, what: str = "blob") -> Any:
    try:
        raw = store.get(ref)
    except FileNotFoundError:
        raise ToolFailure("NOT_FOUND", f"{what} {ref} is not in the blob store") from None
    except (ValueError, BlobIntegrityError) as e:
        raise ToolFailure("INVALID_INPUT", f"{what} {ref}: {e}") from None
    try:
        return json.loads(raw)
    except ValueError as e:
        raise ToolFailure("INVALID_INPUT", f"{what} {ref} is not JSON: {e}") from None


def put_json(store: BlobStore, obj: Any) -> str:
    """Canonical, deterministic bytes (sorted keys); returns the ``sha256:`` ref."""
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return store.put_bytes(data)[0]


def email_as_document(email: dict[str, Any], ref: str) -> dict[str, Any]:
    """A ``ParsedEmail`` (parse_email output) viewed as a ParsedDocument: body blocks become units that keep their
    ``(message_id, char_start, char_end)`` so citations are real EMAIL_SPAN anchors. The parsed blob's own ref stands in
    for ``artifact_id`` (``ParsedEmail`` carries none)."""
    blocks = [{"block_id": b["block_id"], "page": 1, "bbox": [0.0, 0.0, 0.0, 0.0], "kind": "paragraph", "text": b["text"],
               "email": {"message_id": email["message_id"], "char_start": b["char_start"], "char_end": b["char_end"]}}
              for b in email["body_blocks"]]
    return {"artifact_id": ref, "page_count": 1, "blocks": blocks, "tables": [], "extraction": {"method": "email_mime"}}


def load_parsed_document(store: BlobStore, ref: str) -> dict[str, Any]:
    """A ``ParsedDocument`` or a ``ParsedEmail`` blob, validated against its contract, as one document shape."""
    doc = get_json(store, ref, "parsed document")
    if isinstance(doc, dict) and "body_blocks" in doc and "message_id" in doc:
        try:
            _def_validator("ParsedEmail").validate(doc)
        except ValidationError as e:
            raise ToolFailure("INVALID_INPUT", f"{ref} is not a ParsedEmail: {e.message}") from None
        return email_as_document(doc, ref)
    try:
        _def_validator("ParsedDocument").validate(doc)
    except ValidationError as e:
        raise ToolFailure("INVALID_INPUT", f"{ref} is not a ParsedDocument: {e.message}") from None
    return doc
