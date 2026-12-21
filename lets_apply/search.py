"""Independent search schedules and a cancellable Telegram outbox worker."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .bot import keyboard, overview, render
from .http import SourceError
from .models import Outcome
from .sources import HIMALAYAS, SOURCES, Source
from .store import Store

log = logging.getLogger(__name__)


async def search_once(
    store: Store, http: httpx.AsyncClient, now: datetime | None = None, source: Source = HIMALAYAS
) -> None:
    started = now or datetime.now(UTC)
    try:
        batch = await source.collect(store, http, started)
        await store.complete_search(source.name, batch, now or datetime.now(UTC), source.interval)
    except Exception as exc:
        # Never log response bodies, validation inputs or request URLs.
        error = str(exc) if isinstance(exc, SourceError) else type(exc).__name__
        delay = exc.retry_after if isinstance(exc, SourceError) else 0
        log.warning("%s: %s", source.name, error)
        await store.failed(source.name, now or datetime.now(UTC), error, delay)


async def deliver_one(store: Store, bot: Bot, now: datetime) -> bool:
    if digest := await store.take_digest(now):
        source, items = digest
        body, markup = overview(
            items, f"{source} · первый обход · за последние сутки на момент сбора"
        )
        try:
            await bot.send_message(store.owner_id, body, reply_markup=markup)
        except TelegramRetryAfter as exc:
            await store.retry_digest(source, items, now + timedelta(seconds=exc.retry_after))
            await asyncio.sleep(exc.retry_after)
        except Exception as exc:
            log.warning("Telegram digest: %s", type(exc).__name__)
        return True
    delivery = await store.claim(now)
    if not delivery:
        return False
    item, message_id = delivery
    retry = 0
    status = "sent"
    try:
        if message_id is not None:
            if item.snapshot.result.outcome == Outcome.HIDE:
                await bot.edit_message_text(
                    "Заказ больше не входит в подборку.",
                    chat_id=store.owner_id,
                    message_id=message_id,
                )
            else:
                await bot.edit_message_text(
                    render(item),
                    chat_id=store.owner_id,
                    message_id=message_id,
                    reply_markup=keyboard(item),
                )
        else:
            message = await bot.send_message(
                store.owner_id, render(item), reply_markup=keyboard(item)
            )
            message_id = message.message_id
    except TelegramRetryAfter as exc:
        status, retry = "pending", exc.retry_after
    except (TelegramBadRequest, TelegramForbiddenError):
        status = "failed"
    except Exception as exc:
        # Telegram may already have accepted the send. Never blindly replay it.
        status = "unknown"
        log.warning("Telegram: %s", type(exc).__name__)
    await store.finish(item.id, status, message_id, now + timedelta(seconds=retry))
    if retry:
        await asyncio.sleep(retry)
    return True


async def poll_source(
    store: Store, http: httpx.AsyncClient, ready: asyncio.Event, source: Source
) -> None:
    while True:
        try:
            now = datetime.now(UTC)
            state = await store.source_state(source.name)
            if not state or state.due <= now.timestamp():
                await search_once(store, http, source=source)
                ready.set()
                continue
            await asyncio.sleep(max(1, state.due - now.timestamp()))
        except Exception as exc:
            log.warning("Search: %s", type(exc).__name__)
            await asyncio.sleep(60)


async def send_pending(store: Store, bot: Bot, ready: asyncio.Event) -> None:
    while True:
        try:
            ready.clear()
            await store.expire(datetime.now(UTC))
            if await deliver_one(store, bot, datetime.now(UTC)):
                await asyncio.sleep(1)
                continue
            try:
                await asyncio.wait_for(ready.wait(), timeout=60)
            except TimeoutError:
                pass
        except Exception as exc:
            log.warning("Outbox: %s", type(exc).__name__)
            await asyncio.sleep(30)


@asynccontextmanager
async def background(
    store: Store, http: httpx.AsyncClient, bot: Bot, sources: tuple[Source, ...] = SOURCES
) -> AsyncIterator[None]:
    await store.recover()
    ready = store.ready
    async with asyncio.TaskGroup() as group:
        searches = [
            group.create_task(poll_source(store, http, ready, source)) for source in sources
        ]
        sender = group.create_task(send_pending(store, bot, ready))
        try:
            yield
        finally:
            for search in searches:
                search.cancel()
            sender.cancel()
