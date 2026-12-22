import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from test_bot import click, find_button, reply
from test_feed_search import telegram

from lets_apply.applications import Action, parse_step
from lets_apply.collection import Batch
from lets_apply.database import Notice, open_database
from lets_apply.demo import publications
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.search import background, deliver_one
from lets_apply.store import Store

OWNER = 101
PROFILE = load_profile(EXAMPLE)
NOW = datetime(2026, 12, 30, 21, 30, tzinfo=UTC)  # 31 December in Moscow.
DUE = datetime(2027, 1, 2, 7, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "reminders.sqlite") as db:
        yield Store(db, OWNER, PROFILE, lambda: NOW)


async def schedule(store):
    (order,) = await store.ingest(publications("ready", NOW), NOW)
    event = await store.change(order.id, 0, Action.APPLY, NOW)
    assert event.deal.step is None and not await store.claim(DUE)
    results = await asyncio.gather(
        *(store.change(order.id, event.id, Action.SUGGEST, NOW) for _ in range(2))
    )
    assert results.count(None) == 1
    planned = next(r for r in results if r)
    assert planned.deal.step.due == DUE.timestamp()
    assert await store.next_wakeup(DUE - timedelta(seconds=5)) == 5
    return planned


async def test_overdue_at_startup_once_even_if_hidden_expired_and_paused(tmp_path):
    path = tmp_path / "restart.sqlite"
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE, lambda: NOW)
        event = await schedule(store)
        await store.set_paused(True)
        item = await store.get(event.order_id, NOW)
        await store.mark(item, "hidden")
        for post in publications("ready", NOW):
            await store.ingest([replace(post, expires_at=NOW + timedelta(seconds=1))], NOW)
        assert not await store.claim(DUE - timedelta(seconds=1))
    later = DUE + timedelta(hours=5)
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE, lambda: later)
        assert not await Store(db, 202, PROFILE).claim(later)
        async with telegram(store) as env, asyncio.timeout(4):
            owner = env.user(OWNER)
            async with background(store, AsyncMock(), env.bot, ()):
                message = await owner.chat.wait_for_message(
                    lambda m: "Напоминание" in (m.text or "")
                )
                assert "02.01.2027 10:00 МСК · Проверить ответ" in message.text
                assert find_button(message, "Ответили") and find_button(message, "Напомнить позже")
                assert not any(b.url for row in message.reply_markup.inline_keyboard for b in row)
                await owner.send("/today")
                assert "Просроченные · 1" in owner.chat.messages[-1].text
            await store.recover()
            assert not await deliver_one(store, env.bot, later)
            assert not await store.delivery_problems()
            await click(owner, "Ответили", message)
            assert (await store.history(event.order_id))[0].deal.step is None
            await click(owner, "Отменить последнее")
            assert not await deliver_one(store, env.bot, later)


async def test_custom_step_move_and_stale_buttons(store):
    async with telegram(store) as env:
        owner = env.user(OWNER)
        await owner.send("/demo ready")
        await click(owner, "Сделка")
        offer = await click(owner, "Уточнил")
        assert "02.01.2027 10:00 МСК" in offer.text
        question = await click(owner, "Следующее действие")
        assert "ДД.ММ.ГГГГ ЧЧ:ММ" in question.text
        assert "будущее" in (await reply(owner, "31.12.2026 00:30 Звонок")).text
        assert "Проверь дату" in (await reply(owner, "31.02.2027 01:00 Звонок")).text
        planned = await reply(owner, "31.12.2026 00:31 Отправить оценку")
        assert "Отправить оценку" in planned.text
        assert await store.form() is None
        await click(owner, "Напомнить", offer)
        assert len(await store.history(1)) == 2
        await click(owner, "Заметка", planned)
        await reply(owner, "Тест")
        await click(owner, "Канал связи")
        await reply(owner, "email")
        assert "Отправить оценку" in owner.chat.messages[-1].text
        await click(owner, "Напомнить позже")
        await owner.send("/continue")
        moved = await reply(owner, "31.12.2026 01:05")
        assert "01:05 МСК · Отправить оценку" in moved.text
        assert not await deliver_one(store, env.bot, NOW + timedelta(minutes=1))
        store.clock = lambda: NOW + timedelta(minutes=35)
        assert await deliver_one(store, env.bot, store.clock())
        sent = owner.chat.messages[-1]
        assert "01:05 МСК" in sent.text
        await click(owner, "Напомнить позже", sent)
        await reply(owner, "03.01.2027 01:10")
        await click(owner, "Шаг выполнен", sent)
        assert (await store.history(1))[0].deal.step
        await click(owner, "Отменить напоминание")
        assert not await deliver_one(store, env.bot, DUE + timedelta(days=3))
        restored = await click(owner, "Отменить последнее")
        assert "03.01.2027 01:10" in restored.text
        assert await deliver_one(store, env.bot, DUE + timedelta(days=3))
        await click(owner, "Шаг выполнен")
        assert (await store.history(1))[0].deal.step is None
        assert "Напомнить позже" in (await click(owner, "История")).text


