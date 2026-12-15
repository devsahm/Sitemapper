# Sitemapper

Sitemapper is an HTTP API that lists the pages a website publishes in its sitemaps. Give it a domain. It reads `robots.txt` to find the sitemaps, follows sitemap indexes, unpacks gzipped files, and returns each page URL with its last-modified date.

## Run it

```bash
python -m venv venv
venv/bin/pip install -e ".[dev]"
venv/bin/uvicorn sitemapper.api:app --reload
```

Interactive docs are served at <http://localhost:8000/docs>.

## Endpoints

| Method and path | Returns |
| --- | --- |
| `GET /health` | `{"status": "ok"}` |
| `GET /v1/sitemaps?site=example.com` | The root sitemaps a site declares in `robots.txt`, or `/sitemap.xml` when it declares none. |
| `POST /v1/discover` | Matching page URLs, the sitemaps scanned, per-sitemap errors, and whether a limit cut the walk short. |
| `POST /v1/discover/stream` | The same walk as newline-delimited JSON, one event per line, sent while sitemaps load. |

Both `POST` endpoints take this body. Only `site` is required.

```json
{
  "site": "developer.mozilla.org",
  "sitemaps": [],
  "sitemap_contains": "en-us",
  "url_contains": "/docs/Web/",
  "modified_since": "2025-01-01",
  "limit": 1000,
  "max_sitemaps": 50
}
```

- `sitemaps` starts the walk from these URLs instead of reading `robots.txt`.
- `sitemap_contains` follows only the sitemaps in an index whose URL contains this text.
- `url_contains` returns only page URLs containing this text.
- `modified_since` returns only pages whose `<lastmod>` is at or after this time. Pages without a `<lastmod>` are dropped.
- `limit` caps the page URLs returned, up to 100,000.
- `max_sitemaps` caps the sitemap files fetched, up to 2,000.

Example:

```bash
curl -s localhost:8000/v1/discover -H 'content-type: application/json' \
  -d '{"site": "fastapi.tiangolo.com", "limit": 5}'
```

Response:

```json
{
  "site": "https://fastapi.tiangolo.com/",
  "roots": ["https://fastapi.tiangolo.com/sitemap.xml"],
  "count": 2,
  "urls": [
    {"url": "https://fastapi.tiangolo.com/", "lastmod": null, "sitemap": "https://fastapi.tiangolo.com/sitemap.xml"},
    {"url": "https://fastapi.tiangolo.com/about/", "lastmod": null, "sitemap": "https://fastapi.tiangolo.com/sitemap.xml"}
  ],
  "sitemaps": [{"sitemap": "https://fastapi.tiangolo.com/sitemap.xml", "kind": "urlset", "entries": 158}],
  "errors": [],
  "truncated": {"reason": "url_limit", "unvisited_sitemaps": 0}
}
```

A sitemap that fails to load is listed in `errors`, and the walk continues. `truncated` is `null` when every matching URL was returned. Otherwise its `reason` is `url_limit` or `sitemap_limit`.

Stream events have a `type` of `url`, `sitemap`, `error`, or `truncated`.

```bash
curl -sN localhost:8000/v1/discover/stream -H 'content-type: application/json' \
  -d '{"site": "developer.mozilla.org", "sitemap_contains": "en-us"}'
```

## Configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `SITEMAPPER_API_KEY` | unset | When set, every `/v1` request must send it in an `X-API-Key` header. |
| `SITEMAPPER_USER_AGENT` | A desktop Chrome user agent | User agent sent to websites. |
| `SITEMAPPER_TIMEOUT` | `15` | Per-request timeout in seconds. |
| `SITEMAPPER_ALLOW_PRIVATE_HOSTS` | unset | Set to `1` to allow fetching private and loopback addresses, for local testing. |

## Limits and safety

- Sitemapper refuses to fetch any host that resolves to a private, loopback, or link-local address, including after a redirect. This stops callers from using the API to reach your internal network.
- A sitemap larger than 50 MB, compressed or not, is rejected. That is the protocol's own size cap.
- XML entities and network lookups inside documents are disabled.
- Sites behind bot protection, such as Crunchbase, answer with HTTP 403. The error appears in `errors` and the walk continues with the remaining sitemaps.

## Test

```bash
venv/bin/python -m pytest
```
