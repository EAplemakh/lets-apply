import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.test import Blueprint, build_environment
from sqlalchemy import select
from test_himalayas import NOW, PROFILE, parse, vacancy

from lets_apply.bot import create_dispatcher
from lets_apply.collection import Batch
from lets_apply.database import Notice, open_database
from lets_apply.himalayas import SOURCE
from lets_apply.http import client
from lets_apply.search import background, deliver_one, search_once
from lets_apply.sources import HIMALAYAS, HN
from lets_apply.store import Store

OWNER = 101
LATER = NOW + timedelta(hours=1)


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "db.sqlite") as db:
        yield Store(db, OWNER, PROFILE)


def fake_api(jobs):
    def respond(request):
        return httpx.Response(200, json={"jobs": jobs if request.url.params["page"] == "1" else []})

    return client(httpx.MockTransport(respond))


async def notices(store):
    async with store.sessions() as session:
        return list(await session.scalars(select(Notice).where(Notice.owner_id == store.owner_id)))


async def test_slow_api_does_not_block_start_and_delivers(store):
    ready, release = asyncio.Event(), asyncio.Event()
    now = datetime.now(UTC)
    job = vacancy(expiryDate=int(now.timestamp()) + 86400)
    await store.complete_search(SOURCE, Batch([]), now - timedelta(hours=2))
    await store.complete_search(HN.name, Batch([]), now, HN.interval)

    async def api(request):
        ready.set()
        await release.wait()
        return httpx.Response(
            200, json={"jobs": [job] if request.url.params["page"] == "1" else []}
        )

    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    async with (
        build_environment(world, create_dispatcher(store)) as env,
        client(httpx.MockTransport(api)) as http,
        asyncio.timeout(5),
    ):
        owner = env.user(OWNER)
        async with background(store, http, env.bot, (HIMALAYAS, HN)):
            await ready.wait()
            await owner.send("/start")
            assert "Совпадений пока нет" in owner.chat.messages[-1].text
            release.set()
            card = await owner.chat.wait_for_message(lambda m: "Цена отклика" in (m.text or ""))
            assert "Himalayas · Проверить" in card.text and "Цена отклика неизвестна" in card.text
            assert "Вымышленный" not in card.text
            links = [b.url for row in card.reply_markup.inline_keyboard for b in row if b.url]
            assert links == [job["guid"], job["applicationLink"]]
            form = next(
                b
                for row in card.reply_markup.inline_keyboard
                for b in row
                if b.url == job["applicationLink"]
            )
            assert form.callback_data is None
            assert await store.applications() == []
            await owner.send("/start")
            overview = owner.chat.messages[-1]
            assert "Проверить · 1" in overview.text
            await owner.click(overview.reply_markup.inline_keyboard[0][0], message=overview)
            assert owner.chat.messages[-1].text == card.text
        assert [n.status for n in await notices(store)] == ["sent"]


async def test_initial_page_replay_restart_changes_and_expiry(tmp_path):
    path = tmp_path / "live.sqlite"
    jobs = [vacancy("baseline")]
    async with open_database(path) as db, fake_api(jobs) as http:
        store = Store(db, OWNER, PROFILE)
        await search_once(store, http, NOW)
        state = await store.source_state(SOURCE)
        assert state.success == NOW.timestamp() and state.due == LATER.timestamp()
        assert state.duplicates == 1
        assert not await notices(store)
        assert len(await store.recent(SOURCE, NOW)) == 1
        jobs.extend(
            [
                vacancy(
                    "ready",
                    description="10h/week. Free form. We pay Russian IE.",
                    locationRestrictions=["Russia"],
                ),
                vacancy("check"),
                vacancy("weak", title="Python", description="Remote."),
                vacancy("paid", description="Pay to apply."),
            ]
        )
        await search_once(store, http, LATER)
        assert len(await notices(store)) == 2

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 55
    async with open_database(path) as db, fake_api(jobs) as http:
        store = Store(db, OWNER, PROFILE)
        other = Store(db, 202, PROFILE)
        assert not await deliver_one(other, bot, LATER)
        assert not await other.recent(SOURCE, LATER)
        assert await deliver_one(store, bot, LATER)
        assert await deliver_one(store, bot, LATER)
        assert {c.args[1].splitlines()[0].split()[2] for c in bot.send_message.await_args_list} == {
            "Подходит",
            "Проверить",
        }
        later = LATER + timedelta(hours=1)
        await search_once(store, http, later)
        assert not await deliver_one(store, bot, later)
        jobs[2]["minSalary"] = 60
        await search_once(store, http, later)
        assert await deliver_one(store, bot, later)
        assert "60 USD/ч" in bot.edit_message_text.await_args.args[0]
        assert bot.send_message.await_count == 2
        item = await store.find(SOURCE, jobs[2]["guid"], later)
        await store.mark(item, "saved")
        end = NOW + timedelta(days=2)
        await store.expire(end)
        assert await store.saved(end) == await store.recent(SOURCE, end) == []
        assert await deliver_one(store, bot, end)
        assert "больше не входит" in bot.edit_message_text.await_args.args[0]