@pytest.mark.parametrize(
    "value",
    [
        "",
        "01.01.27 10:00 Шаг",
        "01.01.2027 10:00",
        "01.01.2027 24:00 Шаг",
        "01.01.2027 10:00 " + "a" * 161,
    ],
)
def test_bad_input(value):
    with pytest.raises(ValueError):
        parse_step(value, NOW, 1, None)


@pytest.mark.parametrize("action", [Action.REJECT, Action.WITHDRAWN, Action.DECLINE, Action.REPLY])
async def test_transition_cancels_pending_and_undo_restores(store, action):
    event = await schedule(store)
    closed = await store.change(event.order_id, event.id, action, NOW)
    assert not closed.deal.step and not await store.claim(DUE)
    restored = await store.change(event.order_id, closed.id, Action.UNDO, NOW)
    assert restored.deal == event.deal
    claims = await asyncio.gather(store.claim(DUE), store.claim(DUE))
    assert claims.count(None) == 1
    await store.recover()
    assert (await store.delivery_problems())[0].status == "unknown"
    assert not await store.claim(DUE)


async def wait_for_payment(owner):
    await owner.send("/demo ready")
    await click(owner, "Сделка")
    await click(owner, "Откликнулся")
    await click(owner, "Ответили")
    await click(owner, "Договорились")
    await reply(owner, "450 USD")
    await click(owner, "В работе")
    await click(owner, "Жду оплату")
    return await reply(owner, "02.01.2027")


async def test_payment_correction_and_early_payment(store):
    async with telegram(store) as env:
        owner = env.user(OWNER)
        waiting = await wait_for_payment(owner)
        assert "Проверить оплату" in waiting.text
        assert not await store.claim(DUE)
        await click(owner, "Напомнить 02.01")
        await click(owner, "Исправить сумму")
        assert "Проверить оплату" in (await reply(owner, "460 USD")).text
        await click(owner, "Исправить срок")
        assert "03.01.2027 10:00" in (await reply(owner, "03.01.2027")).text
        assert not await store.claim(DUE)
        await click(owner, "Оплачено")
        await reply(owner, "410")
        assert (await store.history(1))[0].deal.step
        paid = await reply(owner, "31.12.2026")
        assert "Проверить оплату" not in paid.text
        assert not await store.claim(DUE + timedelta(days=1))
        assert not (await store.history(1))[0].deal.step
        await click(owner, "Отменить последнее")
        assert await deliver_one(store, env.bot, DUE + timedelta(days=1))
        assert "Проверить оплату" in owner.chat.messages[-1].text


@pytest.mark.parametrize("unknown", [True, False])
async def test_delivery_problem_visible_without_retry(store, unknown):
    await schedule(store)
    bot = AsyncMock()
    method = SendMessage(chat_id=OWNER, text="text")
    bot.send_message.side_effect = (
        TimeoutError if unknown else TelegramForbiddenError(method=method, message="test")
    )
    assert await deliver_one(store, bot, DUE)
    await store.recover()
    assert not await deliver_one(store, bot, DUE + timedelta(days=1))
    bot.send_message.assert_awaited_once()
    store.clock = lambda: DUE
    label = "Доставка не подтверждена" if unknown else "Не доставлено"
    async with telegram(store) as env:
        owner = env.user(OWNER)
        await owner.send("/applications")
        assert label in owner.chat.messages[-1].text
        assert label in (await click(owner, "№1")).text
        await owner.send("/today")
        assert label in owner.chat.messages[-3].text


