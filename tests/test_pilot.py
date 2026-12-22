from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from test_bot import click, reply
from test_feed_search import telegram

from lets_apply.applications import Action
from lets_apply.collection import Batch
from lets_apply.database import open_database
from lets_apply.demo import publications
from lets_apply.pilot import report
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.search import deliver_one
from lets_apply.store import Store

NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)
PROFILE = load_profile(EXAMPLE)


async def test_pilot_counts_mirrors_once_excludes_demo_and_undo(tmp_path):
    async with open_database(tmp_path / "pilot.sqlite") as db:
        store = Store(db, 101, PROFILE, lambda: NOW)
        yesterday = NOW - timedelta(days=1)
        first, mirror = publications("ready", yesterday)
        await store.complete_search("First", Batch([replace(first, source="First")]), yesterday)
        await store.complete_search("Mirror", Batch([replace(mirror, source="Mirror")]), yesterday)
        bot = AsyncMock()
        bot.send_message.return_value.message_id = 50
        assert await deliver_one(store, bot, yesterday + timedelta(seconds=20))
        assert not await deliver_one(store, bot, yesterday)
        old = NOW - timedelta(days=14, seconds=1)
        await store.failed("First", old, "timeout", 60)
        await store.ingest([replace(publications("role", old)[0], source="First")], old)
        await store.failed("First", yesterday, "timeout", 60)
        await store.complete_search("First", Batch([], errors=2), NOW)
        start = NOW - timedelta(days=14)
        post = replace(publications("unknown", start)[0], source="Third")
        (item,) = await store.ingest([post], start)
        await store.mark(item, "hidden")
        asked = await store.change(item.id, 0, Action.ASK, start)
        await store.change(item.id, asked.id, Action.SUGGEST, start)
        bot.send_message.side_effect = TimeoutError
        assert await deliver_one(store, bot, NOW)
        applied = await store.change(1, 0, Action.APPLY, yesterday)
        async with telegram(store) as env:
            await env.user(202).send("/pilot")
            assert not env.calls
            owner = env.user(101)
            await owner.send("/demo ru")
            await click(owner, "Сделка")
            await click(owner, "Откликнулся")
            await owner.send("/applications")
            await click(owner, "№1")
            await click(owner, "Ответили")
            await click(owner, "Договорились")
            await reply(owner, "450 USD")
            await click(owner, "В работе")
            await click(owner, "Жду оплату")
            await reply(owner, "31.12.2026")
            await click(owner, "Оплачено")
            await reply(owner, "420")
            paid = await reply(owner, "31.12.2026")
            await owner.send("/pilot")
            body = owner.chat.messages[-1].text
            assert "Новых 2 · подходят 1 · проверить 1 · прислано 1" in body
            assert "Скрыто вручную 1, из «Проверить» 1" in body
            assert "Сейчас активных сделок 1 · со сроком 1 · просрочено 1" in body
            assert body.count("ответили 1 · договорились 1 · оплачено 1") == 3
            assert "медиана 20 с" in body
            assert "First · успех 30.12 15:00 МСК · сбоев 1 · частичных обходов 1" in body
            assert "Напоминания · не доставлено 0 · без подтверждения 1" in body
            await click(owner, "Отменить последнее", paid)
            await owner.send("/pilot")
            assert "оплачено 1" not in owner.chat.messages[-1].text
            assert (await store.history(1))[0].id > applied.id
        other = await report(Store(db, 202, PROFILE), (), NOW)
        assert "Новых 0" in other[2] and "First" not in "\n".join(other)


async def test_steps_first_in_today_and_applications(tmp_path):
    async with open_database(tmp_path / "order.sqlite") as db:
        store = Store(db, 101, PROFILE, lambda: NOW)
        for scenario, delta in [("ready", 1), ("role", 4), ("similar", 3), ("ru", 2)]:
            now = NOW - timedelta(days=delta)
            (item,) = await store.ingest(publications(scenario, now), now)
            event = await store.change(item.id, 0, Action.ASK, now)
            if scenario != "ru":
                await store.change(item.id, event.id, Action.SUGGEST, now)
        async with telegram(store) as env:
            owner = env.user(101)
            for cmd in ("/today", "/applications"):
                await owner.send(cmd)
                body = owner.chat.messages[-1].text
                assert "Просроченные · 2" in body
                assert (
                    body.index("№2") < body.index("№3") < body.index("Ближайшие") < body.index("№1")
                )
                assert ("№4" in body) == (cmd == "/applications")
