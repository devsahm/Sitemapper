import gzip
import json

import httpx
import pytest

from sitemapper.api import app, get_client
from sitemapper.safety import block_private_hosts

SITE = {
    "https://shop.test/robots.txt": b"User-agent: *\nSitemap: /sitemap_index.xml\n",
    "https://shop.test/sitemap_index.xml": b"""<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://shop.test/products.xml.gz</loc></sitemap>
  <sitemap><loc>https://shop.test/blog.xml</loc></sitemap>
  <sitemap><loc>https://shop.test/missing.xml</loc></sitemap>
</sitemapindex>""",
    "https://shop.test/products.xml.gz": gzip.compress(b"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://shop.test/p/1</loc><lastmod>2024-01-05</lastmod></url>
  <url><loc>https://shop.test/p/2</loc><lastmod>2025-06-01T10:00:00Z</lastmod></url>
  <url><loc>https://shop.test/p/3</loc></url>
</urlset>"""),
    "https://shop.test/blog.xml": b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://shop.test/blog/hello</loc><lastmod>2025-02-01</lastmod></url>
</urlset>""",
}


def site_transport(request: httpx.Request) -> httpx.Response:
    body = SITE.get(str(request.url))
    return httpx.Response(200, content=body) if body is not None else httpx.Response(404)


@pytest.fixture
async def api():
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(site_transport))
    app.dependency_overrides[get_client] = lambda: upstream
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as client:
        yield client
    app.dependency_overrides.clear()
    await upstream.aclose()


async def test_discovers_urls_across_nested_and_gzipped_sitemaps(api):
    response = await api.post("/v1/discover", json={"site": "shop.test"})

    body = response.json()
    assert response.status_code == 200
    assert body["roots"] == ["https://shop.test/sitemap_index.xml"]
    assert [u["url"] for u in body["urls"]] == [
        "https://shop.test/p/1",
        "https://shop.test/p/2",
        "https://shop.test/p/3",
        "https://shop.test/blog/hello",
    ]
    assert body["urls"][0]["lastmod"] == "2024-01-05T00:00:00Z"
    assert body["errors"] == [{"sitemap": "https://shop.test/missing.xml", "error": "HTTP 404"}]
    assert body["truncated"] is None


async def test_filters_by_sitemap_url_and_modification_time(api):
    response = await api.post(
        "/v1/discover",
        json={"site": "https://shop.test", "sitemap_contains": "products", "modified_since": "2025-01-01"},
    )

    assert [u["url"] for u in response.json()["urls"]] == ["https://shop.test/p/2"]


async def test_url_limit_truncates_and_says_so(api):
    body = (await api.post("/v1/discover", json={"site": "shop.test", "limit": 2})).json()

    assert body["count"] == 2
    assert body["truncated"]["reason"] == "url_limit"


async def test_sitemap_limit_stops_the_walk(api):
    body = (await api.post("/v1/discover", json={"site": "shop.test", "max_sitemaps": 1})).json()

    assert body["urls"] == []
    assert body["truncated"] == {"reason": "sitemap_limit", "unvisited_sitemaps": 3}


async def test_explicit_sitemaps_skip_robots(api):
    body = (
        await api.post("/v1/discover", json={"site": "shop.test", "sitemaps": ["https://shop.test/blog.xml"]})
    ).json()

    assert [u["url"] for u in body["urls"]] == ["https://shop.test/blog/hello"]


async def test_falls_back_to_sitemap_xml_without_robots(api):
    body = (await api.get("/v1/sitemaps", params={"site": "nosuch.test"})).json()

    assert body == {"site": "https://nosuch.test/", "sitemaps": ["https://nosuch.test/sitemap.xml"]}


async def test_stream_emits_ndjson_events(api):
    response = await api.post("/v1/discover/stream", json={"site": "shop.test", "url_contains": "/blog/"})

    events = [json.loads(line) for line in response.text.splitlines()]
    assert response.headers["content-type"] == "application/x-ndjson"
    assert [e["url"] for e in events if e["type"] == "url"] == ["https://shop.test/blog/hello"]
    assert {e["type"] for e in events} == {"url", "sitemap", "error"}


async def test_rejects_requests_without_the_configured_api_key(api, monkeypatch):
    monkeypatch.setattr("sitemapper.api.API_KEY", "s3cret")

    assert (await api.post("/v1/discover", json={"site": "shop.test"})).status_code == 401
    ok = await api.post("/v1/discover", json={"site": "shop.test"}, headers={"X-API-Key": "s3cret"})
    assert ok.status_code == 200


async def test_invalid_site_is_a_client_error(api):
    assert (await api.get("/v1/sitemaps", params={"site": "http://"})).status_code == 422


async def test_private_addresses_are_never_fetched():
    reached = []
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: reached.append(r.url) or httpx.Response(200)),
        event_hooks={"request": [block_private_hosts]},
    )
    app.dependency_overrides[get_client] = lambda: client
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as api:
        body = (await api.post("/v1/discover", json={"site": "http://127.0.0.1"})).json()
    app.dependency_overrides.clear()
    await client.aclose()

    assert reached == []
    assert "non-public address 127.0.0.1" in body["errors"][0]["error"]
