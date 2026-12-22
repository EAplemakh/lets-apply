import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aiogram.test import Blueprint, build_environment
from sqlalchemy import func, select, text
from test_bot import find_button

from lets_apply.__main__ import SafeFormatter
from lets_apply.applications import Action
from lets_apply.bot import create_dispatcher
from lets_apply.collection import Batch
from lets_apply.database import ApplicationForm, Base, Notice, SourceErrorEvent, open_database
from lets_apply.demo import publications
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.search import background
from lets_apply.sources import Source
from lets_apply.store import Store

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
PROFILE = load_profile(EXAMPLE)


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "test.sqlite") as db:
        yield Store(db, 101, PROFILE, lambda: NOW)


def telegram(dispatcher):
    world = Blueprint()
    for owner in (101, 202):
        world.add_private_chat(world.add_user(id=owner))
    return build_environment(world, dispatcher)


async def click(owner, text, message=None):
    message = message or owner.chat.messages[-1]
    await owner.click(find_button(message, text), message=message)


async def test_settings_isolated_and_stale_buttons(store):
    async with telegram(create_dispatcher(store)) as env:
        for command in ["/settings", "/privacy", "/delete_my_data"]:
            await env.user(202).send(command)
        assert not env.calls
        user = env.user(101)
        await user.send("/privacy")
        assert "14 суток" in user.chat.messages[-1].text
        await user.send("/settings")
        old = user.chat.messages[-1]
        assert "Подходит от 65" in old.text
        await user.send("/settings")
        await click(user, "Подходит +5")
        await click(user, "Проверить -1")
        assert "Подходит от 70 · Проверить от 74" in user.chat.messages[-1].text
        await click(user, "Подходит +5", old)
        assert "устарела" in list(env.calls)[-1].text
        await click(user, "Пауза")
        assert await store.paused()
        await click(user, "Возобновить")
        assert not await store.paused()
    again = Store(store.sessions, 101, PROFILE)
    assert (await again.preferences()).notify_fit == 70
    assert not await Store(store.sessions, 202, PROFILE).preferences()
    async with telegram(create_dispatcher(again)) as env:
        user = env.user(101)
        await user.send("/settings")
        await click(user, "Вернуть пороги")
        assert not await again.preferences()
        assert "Подходит от 65" in user.chat.messages[-1].text


async def test_new_thresholds_filter_pending_digest_and_card(store):
    await store.set_paused(True)
    ready = publications("ready", NOW)[0]
    check = publications("worldwide", NOW)[0]
    role = publications("role", NOW)[0]
    await store.complete_search("A", Batch([ready, check]), NOW)
    await store.complete_search("A", Batch([role]), NOW)
    await store.set_thresholds((65, 100))
    await store.set_paused(False)
    delivery = await store.claim(NOW)
    assert delivery.notice.kind == "digest"
    assert [i.snapshot.job.url for i in delivery.items] == [ready.job.url]
    assert not await store.claim(NOW)
    assert not (await store.find("A", "role", NOW)).snapshot.result.notify
    await store.set_thresholds(None)
    assert (await store.find("A", "role", NOW)).snapshot.result.notify


async def test_cancel_expired_superseded_and_replayed(store):
    async with telegram(create_dispatcher(store)) as env:
        user = env.user(101)
        await user.send("/demo ready")
        card = user.chat.messages[-1]
        await user.send("/delete_my_data")
        await click(user, "Отмена")
        assert "отменено" in user.chat.messages[-1].text
        await user.send("/delete_my_data")
        first = user.chat.messages[-1]
        await user.send("/delete_my_data")
        await click(user, "Удалить", first)
        assert "устарела" in list(env.calls)[-1].text
        store.clock = lambda: NOW + timedelta(minutes=5)
        await click(user, "Удалить")
        assert "устарела" in list(env.calls)[-1].text
        assert await store.find("A", "ready", NOW)
        await user.send("/delete_my_data")
        await click(user, "Удалить")
        assert await store.stopped()
        await user.send("/demo ready")
        assert "остановлены" in user.chat.messages[-1].text
        await user.send("/pause")
        assert not await store.paused()
        await user.send("/start")
        await user.send("/demo ready")
        await click(user, "Сохранить", card)
        assert not await store.saved(NOW)
        await click(user, "Удалить", first)
        assert await store.find("A", "ready", NOW)


