import re
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, SetMyCommands
from aiogram.test import Blueprint, BotTestEnvironment, build_environment
from aiogram.types import (
    BotCommandScopeChat,
    CallbackQuery,
    Chat,
    MenuButtonCommands,
    Message,
    Update,
    User,
)

from lets_apply.applications import Action
from lets_apply.bot import create_dispatcher
from lets_apply.database import open_database
from lets_apply.demo import DEMO_COMMANDS, publications
from lets_apply.menu import HELP
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.store import Store

OWNER = 101
OTHER = 202


@pytest.fixture
async def sessions(tmp_path):
    async with open_database(tmp_path / "test.sqlite") as db:
        yield db


@pytest.fixture
async def telegram(sessions):
    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    store = Store(sessions, OWNER, load_profile(EXAMPLE))
    async with build_environment(world, create_dispatcher(store)) as env:
        yield env


async def test_native_menu_only_for_owner(sessions):
    dispatcher = create_dispatcher(Store(sessions, OWNER, load_profile(EXAMPLE)))
    bot = AsyncMock(spec=Bot)
    await dispatcher.emit_startup(bot=bot)
    bot.set_my_commands.assert_awaited_once()
    options = bot.set_my_commands.await_args.kwargs
    assert options["scope"] == BotCommandScopeChat(chat_id=OWNER)
    commands = options["commands"]
    names = [entry.command for entry in commands]
    assert names[:5] == ["today", "check", "saved", "applications", "help"]
    assert len(set(names)) == len(names)
    assert set(names) == set(re.findall(r"/([a-z_]+)", re.sub("<[^>]+>", "", HELP)))
    for entry in commands:
        assert re.fullmatch("[a-z_0-9]{1,32}", entry.command)
        assert 1 <= len(entry.description) <= 256
    bot.set_chat_menu_button.assert_awaited_once()
    button = bot.set_chat_menu_button.await_args.kwargs
    assert button["chat_id"] == OWNER
    assert button["menu_button"] == MenuButtonCommands()


async def test_menu_retries_after_first_contact(sessions, monkeypatch):
    dispatcher = create_dispatcher(Store(sessions, OWNER, load_profile(EXAMPLE)))
    error = TelegramBadRequest(method=SetMyCommands(commands=[]), message="chat not found")
    commands = AsyncMock(side_effect=[error, True])
    menu = AsyncMock(return_value=True)
    monkeypatch.setattr(Bot, "set_my_commands", commands)
    monkeypatch.setattr(Bot, "set_chat_menu_button", menu)
    world = Blueprint()
    for uid in (OWNER, OTHER):
        world.add_private_chat(world.add_user(id=uid))
    async with build_environment(world, dispatcher) as env:
        await dispatcher.emit_startup(bot=env.bot)
        await env.user(OTHER).send("/help")
        assert not env.calls
        commands.assert_awaited_once()
        menu.assert_not_awaited()
        owner = env.user(OWNER)
        await owner.send("/start")
        assert "Вымышленный заказ" in owner.chat.messages[-1].text
        await owner.send("/help")
        assert commands.await_count == 2
        menu.assert_awaited_once()


async def test_start_then_details(telegram: BotTestEnvironment):
    owner = telegram.user(OWNER)
    await owner.send("/start")
    card = owner.chat.messages[-1]
    original = card.text
    assert "Вымышленный заказ" in original
    assert "Проверить · 90/100" in original
    assert "Почему такой балл" not in original
    [button, ask], links, [deal], actions = card.reply_markup.inline_keyboard
    assert deal.text == "Сделка"
    assert [b.text for b in links] == ["Источник A", "Источник B"]
    assert [b.text for b in actions] == ["Сохранить", "Скрыть"]
    assert ask.text == "Уточнить условия"
    assert button.text == "Подробнее"

    await owner.click(button, message=card)

    assert [type(call) for call in telegram.calls] == [
        SendMessage,
        AnswerCallbackQuery,
        EditMessageText,
    ]
    expanded = owner.chat.messages[-1]
    assert expanded.message_id == card.message_id
    assert expanded.text.startswith(original)
    assert "Почему такой балл" in expanded.text
    assert "8–12 часов" in expanded.text
    [remaining] = expanded.reply_markup.inline_keyboard[0]
    assert remaining.text == ask.text
    await owner.click(remaining, message=expanded)
    assert "based in Russia" in owner.chat.messages[-1].text
    assert "individual entrepreneur" in owner.chat.messages[-1].text


