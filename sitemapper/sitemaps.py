import asyncio
import zlib
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import AsyncIterator, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree

# The sitemap protocol caps a single file at 50 MB uncompressed; this also defuses gzip bombs.
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
GZIP_MAGIC = b"\x1f\x8b"

_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class Page:
    url: str
    lastmod: datetime | None
    sitemap: str


@dataclass(frozen=True)
class SitemapScanned:
    sitemap: str
    kind: Literal["index", "urlset"]
    entries: int


@dataclass(frozen=True)
class SitemapFailed:
    sitemap: str
    error: str


@dataclass(frozen=True)
class Truncated:
    reason: Literal["url_limit", "sitemap_limit"]
    unvisited_sitemaps: int


Event = Page | SitemapScanned | SitemapFailed | Truncated


@dataclass(frozen=True)
class SitemapIndex:
    children: list[str]


@dataclass(frozen=True)
class UrlSet:
    pages: list[tuple[str, datetime | None]]


Document = SitemapIndex | UrlSet


@dataclass(frozen=True)
class Filters:
    sitemap_contains: str | None = None
    url_contains: str | None = None
    modified_since: datetime | None = None

    def accepts_child_sitemap(self, url: str) -> bool:
        return self.sitemap_contains is None or self.sitemap_contains in url

    def accepts_page(self, url: str, lastmod: datetime | None) -> bool:
        if self.url_contains is not None and self.url_contains not in url:
            return False
        if self.modified_since is not None:
            return lastmod is not None and lastmod >= self.modified_since
        return True


def parse_lastmod(text: str) -> datetime | None:
    text = text.strip()
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if len(text) == 10:
        value = datetime.combine(value.date(), time())
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _gunzip(data: bytes) -> bytes:
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = inflater.decompress(data, MAX_DOCUMENT_BYTES)
    if inflater.unconsumed_tail:
        raise FetchError("sitemap exceeds 50 MB uncompressed")
    return out


def parse_document(data: bytes) -> Document:
    if data[:2] == GZIP_MAGIC:
        data = _gunzip(data)
    root = etree.fromstring(data, _XML_PARSER)
    if root is None:
        raise FetchError("response is not XML")
    tag = etree.QName(root).localname
    if tag == "sitemapindex":
        locs = root.xpath("./*[local-name()='sitemap']/*[local-name()='loc']/text()")
        return SitemapIndex([loc.strip() for loc in locs if loc.strip()])
    if tag == "urlset":
        pages = []
        for node in root.xpath("./*[local-name()='url']"):
            loc = node.xpath("string(./*[local-name()='loc'])").strip()
            if loc:
                pages.append((loc, parse_lastmod(node.xpath("string(./*[local-name()='lastmod'])"))))
        return UrlSet(pages)
    raise FetchError(f"expected <urlset> or <sitemapindex>, got <{tag}>")


async def fetch(client: httpx.AsyncClient, url: str) -> bytes:
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise FetchError(f"HTTP {response.status_code}")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_DOCUMENT_BYTES:
                raise FetchError("response exceeds 50 MB")
        return bytes(body)


def parse_robots_sitemaps(robots_txt: str, base_url: str) -> list[str]:
    sitemaps = []
    for line in robots_txt.splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "sitemap" and value.strip():
            sitemaps.append(urljoin(base_url, value.strip()))
    return list(dict.fromkeys(sitemaps))


async def find_sitemaps(client: httpx.AsyncClient, site: str) -> list[str]:
    """Sitemaps declared in robots.txt, falling back to the conventional /sitemap.xml."""
    parts = urlsplit(site)
    origin = f"{parts.scheme}://{parts.netloc}"
    try:
        robots = (await fetch(client, f"{origin}/robots.txt")).decode("utf-8", "replace")
    except (httpx.HTTPError, FetchError):
        robots = ""
    return parse_robots_sitemaps(robots, origin) or [f"{origin}/sitemap.xml"]


async def _load(client: httpx.AsyncClient, url: str) -> Document | SitemapFailed:
    try:
        return parse_document(await fetch(client, url))
    except (httpx.HTTPError, FetchError, etree.XMLSyntaxError, zlib.error) as exc:
        return SitemapFailed(url, str(exc) or type(exc).__name__)


async def walk(
    client: httpx.AsyncClient,
    roots: list[str],
    filters: Filters,
    url_limit: int,
    sitemap_limit: int,
    concurrency: int = 5,
) -> AsyncIterator[Event]:
    """Breadth-first walk of sitemap indexes, yielding events as each batch of sitemaps loads."""
    queue = deque(dict.fromkeys(roots))
    seen = set(queue)
    fetched = 0
    emitted = 0
    while queue:
        if fetched >= sitemap_limit:
            yield Truncated("sitemap_limit", len(queue))
            return
        batch = [queue.popleft() for _ in range(min(concurrency, len(queue), sitemap_limit - fetched))]
        fetched += len(batch)
        documents = await asyncio.gather(*(_load(client, url) for url in batch))
        for url, document in zip(batch, documents):
            match document:
                case SitemapFailed():
                    yield document
                case SitemapIndex(children):
                    yield SitemapScanned(url, "index", len(children))
                    for child in children:
                        if child not in seen and filters.accepts_child_sitemap(child):
                            seen.add(child)
                            queue.append(child)
                case UrlSet(pages):
                    yield SitemapScanned(url, "urlset", len(pages))
                    for page_url, lastmod in pages:
                        if not filters.accepts_page(page_url, lastmod):
                            continue
                        if emitted >= url_limit:
                            yield Truncated("url_limit", len(queue))
                            return
                        emitted += 1
                        yield Page(page_url, lastmod, url)
