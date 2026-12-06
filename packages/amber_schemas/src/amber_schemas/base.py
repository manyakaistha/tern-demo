"""Base class for every generated contract model (datamodel-codegen --base-class).

Why it exists (blueprint E-48, found by the smoke test): MCPServer serializes tool results with
``model_dump(mode="json", by_alias=True)`` and no ``exclude_none``, so unset optional fields
reach clients as ``null`` and fail the JSON Schema. ``AmberBase`` drops ``None`` **only for
fields that are not required**. Required-but-nullable fields (``replay_audit_trace_out.next_seq``)
must keep their explicit ``null``; dropping them would break the contract the other way.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, SerializationInfo, model_serializer


class AmberBase(BaseModel):
    @model_serializer(mode="wrap")
    def _drop_unset_optional_nones(self, handler: Any, info: SerializationInfo) -> Any:
        data = handler(self)
        if not isinstance(data, dict):
            return data
        by_alias = bool(info.by_alias)
        for name, field in type(self).model_fields.items():
            if field.is_required():
                continue
            key = (field.serialization_alias or field.alias or name) if by_alias else name
            if key in data and data[key] is None:
                del data[key]
        return data