@pytest.mark.parametrize(
    ("sender_id", "chat_id", "chat_type"),
    [
        (OTHER, OTHER, "private"),
        (OTHER, OWNER, "private"),
        (OWNER, OTHER, "private"),
        (OWNER, -303, "group"),
        (OWNER, -404, "supergroup"),
        (OWNER, OWNER, "group"),
    ],
)
async def test_access_denied_for_both_events(
    telegram: BotTestEnvironment, sender_id: int, chat_id: int, chat_type: str
):
    sender = User(id=sender_id, is_bot=False, first_name="Test")
    chat = Chat(id=chat_id, type=chat_type)
    command = Message(message_id=1, date=1, chat=chat, from_user=sender, text="/start")
    card = Message(message_id=2, date=1, chat=chat, text="Demo")
    query = CallbackQuery(
        id="button",
        chat_instance="demo",
        from_user=sender,
        message=card,
        data="demo:details:worldwide",
    )

    await telegram.feed(Update(update_id=1, message=command))
    await telegram.feed(Update(update_id=2, callback_query=query))

    assert not telegram.calls


async def test_callback_without_chat_is_ignored(telegram: BotTestEnvironment):
    query = CallbackQuery(
        id="inline",
        chat_instance="demo",
        from_user=User(id=OWNER, is_bot=False, first_name="Test"),
        inline_message_id="outside",
        data="demo:details:worldwide",
    )
    await telegram.feed(Update(update_id=1, callback_query=query))
    assert not telegram.calls


@pytest.mark.parametrize(
    ("scenario", "label", "phrase"),
    [
        ("ready", "Черновик", "timing each stage"),
        ("ru", "Черновик", "замерю время"),
        ("unknown", "Уточнить условия", "Сначала проверь"),
    ],
)
async def test_action(telegram, scenario, label, phrase):
    owner = telegram.user(OWNER)
    await owner.send(f"/demo {scenario}")
    item = owner.chat.messages[-1]
    [_, button] = item.reply_markup.inline_keyboard[0]
    assert button.text == label
    await owner.click(button, message=item)
    assert phrase in owner.chat.messages[-1].text
    assert [type(call) for call in telegram.calls] == [
        SendMessage,
        AnswerCallbackQuery,
        SendMessage,
    ]


@pytest.mark.parametrize("scenario", ["eu", "paid"])
async def test_hidden_demo_has_no_actions(telegram, scenario):
    owner = telegram.user(OWNER)
    await owner.send(f"/demo {scenario}")
    item = owner.chat.messages[-1]
    assert "Скрыть" in item.text
    assert item.reply_markup is None


@pytest.mark.parametrize(
    "data", ["demo:draft:worldwide", "job:draft:1:1:0:0:0", "job:save:2:1:0:0:0"]
)
async def test_forged_action(telegram, data, monkeypatch):
    owner = telegram.user(OWNER)
    await owner.send("/start")
    item = owner.chat.messages[-1]
    query = CallbackQuery(
        id="button",
        chat_instance="demo",
        message=item,
        data=data,
        from_user=User(id=OWNER, is_bot=False, first_name="Test"),
    )
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    await telegram.feed(Update(update_id=100, callback_query=query))
    answer.assert_awaited_once_with("Действие недоступно")
    assert [type(call) for call in telegram.calls] == [SendMessage]


async def test_help_and_local_profile(sessions):
    profile = load_profile(EXAMPLE).model_copy(update={"hours_min": 16, "hours_max": 20})
    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    store = Store(sessions, OWNER, profile)
    async with build_environment(world, create_dispatcher(store)) as telegram:
        owner = telegram.user(OWNER)
        await owner.send("/help")
        assert "/demo ready" in owner.chat.messages[-1].text
        await owner.send("/start")
        assert "65/100" in owner.chat.messages[-1].text


async def test_help_and_demo_without_typing_arguments(telegram):
    owner = telegram.user(OWNER)
    await owner.send("/help")
    help_message = owner.chat.messages[-1]
    assert "/today" in help_message.text and "Откликнулся" in help_message.text
    assert "Вымышленный заказ" in (await click(owner, "Открыть учебный заказ")).text
    assert "timing each stage" in (await click(owner, "Черновик")).text
    await owner.send("/demo")
    picker = owner.chat.messages[-1]
    labels = [b.text for row in picker.reply_markup.inline_keyboard for b in row]
    assert labels == list(DEMO_COMMANDS.values())
    assert "Проверить" in (await click(owner, "Уточнить условия")).text
    assert "55 USD/ч" in (await click(owner, "Ставка", picker)).text


def find_button(message, label):
    return next(
        button
        for row in message.reply_markup.inline_keyboard
        for button in row
        if button.text.startswith(label)
    )


