"""Authorized workspace usage and price catalog routes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from typing import Annotated

from amber_harness.clock import parse_iso
from amber_harness.telemetry import Pricing
from amber_harness.usage_report import observed_usage_models, usage_report
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from amberd.auth import USAGE_STATE, UsageAccess
from amberd.workspace_store import DEFAULT_PROJECT

Rate = Annotated[float, Field(ge=0, allow_inf_nan=False)]
ModelId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ModelPrices(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    input: Rate
    output: Rate
    cache_read: Rate
    cache_write: Rate | None = None
    cache_write_1h: Rate | None = None


class PriceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    models: dict[ModelId, ModelPrices] = Field(default_factory=dict)
    mappings: dict[ModelId, ModelId] = Field(default_factory=dict)
    reset: list[ModelId] = Field(default_factory=list)


def _error(status: int, code: str, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


class UsageApi:
    def __init__(self, api) -> None:
        self.api = api

    @property
    def base(self) -> Pricing:
        return self.api.engine.pricing or Pricing("unconfigured", {})

    async def report(self, request: Request) -> Response:
        access: UsageAccess | None = getattr(request.state, USAGE_STATE, None)
        if access is None:
            return _error(401, "UNAUTHORIZED", "Unauthorized")
        query = request.query_params

        def timestamp(key: str, default: datetime) -> datetime:
            if key not in query:
                return default
            parsed = parse_iso(query[key])
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)

        try:
            now = datetime.now(UTC)
            end = timestamp("to", now)
            start = timestamp("from", end - timedelta(days=7))
            if start > end:
                raise ValueError("from must be at or before the end of the window")
            bucket = query.get("bucket", "day")
            if bucket not in ("hour", "day"):
                raise ValueError("bucket must be hour or day")
        except (ValueError, OverflowError) as exc:
            return _error(422, "INVALID_INPUT", str(exc))
        project = self.api._project_param(request)
        scoped = access.projects is not None
        projects = access.projects if scoped else self.api.workspace.project_map(self.api.identity_store)
        return JSONResponse(await self.api.engine.store.read(lambda c: usage_report(
            c, base=self.base, tenant_id=access.tenant, start=start, end=end, bucket=bucket,
            projects=projects, project=project, default_project=DEFAULT_PROJECT, scoped=scoped,
            provider=query.get("provider"), model=query.get("model"),
        )))

    async def prices(self, request: Request) -> Response:
        access: UsageAccess | None = getattr(request.state, USAGE_STATE, None)
        if access is None:
            return _error(401, "UNAUTHORIZED", "Unauthorized")
        store = self.api.engine.store
        jobs = list(access.projects) if access.projects is not None else None
        if request.method in ("GET", "HEAD"):
            def read_prices(c):
                usage_models = observed_usage_models(c, jobs=jobs)
                return self.base.effective(c, access.tenant).catalog(usage_models, providers=usage_models)

            return JSONResponse(await store.read(read_prices))
        if not access.admin:
            return _error(403, "PERMISSION_DENIED", "price overrides require an administrator")
        try:
            update = PriceUpdate.model_validate(await request.json())

            def write_prices(c):
                updated = self.base.update(
                    c, access.tenant, access.actor,
                    models={model: value.model_dump() for model, value in update.models.items()},
                    mappings=update.mappings, reset=update.reset,
                )
                usage_models = observed_usage_models(c, jobs=jobs)
                return updated.catalog(usage_models, providers=usage_models)

            result = await store.tx(write_prices)
        except (JSONDecodeError, UnicodeError):
            return _error(422, "INVALID_INPUT", "invalid JSON price update")
        except ValidationError as exc:
            detail = exc.errors(include_url=False, include_context=False, include_input=False)[0]
            where = ".".join(map(str, detail["loc"]))
            return _error(422, "INVALID_INPUT", f"{where} {detail['msg']}".strip())
        except ValueError as exc:
            return _error(422, "INVALID_INPUT", str(exc))
        return JSONResponse(result)

    def routes(self) -> list[Route]:
        return [Route("/v1/usage", self.report), Route("/v1/usage/prices", self.prices, methods=["GET", "PUT"])]
