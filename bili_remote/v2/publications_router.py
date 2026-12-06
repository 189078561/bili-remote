"""Authenticated CookieCloud and PT publication API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from .cookiecloud import CookieCloudError
from .naming.errors import NamingError
from .naming.router import NamingRoute


class PublicationOptionsRequest(BaseModel):
    pipeline_id: str = Field(default="", max_length=64)


class PublicationCreateRequest(BaseModel):
    pipeline_id: str = Field(default="", max_length=64)
    torrent_build_id: int | None = None
    downloader_id: int | None = None
    title: str = Field(default="", max_length=300)
    subtitle: str = Field(default="", max_length=500)
    description: str = Field(default="", max_length=400_000)
    source_url: str = Field(default="", max_length=500)
    category: str = Field(default="", max_length=8)
    medium: str = Field(default="", max_length=8)
    video_codec: str = Field(default="", max_length=8)
    audio_codec: str = Field(default="", max_length=8)
    resolution: str = Field(default="", max_length=8)
    team: str = Field(default="", max_length=8)
    tags: list[str] = Field(default_factory=list, max_length=20)
    paused: bool | None = None


class PublicationResolveRequest(BaseModel):
    hdv_url: str = Field(default="", max_length=500)


class CookieCloudSiteCreateRequest(BaseModel):
    site: str = Field(max_length=80)
    nickname: str = Field(default="", max_length=80)
    base_url: str = Field(default="", max_length=500)


class CookieCloudSiteUpdateRequest(BaseModel):
    nickname: str | None = Field(default=None, max_length=80)
    base_url: str | None = Field(default=None, max_length=500)


def _cookiecloud_call(callback):
    try:
        return callback()
    except CookieCloudError as exc:
        raise NamingError(exc.code, exc.message, status=exc.status) from exc


def create_router(runtime, *, authenticate, csrf):
    router = APIRouter(
        prefix="/api/v2",
        route_class=NamingRoute,
        dependencies=[Depends(authenticate)],
    )

    @router.get("/cookiecloud/status")
    def cookiecloud_status():
        return runtime.cookiecloud.status()

    @router.post("/cookiecloud/sync", dependencies=[Depends(csrf)])
    def cookiecloud_sync():
        result = _cookiecloud_call(runtime.cookiecloud.sync)
        data = runtime.cookiecloud.status()
        data.update(result)
        return data

    @router.get("/cookiecloud/sites")
    def list_cookiecloud_sites():
        return _cookiecloud_call(runtime.cookiecloud.list_sites)

    @router.post("/cookiecloud/sites", dependencies=[Depends(csrf)], status_code=201)
    def create_cookiecloud_site(body: CookieCloudSiteCreateRequest):
        return _cookiecloud_call(
            lambda: runtime.cookiecloud.create_site(body.model_dump())
        )

    @router.patch(
        "/cookiecloud/sites/{site}", dependencies=[Depends(csrf)]
    )
    def update_cookiecloud_site(site: str, body: CookieCloudSiteUpdateRequest):
        return _cookiecloud_call(
            lambda: runtime.cookiecloud.update_site(site, body.model_dump())
        )

    @router.delete(
        "/cookiecloud/sites/{site}", dependencies=[Depends(csrf)]
    )
    def delete_cookiecloud_site(site: str):
        return _cookiecloud_call(lambda: runtime.cookiecloud.delete_site(site))

    @router.post("/pt/publish-options", dependencies=[Depends(csrf)])
    def publish_options(body: PublicationOptionsRequest):
        return runtime.publications.options(body.pipeline_id)

    @router.post("/pt/publications", dependencies=[Depends(csrf)], status_code=202)
    def create_publication(body: PublicationCreateRequest):
        data: dict[str, Any] = body.model_dump(exclude={"paused"})
        if body.paused is not None:
            data["paused"] = body.paused
        return runtime.publications.create(data)

    @router.get("/pt/publications")
    def list_publications(
        pipeline_id: str | None = Query(None, max_length=64),
        status: str | None = Query(None, max_length=32),
        site: str | None = Query(None, max_length=32),
        limit: int = Query(30, ge=1, le=200),
    ):
        return runtime.publications.list(
            pipeline_id=pipeline_id, status=status, site=site, limit=limit
        )

    @router.get("/pt/seeds")
    def list_seed_records(
        publication_id: int | None = Query(None, ge=1),
        limit: int = Query(50, ge=1, le=200),
    ):
        return runtime.publications.seed_records(
            publication_id=publication_id, limit=limit
        )

    @router.get("/pt/seeding-torrents")
    def list_seeding_torrents(limit: int = Query(200, ge=1, le=500)):
        return runtime.publications.seeding_torrents(limit=limit)

    @router.get("/pt/publications/{identifier}")
    def read_publication(identifier: int):
        return runtime.publications.get(identifier)

    @router.post("/pt/publications/{identifier}/retry", dependencies=[Depends(csrf)])
    def retry_publication(identifier: int):
        return runtime.publications.retry(identifier)

    @router.post(
        "/pt/publications/{identifier}/retry-seed", dependencies=[Depends(csrf)]
    )
    def retry_seed(identifier: int):
        return runtime.publications.retry_seed(identifier)

    @router.post("/pt/publications/{identifier}/resolve", dependencies=[Depends(csrf)])
    def resolve_publication(identifier: int, body: PublicationResolveRequest):
        return runtime.publications.resolve(identifier, body.model_dump())

    return router
