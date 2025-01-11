import dataclasses
import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, HttpUrl, ValidationError, field_validator

from sitemapper.safety import block_private_hosts
from sitemapper.sitemaps import (
    Event,
    Filters,
    Page,
    SitemapFailed,
    SitemapScanned,
    Truncated,
    find_sitemaps,
    walk,
)

API_KEY = os.environ.get("SITEMAPPER_API_KEY")
USER_AGENT = os.environ.get(
    "SITEMAPPER_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
ALLOW_PRIVATE_HOSTS = os.environ.get("SITEMAPPER_ALLOW_PRIVATE_HOSTS") == "1"
TIMEOUT_SECONDS = float(os.environ.get("SITEMAPPER_TIMEOUT", "15"))


def build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        timeout=TIMEOUT_SECONDS,
        limits=httpx.Limits(max_connections=20),
        headers={
            "user-agent": USER_AGENT,
            "accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-US,en;q=0.9",
        },
        event_hooks={"request": [] if ALLOW_PRIVATE_HOSTS else [block_private_hosts]},
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with build_client() as client:
        app.state.client = client
        yield


app = FastAPI(
    title="Sitemapper",
    version="1.0.0",
    summary="Discover every page a website publishes in its sitemaps.",
    lifespan=lifespan,
)


def get_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.client


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if API_KEY and not (x_api_key and secrets.compare_digest(x_api_key, API_KEY)):
        raise HTTPException(status_code=401, detail="missing or invalid X-API-Key header")


def _with_scheme(value: object) -> object:
    if isinstance(value, str) and "://" not in value:
        return f"https://{value}"
    return value


class DiscoverRequest(BaseModel):
    site: HttpUrl = Field(description="Website to discover, e.g. `example.com` or `https://example.com`.")
    sitemaps: list[HttpUrl] = Field(
        default_factory=list,
        description="Sitemap URLs to start from. Leave empty to read robots.txt, falling back to /sitemap.xml.",
    )
    sitemap_contains: str | None = Field(
        default=None, description="Only follow sitemaps listed in an index whose URL contains this text."
    )
    url_contains: str | None = Field(default=None, description="Only return page URLs containing this text.")
    modified_since: datetime | None = Field(
        default=None, description="Only return pages whose <lastmod> is at or after this time. Pages without one are dropped."
    )
    limit: int = Field(default=1000, ge=1, le=100_000, description="Maximum page URLs to return.")
    max_sitemaps: int = Field(default=50, ge=1, le=2000, description="Maximum sitemap files to fetch.")

    @field_validator("site", mode="before")
    @classmethod
    def default_https(cls, value: object) -> object:
        return _with_scheme(value)

    @field_validator("modified_since")
    @classmethod
    def assume_utc(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


class DiscoverResponse(BaseModel):
    site: str
    roots: list[str]
    count: int
    urls: list[Page]
    sitemaps: list[SitemapScanned]
    errors: list[SitemapFailed]
    truncated: Truncated | None


class SitemapsResponse(BaseModel):
    site: str
    sitemaps: list[str]


async def _roots(body: DiscoverRequest, client: httpx.AsyncClient) -> list[str]:
    if body.sitemaps:
        return [str(url) for url in body.sitemaps]
    return await find_sitemaps(client, str(body.site))


def _events(body: DiscoverRequest, client: httpx.AsyncClient, roots: list[str]) -> AsyncIterator[Event]:
    filters = Filters(body.sitemap_contains, body.url_contains, body.modified_since)
    return walk(client, roots, filters, url_limit=body.limit, sitemap_limit=body.max_sitemaps)


@app.get("/health", tags=["meta"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/sitemaps", response_model=SitemapsResponse, tags=["discovery"], dependencies=[Depends(require_api_key)])
async def list_sitemaps(
    site: str = Query(description="Website, e.g. `example.com`."),
    client: httpx.AsyncClient = Depends(get_client),
) -> SitemapsResponse:
    """The root sitemaps a site declares, without fetching them."""
    try:
        body = DiscoverRequest(site=site)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc
    return SitemapsResponse(site=str(body.site), sitemaps=await find_sitemaps(client, str(body.site)))


@app.post("/v1/discover", response_model=DiscoverResponse, tags=["discovery"], dependencies=[Depends(require_api_key)])
async def discover(body: DiscoverRequest, client: httpx.AsyncClient = Depends(get_client)) -> DiscoverResponse:
    """Walk the site's sitemaps and return the matching page URLs in one response."""
    roots = await _roots(body, client)
    result = DiscoverResponse(site=str(body.site), roots=roots, count=0, urls=[], sitemaps=[], errors=[], truncated=None)
    async for event in _events(body, client, roots):
        match event:
            case Page():
                result.urls.append(event)
            case SitemapScanned():
                result.sitemaps.append(event)
            case SitemapFailed():
                result.errors.append(event)
            case Truncated():
                result.truncated = event
    result.count = len(result.urls)
    return result


EVENT_TYPES: dict[type, Literal["url", "sitemap", "error", "truncated"]] = {
    Page: "url",
    SitemapScanned: "sitemap",
    SitemapFailed: "error",
    Truncated: "truncated",
}


def _ndjson(event: Event) -> str:
    payload = {"type": EVENT_TYPES[type(event)], **dataclasses.asdict(event)}
    return json.dumps(payload, default=lambda value: value.isoformat()) + "\n"


@app.post("/v1/discover/stream", tags=["discovery"], dependencies=[Depends(require_api_key)])
async def discover_stream(body: DiscoverRequest, client: httpx.AsyncClient = Depends(get_client)) -> StreamingResponse:
    """Same walk as /v1/discover, streamed as newline-delimited JSON events while sitemaps load."""
    roots = await _roots(body, client)

    async def lines() -> AsyncIterator[str]:
        async for event in _events(body, client, roots):
            yield _ndjson(event)

    return StreamingResponse(lines(), media_type="application/x-ndjson")
