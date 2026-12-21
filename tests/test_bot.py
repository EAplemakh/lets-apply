from unittest.mock import AsyncMock

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.test import Blueprint, BotTestEnvironment, build_environment
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from lets_apply.bot import create_dispatcher

OWNER = 101
OTHER = 202


@pytest.fixture
async def telegram():
    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    async with build_environment(world, create_dispatcher(OWNER)) as env:
        yield env


async def test_start_then_details(telegram: BotTestEnvironment):
    owner = telegram.user(OWNER)
    await owner.send("/start")
    card = owner.chat.messages[-1]
    original = card.text
    assert "Вымышленный заказ" in original
    assert "Проверить · 90/100" in original
    assert "Почему такой балл" not in original
    [[button, ask]] = card.reply_markup.inline_keyboard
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
    [[remaining]] = expanded.reply_markup.inline_keyboard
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
    [[_, button]] = item.reply_markup.inline_keyboard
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


@pytest.mark.parametrize("data", ["demo:draft:worldwide", "demo:draft:ready"])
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


async def test_help_and_local_profile():
    from lets_apply.profile import EXAMPLE, load_profile

    profile = load_profile(EXAMPLE).model_copy(update={"hours_min": 16, "hours_max": 20})
    world = Blueprint()
    world.add_private_chat(world.add_user(id=OWNER))
    async with build_environment(world, create_dispatcher(OWNER, profile)) as telegram:
        owner = telegram.user(OWNER)
        await owner.send("/help")
        assert "/demo ready" in owner.chat.messages[-1].text
        await owner.send("/start")
        assert "65/100" in owner.chat.messages[-1].text
