import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.test import Blueprint, build_environment
from test_himalayas import NOW, PROFILE, vacancy
from test_hn import TEXT, Feed, comment, story

from lets_apply import hn
from lets_apply.bot import create_dispatcher
from lets_apply.collection import Batch
from lets_apply.database import open_database
from lets_apply.http import HOST, client
from lets_apply.search import background, deliver_one, search_once
from lets_apply.sources import HIMALAYAS, HN
from lets_apply.store import Store

OWNER = 101
STEP = timedelta(minutes=15)


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "db.sqlite") as db:
        yield Store(db, OWNER, PROFILE)


async def test_rollover_and_saved_archive(store):
    feed = Feed(
        story(100, [101]),
        story(90, [91, 92], "November 2026"),
        comment(101),
        comment(91, 90),
        comment(92, 90),
    )
    async with client(httpx.MockTransport(feed)) as http:
        await search_once(store, http, NOW, HN)
        state = await store.source_state(HN.name)
        assert state.added == 3 and state.due == NOW.timestamp() + 900
        await store.mark(await store.find(HN.name, "91", NOW), "saved")
        feed.items[100]["kids"].append(102)
        feed.items[102] = comment(102)
        feed.items[110] = story(110, [111], "January 2027")
        feed.items[111] = comment(111, 110)
        feed.calls.clear()
        later = NOW.replace(year=2027, month=1, day=2)
        await search_once(store, http, later, HN)
        assert 91 in feed.calls and 92 not in feed.calls
        assert {i.snapshot.job.url.split("=")[-1] for i in await store.recent(HN.name, later)} == {
            "101",
            "102",
            "111",
        }
        assert len(await store.saved(later)) == 1
        feed.calls.clear()
        await search_once(store, http, later + STEP, HN)
        assert 91 not in feed.calls
        feed.items[91] = dict(id=91, deleted=True)
        end = later + timedelta(days=1)
        await search_once(store, http, end, HN)
        assert 91 in feed.calls
        assert not await store.saved(end)


async def test_restart_digest_notifications_and_deletion(tmp_path):
    path = tmp_path / "db.sqlite"
    feed = Feed(
        story(100, [101, 102]),
        comment(101),
        comment(102, text="Older | " + TEXT, time=int(NOW.timestamp()) - 86401),
    )
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 123
    async with open_database(path) as db, client(httpx.MockTransport(feed)) as http:
        store = Store(db, OWNER, PROFILE)
        await search_once(store, http, NOW, HN)
        assert not await deliver_one(Store(db, 202, PROFILE), bot, NOW)
    async with open_database(path) as db, client(httpx.MockTransport(feed)) as http:
        store = Store(db, OWNER, PROFILE)
        assert await deliver_one(store, bot, NOW)
        assert "за последние сутки" in bot.send_message.await_args.args[1]
        assert "Проверить · 1" in bot.send_message.await_args.args[1]
        feed.calls.clear()
        feed.items[100]["kids"] = [102, 101]
        await search_once(store, http, NOW, HN)
        assert feed.calls == [100]
        assert not await deliver_one(store, bot, NOW)
        feed.items[100]["kids"].append(103)
        feed.items[103] = comment(103)
        await search_once(store, http, NOW + STEP, HN)
        assert await deliver_one(store, bot, NOW + STEP)
        assert "Hacker News" in bot.send_message.await_args.args[1]
        feed.items[103]["text"] = TEXT.replace("10 hours", "13 hours")
        await search_once(store, http, NOW + 2 * STEP, HN)
        assert await deliver_one(store, bot, NOW + 2 * STEP)
        assert "13 ч/нед." in bot.edit_message_text.await_args.args[0]
        assert bot.edit_message_text.await_args.kwargs["message_id"] == 123
        feed.items[103] = dict(id=103, deleted=True)
        feed.items[100]["kids"].remove(103)
        await search_once(store, http, NOW + 3 * STEP, HN)
        assert await deliver_one(store, bot, NOW + 3 * STEP)
        assert "больше не входит" in bot.edit_message_text.await_args.args[0]
        assert not await deliver_one(store, bot, NOW + 3 * STEP)
        assert bot.send_message.await_count == 2