async def test_bookmarks_across_dispatchers(tmp_path):
    path = tmp_path / "bot.sqlite"
    for restart in (False, True):
        world = Blueprint()
        world.add_private_chat(world.add_user(id=OWNER))
        async with open_database(path) as db:
            store = Store(db, OWNER, load_profile(EXAMPLE))
            async with build_environment(world, create_dispatcher(store)) as env:
                owner = env.user(OWNER)
                if not restart:
                    await owner.send("/saved")
                    assert "пока нет" in owner.chat.messages[-1].text
                    await owner.send("/demo ready")
                    item = owner.chat.messages[-1]
                    await owner.click(find_button(item, "Сохранить"), message=item)
                    assert "В закладках" in owner.chat.messages[-1].text
                    continue
                await owner.send("/saved")
                item = owner.chat.messages[-1]
                assert "45 USD/ч" in item.text and "В закладках" in item.text
                links = [b.url for b in item.reply_markup.inline_keyboard[1]]
                assert len(set(links)) == 2

                await owner.send("/demo rate")
                assert "55 USD/ч" in owner.chat.messages[-1].text
                await owner.click(find_button(item, "Скрыть"), message=item)
                assert isinstance(list(env.calls)[-1], AnswerCallbackQuery)
                await owner.send("/demo role")
                assert "В закладках" not in owner.chat.messages[-1].text
                before = len(list(env.calls))
                await owner.send("/saved")
                assert len(list(env.calls)) == before + 1
                updated = owner.chat.messages[-1]
                assert "55 USD/ч" in updated.text
                assert [b.url for b in updated.reply_markup.inline_keyboard[1]] == links
                await owner.click(find_button(updated, "Скрыть"), message=updated)
                assert owner.chat.messages[-1].text.startswith("Скрыто")
                await owner.send("/saved")
                assert "пока нет" in owner.chat.messages[-1].text
                await owner.send("/demo ready")
                hidden = owner.chat.messages[-1]
                await owner.click(find_button(hidden, "Вернуть"), message=hidden)
                assert "55 USD/ч" in owner.chat.messages[-1].text
                assert find_button(owner.chat.messages[-1], "Сохранить")


async def test_manual_merge_and_remove_bookmark(telegram):
    owner = telegram.user(OWNER)
    await owner.send("/demo ready")
    first = owner.chat.messages[-1]
    await owner.click(find_button(first, "Сохранить"), message=first)
    await owner.send("/demo similar")
    item = owner.chat.messages[-1]
    await owner.click(find_button(item, "Подробнее"), message=item)
    item = owner.chat.messages[-1]
    assert "Возможный дубль" in item.text
    await owner.click(find_button(item, "Объединить"), message=item)
    merged = owner.chat.messages[-1]
    assert "В закладках" in merged.text and "Возможный дубль" not in merged.text
    assert len(merged.reply_markup.inline_keyboard[1]) == 3
    await owner.click(find_button(merged, "Убрать"), message=merged)
    await owner.send("/saved")
    assert "пока нет" in owner.chat.messages[-1].text


async def click(owner, label, message=None):
    item = message or owner.chat.messages[-1]
    await owner.click(find_button(item, label), message=item)
    return owner.chat.messages[-1]


async def reply(owner, text):
    await owner.send(text, reply_to=owner.chat.messages[-1])
    return owner.chat.messages[-1]


async def test_manual_tracking_and_cancel(telegram, sessions):
    owner = telegram.user(OWNER)
    store = Store(sessions, OWNER, load_profile(EXAMPLE))
    await owner.send("/demo ready")
    card = owner.chat.messages[-1]
    await click(owner, "Черновик")
    blank = await click(owner, "Сделка", card)
    assert "Без статуса" in blank.text
    await owner.send("/applications")
    assert "пока нет" in owner.chat.messages[-1].text
    asked = await click(owner, "Уточнил", blank)
    await click(owner, "Уточнил", blank)
    assert isinstance(list(telegram.calls)[-1], AnswerCallbackQuery)
    assert len(await store.history(1)) == 1
    await click(owner, "Ответили на уточнение", asked)
    applied = await click(owner, "Откликнулся")
    await click(owner, "Канал связи")
    await reply(owner, "email")
    await click(owner, "Заметка")
    await reply(owner, "Проверить <смету> & сроки")
    assert "Проверить <смету> & сроки" in owner.chat.messages[-1].text
    await click(owner, "Ответили", applied)
    assert isinstance(list(telegram.calls)[-1], AnswerCallbackQuery)
    answered = await click(owner, "Ответили")
    prompt = await click(owner, "Договорились")
    await owner.send("/applications")
    assert "Ответили" in owner.chat.messages[-1].text
    assert "/continue" in owner.chat.messages[-1].text
    await owner.send("450 USD")
    assert "Ответь" in owner.chat.messages[-1].text
    await owner.send("/cancel")
    assert await store.form() is None
    await click(owner, "Договорились", answered)
    await owner.send("123 USD", reply_to=prompt)
    assert "Ответь" in owner.chat.messages[-1].text
    await owner.send("/continue")
    assert "сумму договора" in owner.chat.messages[-1].text
    await reply(owner, "45 EUR")
    assert "валюту" in owner.chat.messages[-1].text
    agreed = await reply(owner, "450 usd")
    assert "450,00 USD" in agreed.text and "Канал · email" in agreed.text
    history = await click(owner, "История")
    assert "Договорились" in history.text and "смету" in history.text
    earlier = await click(owner, "Раньше")
    assert "Ответили на уточнение" in earlier.text and "Уточнил" in earlier.text
    assert "450,00 USD" in (await click(owner, "К сделке")).text