async def test_erase_all_owner_rows_and_preserve_other_owner(store):
    other = Store(store.sessions, 202, PROFILE)
    for current in (store, other):
        await current.complete_search("A", Batch(publications("ready", NOW)), NOW)
        item = await current.find("A", "ready", NOW)
        event = await current.change(item.id, 0, Action.APPLY, NOW)
        assert await current.save_form(
            ApplicationForm(
                owner_id=current.owner_id,
                order_id=item.id,
                revision=event.id,
                action=Action.NOTE,
                prompt_id=7,
            )
        )
        await current.failed("A", NOW, "DNS", 0)
        await current.set_paused(True)
        await current.set_thresholds((66, 75))
    await store.erase()
    async with store.sessions() as session:
        for table in Base.metadata.tables.values():
            if "owner_id" in table.c:
                count = select(func.count()).select_from(table)
                assert not await session.scalar(count.where(table.c.owner_id == 101)), table.name
                assert await session.scalar(count.where(table.c.owner_id == 202)), table.name
        assert not (await session.execute(text("PRAGMA foreign_key_check"))).all()
        assert await session.scalar(text("PRAGMA integrity_check")) == "ok"


async def test_workers_cancel_inflight_and_wait_for_start_after_restart(tmp_path):
    path = tmp_path / "test.sqlite"
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def collect(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    sources = (Source("Synthetic", 60, collect),)
    async with asyncio.timeout(5), httpx.AsyncClient() as http:
        for restart in (False, True):
            async with open_database(path) as db:
                store = Store(db, 101, PROFILE)
                dp = create_dispatcher(store, sources)
                async with (
                    telegram(dp) as env,
                    background(store, http, env.bot, sources) as workers,
                ):
                    dp["workers"] = workers
                    user = env.user(101)
                    if restart:
                        assert not workers.tasks and await store.stopped()
                        await user.send("/start payload")
                        await user.send("/resume")
                        assert not workers.tasks
                        await user.send("/start")
                        await started.wait()
                        assert workers.tasks
                    else:
                        await started.wait()
                        await user.send("/delete_my_data")
                        await click(user, "Удалить")
                        assert cancelled.is_set() and not workers.tasks
                        assert not await store.source_state("Synthetic")
                        started.clear()


async def test_retention_closed_unlisted_protected_and_reappearing(store):
    rows = [
        publications(name, NOW)[0]
        for name in ("ru", "ready", "role", "worldwide", "paid", "eu", "fixed")
    ]
    rows[-1] = replace(rows[-1], expires_at=NOW + timedelta(hours=1))
    await store.complete_search("A", Batch(rows), NOW)
    items = [await store.find("A", p.external_id, NOW) for p in rows]
    await store.mark(items[0], "saved")
    await store.mark(items[1], "hidden")
    await store.change(items[2].id, 0, Action.APPLY, NOW)
    await store.ingest([publications("worldwide", NOW)[1]], NOW)
    await store.complete_search("A", Batch([rows[-1]], full_window=True), NOW)
    await store.failed("A", NOW, "DNS", 0)
    await store.expire(NOW + timedelta(hours=1))
    await store.complete_search("A", Batch([rows[-2]], full_window=True), NOW + timedelta(days=6))
    await store.prune(NOW + timedelta(days=13))
    assert await store.get(items[4].id, NOW)
    await store.prune(NOW + timedelta(days=15))
    for index in (0, 1, 2, 3, 5):
        assert await store.get(items[index].id, NOW)
    for index in (4, 6):
        assert not await store.get(items[index].id, NOW)
    async with store.sessions() as session:
        assert not await session.scalar(select(SourceErrorEvent))
        for notice in await session.scalars(select(Notice)):
            assert items[-1].id not in (notice.orders or [])
        assert not (await session.execute(text("PRAGMA foreign_key_check"))).all()


@pytest.mark.parametrize(
    "name", ["aiogram.event", "httpx", "asyncio", "lets_apply.search", "secret"]
)
def test_log_does_not_render_messages_arguments_or_exceptions(name):
    record = logging.LogRecord(
        name,
        logging.ERROR,
        "secret",
        1,
        "secret %s",
        ("secret",),
        (ValueError, ValueError("secret"), None),
    )
    assert "secret" not in SafeFormatter().format(record)


async def test_restore_rejects_matching_button_from_before_snapshot(store):
    async with telegram(create_dispatcher(store)) as env:
        user = env.user(101)
        await user.send("/demo ready")
        card = user.chat.messages[-1]
        async with store.sessions.begin() as session:
            await session.execute(text("UPDATE instance SET restored_at=4102444800"))
        await click(user, "Сохранить", card)
        assert "устарела" in list(env.calls)[-1].text
        assert not await store.saved(NOW)


async def test_erase_rolls_back_on_failure(store):
    from sqlalchemy.exc import IntegrityError

    await store.complete_search("A", Batch(publications("ready", NOW)), NOW)
    await store.set_thresholds((78, 82))
    async with store.sessions.begin() as session:
        await session.execute(
            text("""
            CREATE TRIGGER reject_stop BEFORE UPDATE ON instance
            BEGIN SELECT RAISE(ABORT, 'test'); END
        """)
        )
    with pytest.raises(IntegrityError):
        await store.erase()
    assert not await store.stopped()
    assert await store.find("A", "ready", NOW)
    assert await store.claim(NOW)
    assert (await store.preferences()).notify_fit == 78
