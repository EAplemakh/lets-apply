from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.test import Blueprint, build_environment
from test_feeds import OTHER, entry, response, rss
from test_himalayas import NOW, PROFILE

from lets_apply import feeds
from lets_apply.bot import create_dispatcher
from lets_apply.database import open_database
from lets_apply.http import PYTHON_URL, client
from lets_apply.search import deliver_one, search_once
from lets_apply.sources import PYTHON, SOURCES, feed_source
from lets_apply.store import Store

OWNER = 101
STEP = timedelta(minutes=30)
MODIFIED = "Mon, 21 Dec 2026 10:00:00 GMT"


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "db.sqlite") as db:
        yield Store(db, OWNER, PROFILE)


def telegram(store, sources=SOURCES):
    world = Blueprint()
    for owner in [OWNER, 202]:
        world.add_private_chat(world.add_user(id=owner))
    return build_environment(world, create_dispatcher(store, sources))


async def test_cache_survives_restart_and_304_does_not_reimport(tmp_path):
    path = tmp_path / "db.sqlite"
    requests = []

    def api(request):
        requests.append(request)
        if len(requests) == 1:
            return response(rss(entry(1)), etag='W/"a"', **{"Last-Modified": MODIFIED})
        if len(requests) == 2:
            return httpx.Response(304, headers={"ETag": '"b"'})
        return response(rss(entry(1), entry(2)))

    async with client(httpx.MockTransport(api)) as http:
        async with open_database(path) as db:
            store = Store(db, OWNER, PROFILE)
            await search_once(store, http, NOW, PYTHON)
            assert requests[0].url == PYTHON_URL
            assert "if-none-match" not in requests[0].headers
            assert not await store.claim(NOW)
            (first,) = await store.recent(PYTHON.name, NOW)
        async with open_database(path) as db:
            store = Store(db, OWNER, PROFILE)
            await search_once(store, http, NOW + STEP, PYTHON)
            assert requests[1].headers["if-none-match"] == 'W/"a"'
            assert requests[1].headers["if-modified-since"] == MODIFIED
            state = await store.source_state(PYTHON.name)
            assert state.success == (NOW + STEP).timestamp()
            assert state.due == (NOW + STEP * 2).timestamp()
            assert state.added == state.duplicates == 0
            assert await store.recent(PYTHON.name, NOW + STEP) == [first]
            async with telegram(store) as env:
                await env.user(OWNER).send("/sources")
                assert "HTTP 304" in env.user(OWNER).chat.messages[-1].text
            await search_once(store, http, NOW + STEP * 2, PYTHON)
            assert requests[2].headers["if-none-match"] == '"b"'
            assert requests[2].headers["if-modified-since"] == MODIFIED
            await search_once(store, http, NOW + STEP * 3, PYTHON)
            assert "if-none-match" not in requests[3].headers
            assert "if-modified-since" not in requests[3].headers
            (item,) = (await store.claim(NOW + STEP * 3)).items
            assert item.snapshot.job.url.endswith("/2/")
            assert not await store.claim(NOW + STEP * 3)


async def test_partial_preserves_cursor_listings_and_success(store):
    responses = iter(
        [
            response(rss(entry(1)), etag='"good"'),
            response(rss(entry(2))[:-6], etag='"bad"'),
            response(b"<html/>", etag='"worse"'),
            response(rss(entry(2)), etag='"next"'),
        ]
    )
    requests = []

    def api(request):
        requests.append(request)
        return next(responses)

    async with client(httpx.MockTransport(api)) as http:
        await search_once(store, http, NOW, PYTHON)
        (old,) = await store.recent(PYTHON.name, NOW)
        await store.mark(old, "saved")
        first = await store.source_state(PYTHON.name)
        await search_once(store, http, NOW + STEP, PYTHON)
        state = await store.source_state(PYTHON.name)
        assert state.errors == 1 and state.added == 1 and state.error is None
        assert state.success == first.success and state.cursor == first.cursor
        assert len(await store.recent(PYTHON.name, NOW + STEP)) == 2
        async with telegram(store) as env:
            await env.user(OWNER).send("/sources")
            assert (
                "Частичный сбор · ошибок XML и записей 1" in env.user(OWNER).chat.messages[-1].text
            )
        await search_once(store, http, NOW + STEP * 2, PYTHON)
        state = await store.source_state(PYTHON.name)
        assert state.error and state.cursor == first.cursor and state.success == first.success
        assert len(await store.recent(PYTHON.name, NOW + STEP * 2)) == 2
        await search_once(store, http, NOW + STEP * 3, PYTHON)
        assert all(req.headers["if-none-match"] == '"good"' for req in requests[1:])
        assert len(await store.recent(PYTHON.name, NOW + STEP * 3)) == 1
        assert (await store.saved(NOW + STEP * 3))[0].id == old.id
        assert (await store.source_state(PYTHON.name)).errors == 0


