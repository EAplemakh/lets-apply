"""Independent search schedules and a cancellable Telegram outbox worker."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .application_bot import reminder
from .bot import keyboard, overview, render
from .http import SourceError
from .models import Outcome
from .sources import HIMALAYAS, SOURCES, Source
from .store import Store

log = logging.getLogger(__name__)


async def search_once(
    store: Store, http: httpx.AsyncClient, now: datetime | None = None, source: Source = HIMALAYAS
) -> None:
    started = now or store.clock()
    try:
        batch = await source.collect(store, http, started)
        await store.complete_search(source.name, batch, now or store.clock(), source.interval)
    except Exception as exc:
        # Never log response bodies, validation inputs or request URLs.
        error = str(exc) if isinstance(exc, SourceError) else type(exc).__name__
        delay = exc.retry_after if isinstance(exc, SourceError) else 0
        log.warning("Search: %s", type(exc).__name__)
        await store.failed(source.name, now or store.clock(), error, delay)


async def deliver_one(store: Store, bot: Bot, now: datetime) -> bool:
    delivery = await store.claim(now)
    if not delivery:
        return False
    notice = delivery.notice
    message_id = notice.message_id
    retry = 0
    status = "sent"
    try:
        if notice.kind == "digest":
            body, markup = overview(
                delivery.items, f"{notice.key} · первый обход · за последние сутки на момент сбора"
            )
        elif delivery.event:
            body, markup = reminder(delivery.items[0], delivery.event)
        else:
            (item,) = delivery.items
            if item.snapshot.result.outcome == Outcome.HIDE:
                body, markup = "Заказ больше не входит в подборку.", None
            else:
                body, markup = render(item), keyboard(item)
        if message_id is not None:
            await bot.edit_message_text(
                body, chat_id=store.owner_id, message_id=message_id, reply_markup=markup
            )
        else:
            message = await bot.send_message(store.owner_id, body, reply_markup=markup)
            message_id = message.message_id
    except TelegramRetryAfter as exc:
        status, retry = "pending", exc.retry_after
    except (TelegramBadRequest, TelegramForbiddenError):
        status = "failed"
    except Exception as exc:
        # Telegram may already have accepted the send. Never blindly replay it.
        status = "unknown"
        log.warning("Telegram: %s", type(exc).__name__)
    await store.finish(notice, status, message_id, now + timedelta(seconds=retry))
    if retry:
        await asyncio.sleep(retry)
    return True


async def poll_source(
    store: Store, http: httpx.AsyncClient, ready: asyncio.Event, source: Source
) -> None:
    while True:
        try:
            now = store.clock()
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
            await store.expire(store.clock())
            if await deliver_one(store, bot, store.clock()):
                await asyncio.sleep(1)
                continue
            try:
                timeout = await store.next_wakeup(store.clock())
                await asyncio.wait_for(ready.wait(), timeout=timeout)
            except TimeoutError:
                pass
        except Exception as exc:
            log.warning("Outbox: %s", type(exc).__name__)
            await asyncio.sleep(30)


async def cleanup(store: Store) -> None:
    while True:
        try:
            await store.expire(store.clock())
            await store.prune(store.clock())
        except Exception as exc:
            log.warning("Cleanup: %s", type(exc).__name__)
        await asyncio.sleep(3600)


@dataclass
class Workers:
    store: Store
    http: httpx.AsyncClient
    bot: Bot
    sources: tuple[Source, ...]
    group: asyncio.TaskGroup
    tasks: list[asyncio.Task[None]] = field(default_factory=list)

    async def start(self) -> None:
        if self.tasks or await self.store.stopped():
            return
        await self.store.recover()
        ready = self.store.ready
        for source in self.sources:
            self.tasks.append(
                self.group.create_task(poll_source(self.store, self.http, ready, source))
            )
        self.tasks.append(self.group.create_task(send_pending(self.store, self.bot, ready)))
        self.tasks.append(self.group.create_task(cleanup(self.store)))

    async def stop(self) -> None:
        # Even a request that was already in flight must finish unwinding before deletion.
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()


@asynccontextmanager
async def background(
    store: Store, http: httpx.AsyncClient, bot: Bot, sources: tuple[Source, ...] = SOURCES
) -> AsyncIterator[Workers]:
    async with asyncio.TaskGroup() as group:
        workers = Workers(store, http, bot, sources, group)
        await workers.start()
        try:
            yield workers
        finally:
            await workers.stop()
