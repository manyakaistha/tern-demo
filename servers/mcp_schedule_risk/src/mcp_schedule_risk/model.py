"""Load the Monte Carlo model: the packaged scenario fixture, or a ``sha256:`` blob holding a scenario-shaped subset
(``{"schedule_model": {...}, "vendors": [{"vendor_id", "history": {"mean_slip_weeks"}}]}``) from the shared BlobStore."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure

from mcp_schedule_risk.fixture import load_scenario
from mcp_schedule_risk.montecarlo import ScheduleModel

DEFAULT_MODEL = "scenario_alpha"


def load_model(model_ref: str | None, *, fixture: str | Path | None, blobs: BlobStore) -> ScheduleModel:
    if model_ref in (None, DEFAULT_MODEL):
        return ScheduleModel.from_scenario(load_scenario(fixture))
    if model_ref.startswith("sha256:"):
        try:
            doc = json.loads(blobs.get(model_ref))
            return ScheduleModel.from_scenario(doc)
        except FileNotFoundError as e:
            raise ToolFailure("NOT_FOUND", f"model_ref {model_ref} is not in the blob store") from e
        except (ValueError, KeyError, TypeError) as e:
            raise ToolFailure("INVALID_INPUT", f"model_ref {model_ref} is not a scenario-shaped schedule model: {e!r}") from e
    raise ToolFailure("INVALID_INPUT", f"unknown model_ref {model_ref!r}: use 'scenario_alpha' or a sha256: artifact id")


# ---------------------------------------------------------------------------------------------- R-56 prior band
PRIOR_SLIP_FACTOR = 2.0          # a vendor with no history is assumed twice as slippy as the worst vendor in the model
PRIOR_SLIP_FLOOR_WEEKS = 4.0     # ...and never below this
PRIOR_SOURCE = (f"pooled_model_prior: mean_slip_weeks = max(model vendor histories) x {PRIOR_SLIP_FACTOR:g} "
                f"(floor {PRIOR_SLIP_FLOOR_WEEKS:g} wk); not vendor history")


def prior_model(model: ScheduleModel, vendor_id: str, seed: int | None) -> tuple[ScheduleModel, int]:
    """A model in which ``vendor_id`` has the explicit prior slip. Known vendors' RNG streams are untouched (the new
    vendor is appended, not sorted in); the seed is offset by a stable digest of the id so two different unknown
    vendors do not share one random stream. Returns ``(model, seed)``."""
    slip = max([PRIOR_SLIP_FLOOR_WEEKS, *(PRIOR_SLIP_FACTOR * s for s in model.mean_slip_weeks.values())])
    ids = model.vendor_ids if vendor_id in model.vendor_ids else (*model.vendor_ids, vendor_id)
    derived = replace(model, vendor_ids=ids, mean_slip_weeks={**model.mean_slip_weeks, vendor_id: slip})
    offset = int(hashlib.sha256(vendor_id.encode()).hexdigest()[:6], 16)
    return derived, (model.seed if seed is None else seed) + offset