async def test_unexpected_304_and_partial_first_do_not_end_baseline(store):
    responses = iter(
        [
            httpx.Response(304),
            response(rss(entry(1), entry(2, body="")), etag='"partial"'),
            response(rss(*(entry(i) for i in range(20)))),
        ]
    )
    async with client(httpx.MockTransport(lambda req: next(responses))) as http:
        await search_once(store, http, NOW, PYTHON)
        assert (await store.source_state(PYTHON.name)).error == "HTTP 304"
        await search_once(store, http, NOW + STEP, PYTHON)
        state = await store.source_state(PYTHON.name)
        assert state.success is None and state.cursor is None
        await search_once(store, http, NOW + STEP * 2, PYTHON)
        assert not await deliver_one(store, AsyncMock(), NOW + STEP * 2)
        assert len(await store.recent(PYTHON.name, NOW + STEP * 2)) == 7


async def test_today_check_pagination_and_cross_feed_merge(store):
    now = datetime.now(UTC)
    other = feed_source(OTHER)
    jobs = [entry(i, title=f"SQL tuning {i}") for i in range(11)]
    old = now - timedelta(days=2)
    first = feeds.parse_feed(feeds.PYTHON, rss(jobs[0]), old)
    await store.complete_search(PYTHON.name, first, old)
    batch = feeds.parse_feed(feeds.PYTHON, rss(*jobs), now)
    await store.complete_search(PYTHON.name, batch, now)
    mirror = rss(jobs[0], jobs[1]).replace(b"/</link>", b"/?utm_source=mirror</link>")
    for _ in range(2):
        await store.complete_search(other.name, feeds.parse_feed(OTHER, mirror, now), now)
    await store.mark(await store.find(PYTHON.name, "10", now), "hidden")
    async with telegram(store, (*SOURCES, other)) as env:
        owner = env.user(OWNER)
        await owner.send("/demo worldwide")
        await owner.send("/today")
        overview = owner.chat.messages[-1]
        assert "всего 9 · для проверки 9" in overview.text
        assert len(overview.reply_markup.inline_keyboard) == 7
        assert "SQL tuning 0" not in overview.text and "SQL tuning 10" not in overview.text
        await owner.send("/check")
        page = owner.chat.messages[-1]
        assert "Проверить · 7" in page.text
        await owner.click(page.reply_markup.inline_keyboard[-1][0], message=page)
        rest = owner.chat.messages[-1]
        assert "Проверить · 3" in rest.text and "SQL tuning 0" in rest.text
        await owner.click(rest.reply_markup.inline_keyboard[1][0], message=rest)
        card = owner.chat.messages[-1]
        links = [b.url for row in card.reply_markup.inline_keyboard for b in row if b.url]
        assert sorted(links) == [
            "https://www.python.org/jobs/1/",
            "https://www.python.org/jobs/1/?utm_source=mirror",
        ]
        await owner.send("/sources")
        assert "Example · каждые 60 мин" in owner.chat.messages[-1].text


async def test_pause_resume_across_restart_with_digest_and_queue(tmp_path):
    path = tmp_path / "state.sqlite"
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 123
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE)
        async with telegram(store) as env:
            for command in ["/pause", "/resume", "/today", "/check"]:
                await env.user(202).send(command)
            assert not env.calls and not await store.paused()
            await env.user(OWNER).send("/pause")
            await env.user(OWNER).send("/pause")
            assert await store.paused() and not await Store(db, 202, PROFILE).paused()
        dated = entry(1, date="<pubDate>Mon, 21 Dec 2026 11:00:00 GMT</pubDate>")
        for step, xml in enumerate([rss(dated), rss(dated, entry(2), entry(3))]):
            now = NOW + STEP * step
            batch = feeds.parse_feed(feeds.PYTHON, xml, now)
            await store.complete_search(PYTHON.name, batch, now)
        assert not await deliver_one(store, bot, now)
        assert len(await store.recent(PYTHON.name, now)) == 3
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE)
        assert not await deliver_one(store, bot, now)
        async with telegram(store) as env:
            owner = env.user(OWNER)
            await owner.send("/sources")
            assert "на паузе" in owner.chat.messages[-1].text
            await owner.send("/check")
            assert "Проверить · 3" in owner.chat.messages[-1].text
            await owner.send("/resume")
            await owner.send("/resume")
        assert store.ready.is_set() and not await store.paused()
        now += timedelta(days=4)
        assert await deliver_one(store, bot, now)
        assert "первый обход" in bot.send_message.await_args.args[1]
        assert await deliver_one(store, bot, now)
        assert await deliver_one(store, bot, now)
        assert not await deliver_one(store, bot, now)
        assert bot.send_message.await_count == 3


