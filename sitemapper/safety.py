import asyncio
import ipaddress
import socket

import httpx

from sitemapper.sitemaps import FetchError


class BlockedHost(FetchError):
    pass


async def ensure_public_host(host: str) -> None:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchError(f"cannot resolve {host}") from exc
    for *_, sockaddr in infos:
        address = ipaddress.ip_address(sockaddr[0].split("%")[0])
        if not address.is_global:
            raise BlockedHost(f"{host} resolves to non-public address {address}")


async def block_private_hosts(request: httpx.Request) -> None:
    """httpx request hook: runs for every request, redirects included, so a public URL cannot bounce inward."""
    await ensure_public_host(request.url.host)
