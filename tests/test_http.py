import asyncio
import socket
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from lets_apply.http import HOST, MAX_BYTES, SourceError, client, read_json, retry_seconds


@pytest.mark.parametrize(
    "target",
    [
        "https://127.0.0.1/search",
        "http://himalayas.app/",
        "https://himalayas.app:8443/",
        "https://evil.test/",
        "https://example@himalayas.app/",
    ],
)
async def test_origin_check_before_dns(monkeypatch, target):
    lookup = AsyncMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    async with client() as http:
        with pytest.raises(SourceError, match="URL"):
            await read_json(http, target)
    lookup.assert_not_called()


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:192.168.1.1",
    ],
)
async def test_reject_entire_mixed_answer(ip, monkeypatch):
    lookup = AsyncMock(return_value=[(0, 0, 0, "", (addr, 443)) for addr in ("8.8.8.8", ip)])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    async with client() as http:
        with pytest.raises(SourceError, match="DNS"):
            await read_json(http, "search")


async def test_pin_and_verify_original_host(monkeypatch):
    lookup = AsyncMock(return_value=[(0, 0, 0, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)

    async def transport(self, request):
        assert request.url.host == "8.8.8.8"
        assert request.extensions["sni_hostname"] == request.headers["host"] == HOST
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    async with client() as http:
        assert await read_json(http, "search") == b"{}"
    lookup.assert_awaited_once_with(HOST, 443, type=socket.SOCK_STREAM)


@pytest.mark.parametrize(
    "status,headers,reason",
    [
        (302, {"location": "https://localhost"}, "HTTP 302"),
        (200, {"content-type": "text/html"}, "Content-Type"),
        (200, {"content-type": "application/json", "content-encoding": "br"}, "Content-Encoding"),
        (200, {"content-type": "application/json"}, "size"),
    ],
)
async def test_stream_guards(status, headers, reason):
    calls = 0

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield bytes(MAX_BYTES)
            yield b"!"
            raise AssertionError("read past limit")

    def respond(request):
        nonlocal calls
        calls += 1
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=Stream())

    async with client(httpx.MockTransport(respond)) as http:
        with pytest.raises(SourceError, match=reason):
            await read_json(http, "search")
    assert calls == 1


def test_retry_delay():
    now = datetime(2026, 12, 21, tzinfo=UTC)
    assert retry_seconds("600", now) == 600
    assert retry_seconds("bad", now) == 0
    assert 60 <= retry_seconds(format_datetime(now + timedelta(minutes=1)), now) <= 61


async def test_two_domains_same_ip_separate_pools(monkeypatch):
    from lets_apply.http import HN_HOST

    lookup = AsyncMock(return_value=[(0, 0, 0, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    transports = {}

    async def transport(self, request):
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == request.extensions["sni_hostname"]
        transports[request.headers["host"]] = self
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    async with client() as http:
        await read_json(http, "search")
        await read_json(http, f"https://{HN_HOST}/v0/item/123.json")
        for path in ["user/someone.json", "item/0.json", "item/-2.json", "updates.json"]:
            with pytest.raises(SourceError, match="URL"):
                await read_json(http, f"https://{HN_HOST}/v0/{path}")
    assert transports[HOST] is not transports[HN_HOST]
    assert lookup.await_count == 2
