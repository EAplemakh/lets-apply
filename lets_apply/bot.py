from datetime import UTC, datetime

from aiogram import Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .demo import SCENARIOS, example
from .matching import assess
from .models import Outcome
from .presentation import action_text, card
from .profile import EXAMPLE, Profile, load_profile

HELP = (
    "Учебные карточки. Бот показывает текст только тебе.\n"
    "/start — Worldwide, условия нужно уточнить\n"
    "/demo ready — все условия подтверждены\n"
    "/demo ru — пример на русском\n"
    "/demo eu — только ЕС\n"
    "/demo paid — платный отклик\n"
    "/demo unknown — цена отклика неизвестна\n"
    "/demo fixed — фиксированная сумма без оценки часов"
)


class OwnerPrivateChat(Filter):
    def __init__(self, owner_id: int) -> None:
        self.owner_id = owner_id

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        message = event.message if isinstance(event, CallbackQuery) else event
        return (
            event.from_user is not None
            and event.from_user.id == self.owner_id
            and isinstance(message, Message)
            and message.chat.type == ChatType.PRIVATE
            and message.chat.id == self.owner_id
        )


def keyboard(
    scenario: str, outcome: Outcome, expanded: bool = False
) -> InlineKeyboardMarkup | None:
    if outcome == Outcome.HIDE:
        return None
    buttons = []
    if not expanded:
        buttons.append(
            InlineKeyboardButton(text="Подробнее", callback_data=f"demo:details:{scenario}")
        )
    if outcome == Outcome.FIT:
        buttons.append(
            InlineKeyboardButton(text="Черновик", callback_data=f"demo:draft:{scenario}")
        )
    else:
        buttons.append(
            InlineKeyboardButton(text="Уточнить условия", callback_data=f"demo:ask:{scenario}")
        )
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


async def start(message: Message, command: CommandObject, profile: Profile) -> None:
    scenario = "worldwide" if command.command == "start" else command.args
    if scenario not in SCENARIOS:
        await message.answer(HELP)
        return
    now = datetime.now(UTC)
    job = example(scenario, now)
    result = assess(job, profile, now)
    await message.answer(card(job, result), reply_markup=keyboard(scenario, result.outcome))


async def handle_button(query: CallbackQuery, profile: Profile) -> None:
    if not isinstance(query.message, Message):
        return
    _, action, scenario = (query.data or "").split(":", 2)
    if scenario not in SCENARIOS:
        await query.answer("Открой новый пример через /start")
        return
    now = datetime.now(UTC)
    job = example(scenario, now)
    result = assess(job, profile, now)
    markup = keyboard(scenario, result.outcome)
    for buttons in (query.message.reply_markup, markup):
        if not buttons or not any(
            b.callback_data == query.data for row in buttons.inline_keyboard for b in row
        ):
            await query.answer("Действие недоступно")
            return
    await query.answer()
    if action == "details":
        await query.message.edit_text(
            card(job, result, details=True),
            reply_markup=keyboard(scenario, result.outcome, expanded=True),
        )
    else:
        await query.message.answer(action_text(job, result, profile), parse_mode="HTML")


async def old_button(query: CallbackQuery) -> None:
    await query.answer("Карточка обновилась. Отправь /start")


def create_dispatcher(owner_id: int, profile: Profile | None = None) -> Dispatcher:
    router = Router(name="demo")
    owner = OwnerPrivateChat(owner_id)
    router.message.filter(owner)
    router.callback_query.filter(owner)
    router.message.register(start, CommandStart())
    router.message.register(start, Command("demo", "help"))
    router.callback_query.register(handle_button, F.data.regexp(r"^demo:\w+:"))
    router.callback_query.register(old_button, F.data == "demo:details")

    dispatcher = Dispatcher(profile=profile or load_profile(EXAMPLE))
    dispatcher.include_router(router)
    return dispatcher