async def test_rate_limit_and_transaction_preserve_cursor(store):
    feed = Feed(story(100, [101]), comment(101))
    async with client(httpx.MockTransport(feed)) as http:
        await search_once(store, http, NOW, HN)
        first = await store.source_state(HN.name)
        feed.items[102] = comment(102)
        feed.items[100]["kids"].append(102)
        batch = await hn.collect(http, NOW + STEP, first.cursor)
        bad = replace(batch.postings[-1], external_id="")
        with pytest.raises(ValueError):
            await store.complete_search(
                HN.name, replace(batch, postings=batch.postings + [bad]), NOW + STEP
            )
        assert (await store.source_state(HN.name)).cursor == first.cursor
        assert not await store.find(HN.name, "102", NOW + STEP)

    async def api(request):
        if request.url.path.endswith("/102.json"):
            return httpx.Response(429, headers={"Retry-After": "1800"})
        return await feed(request)

    async with client(httpx.MockTransport(api)) as http:
        await search_once(store, http, NOW + STEP, HN)
    state = await store.source_state(HN.name)
    assert state.cursor == first.cursor and state.error == "HTTP 429"
    assert state.success == NOW.timestamp() and state.due == (NOW + STEP).timestamp() + 1800


async def test_partial_timeout_retry_sources_and_button(store, monkeypatch):
    feed = Feed(
        story(100, [101, 102, 103]),
        comment(101),
        comment(102, text="Full-time Python. Private"),
        comment(103),
    )
    monkeypatch.setattr(hn, "TIMEOUT", 0.1)
    cancelled = asyncio.Event()

    async def api(request):
        if request.url.path.endswith("/103.json"):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return await feed(request)

    async with client(httpx.MockTransport(api)) as http, asyncio.timeout(3):
        await search_once(store, http, NOW, HN)
    assert cancelled.is_set()
    state = await store.source_state(HN.name)
    assert state.errors == 1 and state.added == 2
    assert "Private" not in state.reasons
    await store.failed(HIMALAYAS.name, NOW, "HTTP 429", 3600)
    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    world.add_private_chat(world.add_user(id=202))
    async with build_environment(world, create_dispatcher(store)) as env:
        await env.user(202).send("/sources")
        assert not env.calls
        owner = env.user(OWNER)
        await owner.send("/sources")
        report = owner.chat.messages[-1].text
        for expected in [
            "Hacker News",
            "Himalayas",
            "Частичный сбор",
            "Обязательный полный день",
            "HTTP 429",
            "15:15",
            "16:00",
            "новых 2",
            "дублей 0",
        ]:
            assert expected in report
        assert "Private" not in report
        await owner.send("/start")
        overview = owner.chat.messages[-1]
        await owner.click(overview.reply_markup.inline_keyboard[0][0], message=overview)
        card = owner.chat.messages[-1]
        links = [b.url for row in card.reply_markup.inline_keyboard for b in row if b.url]
        assert links == ["https://news.ycombinator.com/item?id=101"]
    feed.calls.clear()
    async with client(httpx.MockTransport(feed)) as http:
        await search_once(store, http, NOW + timedelta(minutes=1), HN)
    assert sorted(feed.calls) == [100, 103]
    assert (await store.source_state(HN.name)).errors == 0


async def test_stalled_hn_does_not_block_himalayas_or_buttons_and_cancels(store):
    waiting, cancelled = asyncio.Event(), asyncio.Event()
    now = datetime.now(UTC)
    await store.complete_search(HIMALAYAS.name, Batch([]), now - timedelta(hours=2))
    feed = Feed(story(100, [101], f"{hn.MONTHS[now.month - 1]} {now.year}"))
    job = vacancy(expiryDate=int(now.timestamp()) + 86400)

    async def api(request):
        if request.url.host == HOST:
            await waiting.wait()
            jobs = [job] if request.url.params["page"] == "1" else []
            return httpx.Response(200, json={"jobs": jobs})
        if request.url.path.endswith("/101.json"):
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return await feed(request)

    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    async with (
        build_environment(world, create_dispatcher(store)) as env,
        client(httpx.MockTransport(api)) as http,
        asyncio.timeout(4),
    ):
        async with background(store, http, env.bot, (HIMALAYAS, HN)):
            owner = env.user(OWNER)
            card = await owner.chat.wait_for_message(lambda m: "Himalayas" in (m.text or ""))
            await owner.click(card.reply_markup.inline_keyboard[0][0], message=card)
            assert "Почему такой балл" in owner.chat.messages[-1].text
            assert not cancelled.is_set()
        assert cancelled.is_set()
        assert await store.source_state(HN.name) is None


async def test_digest_retry_after_and_uncertain_send(store, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    feed = Feed(story(100, [101]), comment(101))
    async with client(httpx.MockTransport(feed)) as http:
        await search_once(store, http, NOW, HN)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=OWNER, text="Example"), message="retry", retry_after=60
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert await deliver_one(store, bot, NOW)
    assert not await deliver_one(store, bot, NOW + timedelta(seconds=59))
    bot.send_message.side_effect = TimeoutError
    assert await deliver_one(store, bot, NOW + timedelta(seconds=60))
    assert not await deliver_one(store, bot, NOW + STEP)
    assert bot.send_message.await_count == 2