async def test_one_queue_and_late_retry_cannot_revive_old_step(store, monkeypatch):
    event = await schedule(store)
    for name, scenario in [("First", "role"), ("Other", "ru")]:
        if name == "Other":
            await store.complete_search(name, Batch([]), NOW)
        post = replace(publications(scenario, NOW)[0], source=name)
        await store.complete_search(name, Batch([post]), NOW)
    async with store.sessions() as session:
        assert set(await session.scalars(select(Notice.kind))) == {"card", "digest", "step"}
    bot = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def rejected(*args, **kwargs):
        assert await store.change(1, event.id, Action.CANCEL, DUE)
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=OWNER, text="text"), message="test", retry_after=60
        )

    bot.send_message.side_effect = rejected
    assert await deliver_one(store, bot, DUE)
    assert "Напоминание" in bot.send_message.await_args.args[1]
    await store.set_paused(True)
    assert not await deliver_one(store, bot, DUE + timedelta(minutes=1))
    await store.set_paused(False)
    bot.send_message.side_effect = None
    bot.send_message.return_value.message_id = 42
    assert await deliver_one(store, bot, DUE)
    assert await deliver_one(store, bot, DUE)
    assert not await deliver_one(store, bot, DUE + timedelta(days=1))


@pytest.mark.parametrize("move", [True, False])
async def test_custom_payment_step_keeps_its_own_time(store, move):
    async with telegram(store) as env:
        owner = env.user(OWNER)
        await wait_for_payment(owner)
        if move:
            await click(owner, "Напомнить 02.01")
            await click(owner, "Напомнить позже")
            await reply(owner, "04.01.2027 12:00")
        else:
            await click(owner, "Следующее действие")
            await reply(owner, "04.01.2027 12:00 Запросить акт")
        await click(owner, "Исправить срок")
        fixed = await reply(owner, "03.01.2027")
        assert "04.01.2027 12:00 МСК" in fixed.text and "привязано" not in fixed.text
        assert not await deliver_one(store, env.bot, DUE + timedelta(days=1))
        assert await deliver_one(store, env.bot, DUE + timedelta(days=2, hours=2))
        assert not await deliver_one(store, env.bot, DUE + timedelta(days=3))


async def test_reminder_rate_limit_and_restart(tmp_path, monkeypatch):
    path = tmp_path / "retry.sqlite"
    bot = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE)
        await schedule(store)
        bot.send_message.side_effect = TelegramRetryAfter(
            method=SendMessage(chat_id=OWNER, text="text"), message="test", retry_after=42
        )
        assert await deliver_one(store, bot, DUE)
    async with open_database(path) as db:
        store = Store(db, OWNER, PROFILE)
        await store.recover()
        assert not await deliver_one(store, bot, DUE + timedelta(seconds=41))
        bot.send_message.side_effect = None
        bot.send_message.return_value.message_id = 123
        assert await deliver_one(store, bot, DUE + timedelta(seconds=42))
        assert not await deliver_one(store, bot, DUE + timedelta(days=1))
        assert bot.send_message.await_count == 2


async def test_failed_event_rolls_back_cancellation(store):
    planned = await schedule(store)
    async with store.sessions.begin() as session:
        await session.execute(
            text("""
            CREATE TRIGGER reject_event BEFORE INSERT ON application_events
            BEGIN SELECT RAISE(ABORT, 'test'); END
        """)
        )
    with pytest.raises(IntegrityError):
        await store.change(planned.order_id, planned.id, Action.CANCEL, NOW)
    delivery = await store.claim(DUE)
    assert delivery.event.id == planned.id
    assert delivery.event.deal.step == planned.deal.step
