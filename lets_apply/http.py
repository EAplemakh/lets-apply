"""Read-only HTTP with one IP-pinned connection pool per API domain."""

import asyncio
import re
import socket
from collections.abc import Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address

import httpx

HOST = "himalayas.app"
HN_HOST = "hacker-news.firebaseio.com"
HN_LIMIT = 4
PYTHON_URL = "https://www.python.org/jobs/feed/rss/"
XML_TYPES = ("application/rss+xml", "application/atom+xml", "application/xml", "text/xml")
MAX_BYTES = 2 * 1024 * 1024


class SourceError(Exception):
    def __init__(self, reason: str, retry_after: int = 0) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class ResponseError(SourceError):
    def __init__(self, status: int, retry_after: int) -> None:
        super().__init__(f"HTTP {status}", retry_after)
        self.status = status


async def resolve(host: str) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ip_address(str(record[4][0])) for record in records]
    if not addresses or any(
        not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in str(ip) for ip in addresses
    ):
        raise SourceError("DNS")
    # Prefer IPv4 where IPv6 is advertised but not routed.
    return str(min(addresses, key=lambda ip: ip.version))


class PublicTransport(httpx.AsyncHTTPTransport):
    def __init__(self, host: str, limit: int, feeds: Iterable[httpx.URL] = ()) -> None:
        super().__init__(trust_env=False, limits=httpx.Limits(max_connections=limit))
        self.host = host
        self.feeds = frozenset(feeds)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (
            url.scheme != "https"
            or url.host != self.host
            or url.port is not None
            or url.userinfo
            or request.method != "GET"
            or not (
                url in self.feeds
                or (self.host == HOST and url.path.startswith("/jobs/api/"))
                or (
                    self.host == HN_HOST
                    and re.fullmatch(r"/v0/(?:user/whoishiring|item/[1-9][0-9]*)\.json", url.path)
                )
            )
        ):
            raise SourceError("URL")
        # Connect to the validated literal without another DNS lookup. Keep the original
        # Host header and use the domain for SNI and certificate verification.
        request.url = url.copy_with(host=await resolve(self.host))
        request.headers["Host"] = self.host
        request.extensions["sni_hostname"] = self.host
        return await super().handle_async_request(request)


def client(
    transport: httpx.AsyncBaseTransport | None = None, *, feeds: Iterable[str] = (PYTHON_URL,)
) -> httpx.AsyncClient:
    mounts = {}
    if not transport:
        urls = {httpx.URL(url) for url in feeds}
        for host in {HN_HOST, *(url.host for url in urls)}:
            limit = HN_LIMIT if host == HN_HOST else 1
            mounts[f"https://{host}"] = PublicTransport(host, limit, urls)
    return httpx.AsyncClient(
        base_url=f"https://{HOST}/jobs/api/",
        transport=transport or PublicTransport(HOST, 2),
        mounts=mounts,
        timeout=httpx.Timeout(10, connect=5),
        follow_redirects=False,
        trust_env=False,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )


def retry_seconds(value: str, now: datetime) -> int:
    if value.isascii() and value.isdigit() and len(value) <= 10:
        return int(value)
    try:
        until = parsedate_to_datetime(value)
        return max(0, int((until - now).total_seconds()) + 1)
    except (ValueError, TypeError, OverflowError):
        return 0


async def read_json(
    http: httpx.AsyncClient, path: str, params: dict[str, str] | None = None
) -> bytes:
    data, _ = await read_bytes(http, path, params=params)
    assert data is not None
    return data


async def read_bytes(
    http: httpx.AsyncClient,
    path: str,
    *,
    params: dict[str, str] | None = None,
    types: tuple[str, ...] = ("application/json",),
    validators: dict[str, str] | None = None,
    max_bytes: int = MAX_BYTES,
) -> tuple[bytes | None, httpx.Headers]:
    headers = {"Accept": ", ".join(types), **(validators or {})}
    async with (
        asyncio.timeout(25),
        http.stream(
            "GET", path, params=params, headers=headers, follow_redirects=False
        ) as response,
    ):
        if response.status_code == 304 and validators:
            return None, response.headers
        if response.status_code != 200:
            delay = retry_seconds(response.headers.get("retry-after", ""), datetime.now(UTC))
            raise ResponseError(response.status_code, delay)
        if response.headers.get("content-type", "").split(";")[0].strip().lower() not in types:
            raise SourceError("Content-Type")
        # Refuse compressed payloads even if the server ignores Accept-Encoding.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise SourceError("Content-Encoding")
        data = bytearray()
        async for part in response.aiter_bytes():
            if len(data) + len(part) > max_bytes:
                raise SourceError("size")
            data.extend(part)
        return bytes(data), response.headers