async def test_new_feed_updates_sent_card_with_second_source_once(store):
    from test_himalayas import parse

    from lets_apply.collection import Batch
    from lets_apply.sources import HIMALAYAS

    job = parse(
        description="SQL tuning and data migration with Python for a worldwide team. "
        "10 hours per week. Maintain data models."
    )
    await store.complete_search(HIMALAYAS.name, Batch([]), NOW)
    await store.complete_search(HIMALAYAS.name, Batch([job]), NOW)
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 42
    assert await deliver_one(store, bot, NOW)
    xml = rss(entry(1, title="Data migration, Example", body=job.job.text))
    for step in (1, 2):
        now = NOW + STEP * step
        batch = feeds.parse_feed(feeds.PYTHON, xml, now)
        await store.complete_search(PYTHON.name, batch, now)
        assert await deliver_one(store, bot, now) == (step == 1)
    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_awaited_once()
    update = bot.edit_message_text.await_args.kwargs
    assert update["message_id"] == 42
    assert [b.url for row in update["reply_markup"].inline_keyboard for b in row if b.url] == [
        job.job.url,
        "https://www.python.org/jobs/1/",
        job.job.application_url,
    ]


async def test_day_boundary_uses_discovery_and_includes_weak_checks(store):
    yesterday = NOW - timedelta(days=1)
    rows = []
    for index, when in enumerate([yesterday - timedelta(seconds=1), yesterday, NOW]):
        item = entry(index, body="Python", date="<pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate>")
        rows.extend(feeds.parse_feed(feeds.PYTHON, rss(item), when).postings)
    await store.ingest(rows, NOW)
    items = await store.browse((PYTHON.name,), NOW)
    assert [i.snapshot.job.discovered_at for i in items] == [NOW, yesterday]
    assert all(not item.snapshot.result.notify for item in items)
    assert len(await store.browse((PYTHON.name,), NOW, checks=True)) == 3


async def test_bad_feed_does_not_stop_search_or_resumed_delivery(store, monkeypatch):
    import asyncio

    from lets_apply.collection import Batch
    from lets_apply.search import background

    other = feed_source(OTHER)
    sources = (other, PYTHON)
    now = datetime.now(UTC)
    await store.complete_search(PYTHON.name, Batch([]), now - timedelta(hours=2))
    await store.set_paused(True)
    done = {source: asyncio.Event() for source in sources}

    async def run(store, http, *, source):
        await search_once(store, http, source=source)
        done[source].set()

    monkeypatch.setattr("lets_apply.search.search_once", run)

    def api(request):
        if request.url == OTHER.url:
            return response(b"not a feed")
        assert request.url == PYTHON_URL
        return response(rss(entry(1)))

    async with (
        client(httpx.MockTransport(api)) as http,
        telegram(store, sources) as env,
        asyncio.timeout(5),
        background(store, http, env.bot, sources),
    ):
        await asyncio.gather(*(event.wait() for event in done.values()))
        state = await store.source_state(other.name)
        assert state.error and state.success is None
        owner = env.user(OWNER)
        assert not env.calls
        await owner.send("/sources")
        assert "RSS/Atom" in owner.chat.messages[-1].text
        await owner.send("/resume")
        card = await owner.chat.wait_for_message(
            lambda m: "Python.org · Проверить" in (m.text or "")
        )
        assert "SQL tuning" in card.text


async def test_wwr_categories_share_order_and_report_but_keep_source_links(store):
    now = datetime.now(UTC)
    categories = [
        feeds.Feed(name="We Work Remotely " + category, url=url, minutes=60)
        for category, url in zip(("Backend", "Full-Stack", "DevOps"), feeds.WWR_URLS, strict=True)
    ]
    sources = tuple(map(feed_source, categories))
    old = entry(
        10,
        title="Example: SQL tuning",
        date="<pubDate>Mon, 21 Dec 2020 10:00:00 GMT</pubDate><type>Contract</type>",
        host="weworkremotely.com",
    ).replace("/jobs/10/", "/remote-jobs/example")
    for feed in categories[:2]:
        for _ in range(2):
            await store.complete_search(feed.name, feeds.parse_feed(feed, rss(old), now), now)
    await store.failed(categories[2].name, now, "HTTP 429", 3600)
    assert not await store.claim(now)
    async with telegram(store, sources) as env:
        owner = env.user(OWNER)
        await owner.send("/sources")
        assert all(feed.name in owner.chat.messages[-1].text for feed in categories)
        assert "HTTP 429" in owner.chat.messages[-1].text
        await owner.send("/pilot")
        body = owner.chat.messages[-1].text
        assert body.count("We Work Remotely") == 1
        assert body.count("Новых 1") == 2 and "сбоев 1" in body
        await owner.send("/today")
        overview = owner.chat.messages[-1]
        await owner.click(overview.reply_markup.inline_keyboard[0][0], message=overview)
        card = owner.chat.messages[-1]
        buttons = [b for row in card.reply_markup.inline_keyboard for b in row if b.url]
        assert [b.text for b in buttons] == [f"Источник {feed.name}" for feed in categories[:2]]
        assert {b.url for b in buttons} == {"https://weworkremotely.com/remote-jobs/example"}
