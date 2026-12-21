from unittest.mock import AsyncMock

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.test import Blueprint, BotTestEnvironment, build_environment
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from lets_apply.bot import create_dispatcher
from lets_apply.database import open_database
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


async def test_start_then_details(telegram: BotTestEnvironment):
    owner = telegram.user(OWNER)
    await owner.send("/start")
    card = owner.chat.messages[-1]
    original = card.text
    assert "Вымышленный заказ" in original
    assert "Проверить · 90/100" in original
    assert "Почему такой балл" not in original
    [button, ask], links, actions = card.reply_markup.inline_keyboard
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