async def test_rollback_and_delayed_retry(store):
    first = parse()
    await store.complete_search(SOURCE, Batch([]), NOW)
    with pytest.raises(ValueError):
        await store.complete_search(SOURCE, Batch([first, replace(first, external_id="")]), LATER)
    assert not await notices(store) and not await store.recent(SOURCE, LATER)
    assert (await store.source_state(SOURCE)).success == NOW.timestamp()

    def api(request):
        if request.url.params["page"] == "1":
            return httpx.Response(200, json={"jobs": [vacancy()]})
        return httpx.Response(429, headers={"Retry-After": "7200"})

    async with client(httpx.MockTransport(api)) as http:
        await search_once(store, http, LATER)
    state = await store.source_state(SOURCE)
    assert state.success == NOW.timestamp() and state.due == LATER.timestamp() + 7200
    assert state.error == "HTTP 429" and not await store.recent(SOURCE, LATER)


async def test_first_failure_does_not_end_baseline(store):
    async with client(
        httpx.MockTransport(lambda req: httpx.Response(200, json={"missing": []}))
    ) as http:
        await search_once(store, http, NOW)
    assert (await store.source_state(SOURCE)).success is None
    async with fake_api([vacancy()]) as http:
        await search_once(store, http, LATER)
    assert not await notices(store)
    assert (await store.source_state(SOURCE)).error is None


async def test_hidden_and_lost_response(store):
    await store.complete_search(SOURCE, Batch([]), NOW)
    item = parse()
    await store.complete_search(SOURCE, Batch([item]), LATER)
    bot = AsyncMock()
    bot.send_message.side_effect = TimeoutError
    assert await deliver_one(store, bot, LATER)
    await store.recover()
    await store.complete_search(SOURCE, Batch([item]), LATER)
    assert not await deliver_one(store, bot, LATER)
    assert (await notices(store))[0].status == "unknown"
    hidden = parse(guid=vacancy("hide")["guid"])
    await store.complete_search(SOURCE, Batch([hidden]), LATER)
    await store.mark(await store.find(SOURCE, hidden.external_id, LATER), "hidden")
    assert not await deliver_one(store, bot, LATER)
    assert bot.send_message.await_count == 1


async def test_one_claim_and_recovery(store):
    await store.complete_search(SOURCE, Batch([]), NOW)
    await store.complete_search(SOURCE, Batch([parse()]), LATER)
    claims = await asyncio.gather(store.claim(LATER), store.claim(LATER))
    assert claims.count(None) == 1
    await store.recover()
    assert await store.claim(LATER) is None
    assert (await notices(store))[0].status == "unknown"


async def test_closed_and_stale_page(store):
    item = parse()
    await store.complete_search(SOURCE, Batch([item]), NOW)
    now = NOW + timedelta(days=1)

    def api(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"jobs": []})
        assert request.url.path == "/jobs/api/companies/example/jobs/etl"
        return httpx.Response(410)

    async with client(httpx.MockTransport(api)) as http:
        await search_once(store, http, now)
    assert (await store.source_state(SOURCE)).success == now.timestamp()
    assert not await store.recent(SOURCE, now)
    await store.complete_search(SOURCE, Batch([item]), now)
    assert not await store.recent(SOURCE, now)


async def test_merged_listing_keeps_application_url(store):
    item = parse()
    await store.complete_search(SOURCE, Batch([item]), NOW)
    mirror = replace(
        item,
        source="Mirror",
        job=replace(
            item.job,
            application_url=None,
            updated_at=LATER,
            url=item.job.url + "?utm_source=mirror",
        ),
    )
    (merged,) = await store.ingest([mirror], LATER)
    assert len(merged.snapshot.links) == 2
    assert merged.snapshot.job.application_url == item.job.application_url
    assert not await notices(store)


async def test_telegram_rate_limit(store, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    await store.complete_search(SOURCE, Batch([]), NOW)
    await store.complete_search(SOURCE, Batch([parse()]), LATER)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=OWNER, text="Example"), message="retry", retry_after=42
    )
    pause = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", pause)
    assert await deliver_one(store, bot, LATER)
    pause.assert_awaited_once_with(42)
    assert not await deliver_one(store, bot, LATER + timedelta(seconds=41))
    bot.send_message.side_effect = None
    bot.send_message.return_value.message_id = 77
    assert await deliver_one(store, bot, LATER + timedelta(seconds=42))
    assert (await notices(store))[0].message_id == 77
