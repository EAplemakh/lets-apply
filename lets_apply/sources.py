"""Network adapters read their own checkpoint before fetching a batch."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import httpx

from . import feeds, himalayas, hn
from .collection import Batch
from .store import Store


@dataclass(frozen=True)
class Source:
    name: str
    interval: int
    collect: Callable[[Store, httpx.AsyncClient, datetime], Awaitable[Batch]]
    feed_url: str | None = None


async def search_himalayas(store: Store, http: httpx.AsyncClient, now: datetime) -> Batch:
    return await himalayas.collect(http, now, await store.recheck(himalayas.SOURCE, now))


async def search_hn(store: Store, http: httpx.AsyncClient, now: datetime) -> Batch:
    state = await store.source_state(hn.SOURCE)
    bookmarks = await store.bookmarks(hn.SOURCE, now)
    return await hn.collect(http, now, state.cursor if state else None, bookmarks)


def feed_source(feed: feeds.Feed) -> Source:
    async def search(store: Store, http: httpx.AsyncClient, now: datetime) -> Batch:
        state = await store.source_state(feed.name)
        return await feeds.collect(feed, http, now, state.cursor if state else None)

    return Source(feed.name, feed.minutes * 60, search, feed.url)


HIMALAYAS = Source(himalayas.SOURCE, 3600, search_himalayas)
HN = Source(hn.SOURCE, hn.INTERVAL, search_hn)
PYTHON = feed_source(feeds.PYTHON)
SOURCES = (HIMALAYAS, HN, PYTHON)
