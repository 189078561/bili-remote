"""Authenticated automatic-pipeline API."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..naming.errors import NamingError
from ..naming.router import NamingRoute


class PipelineCreate(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    api_mode: Literal["auto", "web", "tv"] = "auto"
    scope: Literal["auto", "current", "season"] = "auto"


def create_router(runtime, *, authenticate, csrf):
    router = APIRouter(
        prefix="/api/v2/pipelines",
        route_class=NamingRoute,
        dependencies=[Depends(authenticate)],
    )

    @router.post("", dependencies=[Depends(csrf)])
    async def create(body: PipelineCreate, request: Request):
        owner = authenticate(request)
        run, created = await runtime.pipeline.create(
            body.url, api_mode=body.api_mode, scope=body.scope, owner=owner
        )
        return {**run, "created": created}

    @router.get("")
    def list_runs(
        limit: int = Query(30, ge=1, le=200),
        status: str | None = Query(None, max_length=20),
    ):
        if status and status not in {
            "queued",
            "parsing",
            "downloading",
            "finalizing",
            "needs_action",
            "ready",
            "failed",
            "cancelled",
        }:
            raise NamingError("invalid_status", "流水线状态无效", status=422)
        return {"items": runtime.pipeline.repository.list_runs(limit, status)}

    @router.get("/{identifier}")
    def read(identifier: str):
        run = runtime.pipeline.repository.get_run(identifier)
        if not run:
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        return run

    @router.post("/{identifier}/retry", dependencies=[Depends(csrf)])
    async def retry(identifier: str):
        return await runtime.pipeline.retry(identifier)

    @router.post("/{identifier}/cancel", dependencies=[Depends(csrf)])
    async def cancel(identifier: str):
        return await runtime.pipeline.cancel(identifier)

    @router.delete("/{identifier}", dependencies=[Depends(csrf)])
    async def delete(identifier: str):
        return await runtime.pipeline.delete(identifier)

    return router