async def test_payment_survives_restart_and_correction(tmp_path):
    path = tmp_path / "deals.sqlite"
    for restart in range(3):
        world = Blueprint()
        world.add_private_chat(world.add_user(id=OWNER))
        async with open_database(path) as db:
            store = Store(db, OWNER, load_profile(EXAMPLE))
            async with build_environment(world, create_dispatcher(store)) as env:
                owner = env.user(OWNER)
                if restart == 0:
                    await owner.send("/demo ready")
                    await click(owner, "Сделка")
                    await click(owner, "Откликнулся")
                    await click(owner, "Ответили")
                    await click(owner, "Договорились")
                    await reply(owner, "450 USD")
                    await click(owner, "В работе")
                    await click(owner, "Жду оплату")
                    assert "Проверь дату" in (await reply(owner, "31.02.2025")).text
                    waiting = await reply(owner, "22.12.2025")
                    await click(owner, "Оплачено")
                    await click(owner, "Оплачено", waiting)
                    assert isinstance(list(env.calls)[-1], AnswerCallbackQuery)
                    assert "Валюта сделки" in (await reply(owner, "410 RUB")).text
                    date_prompt = await reply(owner, "410,15")
                    assert "дату получения" in date_prompt.text
                    assert (await store.form()).amount == 41015
                    assert (await store.history(1))[0].deal.received is None
                elif restart == 1:
                    await owner.send("/continue")
                    assert "410,15 USD" in owner.chat.messages[-1].text
                    assert "в будущем" in (await reply(owner, "01.01.2999")).text
                    paid = await reply(owner, "20.12.2025")
                    assert "Оплачено" in paid.text and "410,15 USD" in paid.text
                    assert "450,00 USD" in paid.text
                    await click(owner, "Исправить платёж")
                    await reply(owner, "425.09 USD")
                    await reply(owner, "21.12.2025")
                    await owner.send("/demo rate")
                    assert "55 USD/ч" in owner.chat.messages[-1].text
                    await click(owner, "Скрыть")
                else:
                    await owner.send("/applications")
                    assert "Закрытые · 1" in owner.chat.messages[-1].text
                    final = await click(owner, "№1")
                    assert "450,00 USD" in final.text and "425,09 USD · 21.12.2025" in final.text
                    history = await click(owner, "История")
                    assert "410,15 USD" in history.text and "425,09 USD" in history.text
                    assert len(await store.history(1, limit=20)) == 7
                    undone = await click(owner, "Отменить последнее", final)
                    assert "410,15 USD" in undone.text
                    reopened = await click(owner, "Отменить последнее")
                    assert "Жду оплату" in reopened.text and "Получено" not in reopened.text
                    assert "Изменение отменено" in (await click(owner, "История")).text


async def test_application_pages_and_unpaid_outcome(telegram, sessions):
    owner = telegram.user(OWNER)
    store = Store(sessions, OWNER, load_profile(EXAMPLE))
    now = datetime.now(UTC)
    for i in range(8):
        (post,) = publications("ru", now)
        job = replace(post.job, url=f"https://example.org/{i}")
        (item,) = await store.ingest([replace(post, job=job, external_id=str(i))], now)
        await store.change(item.id, 0, Action.APPLY, now)
    await owner.send("/applications")
    first = owner.chat.messages[-1]
    assert "Активные · 8" in first.text and "№1 · " not in first.text
    last = await click(owner, "Следующие")
    assert "№1 · " in last.text
    await click(owner, "№1")
    await click(owner, "Закрыть без оплаты")
    assert len(await store.history(1)) == 1
    closed = await click(owner, "Сам отказался")
    assert "Сам отказался" in closed.text
    await owner.send("/applications")
    assert "Активные · 7" in owner.chat.messages[-1].text
    assert "Закрытые · 1" in (await click(owner, "Следующие")).text
    await click(owner, "№1")
    await click(owner, "Отменить последнее")
    await click(owner, "Отменить последнее")
    await owner.send("/applications")
    assert "Отменённые · 1" in (await click(owner, "Следующие")).text
