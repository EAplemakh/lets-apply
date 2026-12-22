import json
from datetime import datetime
from itertools import batched
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import application_bot, privacy
from .application_bot import button, contains_button
from .demo import DEMO_COMMANDS, changed_rate, publications
from .menu import HELP, CommandMenu
from .models import Outcome
from .pilot import pilot
from .presentation import action_text, card
from .sources import SOURCES, Source
from .store import Item, Store

STALE = "Карточка изменилась. Открой её заново через /start, /today, /check, /saved или /demo."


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


class Button(CallbackData, prefix="job"):
    action: str
    order_id: int
    revision: int
    expanded: bool
    other_id: int = 0
    other_revision: int = 0


def keyboard(
    item: Item, expanded: bool = False, other: Item | None = None
) -> InlineKeyboardMarkup | None:
    def button(label: str, action: str, candidate: Item | None = None) -> InlineKeyboardButton:
        data = Button(
            action=action,
            order_id=item.id,
            revision=item.revision,
            expanded=expanded,
            other_id=candidate.id if candidate else 0,
            other_revision=candidate.revision if candidate else 0,
        )
        return InlineKeyboardButton(text=label, callback_data=data.pack())

    if not item.snapshot.links:
        return None
    if item.state == "hidden":
        return InlineKeyboardMarkup(inline_keyboard=[[button("Вернуть", "restore")]])
    outcome = item.snapshot.result.outcome
    if outcome == Outcome.HIDE and item.state != "saved":
        return None
    rows: list[list[InlineKeyboardButton]] = []
    if outcome != Outcome.HIDE:
        buttons = [] if expanded else [button("Подробнее", "details")]
        if outcome == Outcome.FIT:
            buttons.append(button("Черновик", "draft"))
        else:
            buttons.append(button("Уточнить условия", "ask"))
        rows.append(buttons)
        rows.append(
            [
                InlineKeyboardButton(text=f"Источник {name}", url=url)
                for name, url in item.snapshot.links
            ]
        )
        if url := item.snapshot.job.application_url:
            rows.append([InlineKeyboardButton(text="Открыть форму на Himalayas", url=url)])
        rows.append([button("Сделка", "deal")])
    bookmark = (
        button("Убрать из закладок", "remove")
        if item.state == "saved"
        else button("Сохранить", "save")
    )
    rows.append([bookmark, button("Скрыть", "hide")])
    if expanded and other:
        rows.append([button(f"Объединить с №{other.id}", "merge", other)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render(item: Item, expanded: bool = False, other: Item | None = None) -> str:
    if not item.snapshot.links:
        return "Публикация закрыта"
    if item.state == "hidden":
        return f"Скрыто · {item.snapshot.job.title}"
    body = card(
        item.snapshot.job, item.snapshot.result, details=expanded, links=item.snapshot.links
    )
    if item.state == "saved":
        body += "\nВ закладках · /saved"
    if other:
        job = other.snapshot.job
        body += f"\n\nТекущая публикация №{item.id}\n{item.snapshot.job.text[:800]}"
        body += f"\n\nВозможный дубль №{other.id} · {job.company} · {job.title}"
        body += f"\n{job.text[:800]}\n" + "\n".join(url for _, url in other.snapshot.links)
    return body if len(body) <= 4000 else body[:3999] + "…"


def overview(
    items: list[Item], title: str, error: bool = False
) -> tuple[str, InlineKeyboardMarkup | None]:
    lines = [title]
    if error:
        lines.append("Есть ошибки сбора. Подробности в /sources.")
    if not items and not error:
        lines.append("Совпадений пока нет. Поиск продолжится автоматически.")
    rows: list[list[InlineKeyboardButton]] = []
    for outcome in (Outcome.FIT, Outcome.CHECK):
        group = [i for i in items if i.snapshot.result.outcome == outcome]
        if not group:
            continue
        lines.append(f"\n{outcome} · {len(group)}")
        for item in group:
            result = item.snapshot.result
            index = len(rows) + 1
            names = ", ".join(dict.fromkeys(name for name, _ in item.snapshot.links))
            lines.append(f"{index}. {result.score}/100 · {names} · {item.snapshot.job.title[:100]}")
            if result.reasons:
                lines.append(" · ".join(result.reasons)[:230])
            data = Button(action="open", order_id=item.id, revision=item.revision, expanded=False)
            rows.append(
                [InlineKeyboardButton(text=f"{index}. Открыть карточку", callback_data=data.pack())]
            )
    lines.append("\n/today · /check · /saved · /applications — сделки · /help — команды и примеры")
    if any(name == "Himalayas" for i in items for name, _ in i.snapshot.links):
        rows.append([InlineKeyboardButton(text="Источник Himalayas", url="https://himalayas.app")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def local_time(stamp: int | None) -> str:
    if stamp is None:
        return "—"
    return datetime.fromtimestamp(stamp, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M")


async def sources(message: Message, store: Store, active_sources: tuple[Source, ...]) -> None:
    lines = ["Сбор объявлений · МСК"]
    if await store.paused():
        lines.append("Уведомления на паузе · /resume")
    for source in active_sources:
        state = await store.source_state(source.name)
        lines.append(f"\n{source.name} · каждые {source.interval // 60} мин")
        if not state:
            lines.append("Первый обход ещё не завершён")
            continue
        lines.append(f"Попытка {local_time(state.attempt)} · успех {local_time(state.success)}")
        lines.append(f"Следующий обход {local_time(state.due)}")
        if state.error:
            lines.append(f"Ошибка · {state.error} · подряд {state.failures}")
        if state.success is not None or state.errors:
            if source.feed_url and not state.pages:
                lines.append("HTTP 304 · лента не изменилась")
            else:
                lines.append(f"Последний сбор · новых {state.added} · дублей {state.duplicates}")
            if state.errors:
                kind = "XML и записей" if source.feed_url else "комментариев"
                lines.append(f"Частичный сбор · ошибок {kind} {state.errors}")
            reasons = json.loads(state.reasons or "{}")
            if reasons:
                lines.append("Отсев · " + ", ".join(f"{r} ({n})" for r, n in reasons.items()))
        if len("\n".join(lines)) > 3000:
            await message.answer("\n".join(lines))
            lines.clear()
    if lines:
        await message.answer("\n".join(lines))


class Demo(CallbackData, prefix="example"):
    scenario: str


async def start(
    message: Message,
    command: CommandObject,
    store: Store,
    active_sources: tuple[Source, ...],
    menu: CommandMenu,
    bot: Bot,
) -> None:
    if menu.retry:
        await menu.publish(bot)
    if command.command == "help":
        help_markup = InlineKeyboardMarkup(
            inline_keyboard=[[button("Открыть учебный заказ", Demo(scenario="ready"))]]
        )
        await message.answer(HELP, parse_mode="HTML", reply_markup=help_markup)
        return
    if command.command == "start":
        now = store.clock()
        states = [await store.source_state(source.name) for source in active_sources]
        if any(states):
            items = {}
            for state in states:
                if state:
                    for found in await store.recent(state.source, now):
                        items[found.id] = found
            best = sorted(items.values(), key=lambda i: i.snapshot.result.score or 0, reverse=True)
            errors = any(s and (s.error or s.errors) for s in states)
            body, markup = overview(best[:7], "Последние находки", errors)
            await message.answer(body, reply_markup=markup)
            return
    scenario = "worldwide" if command.command == "start" else command.args
    if not scenario or scenario not in DEMO_COMMANDS:
        choices = [button(label, Demo(scenario=name)) for name, label in DEMO_COMMANDS.items()]
        markup = InlineKeyboardMarkup(
            inline_keyboard=[list(row) for row in batched(choices, 2, strict=False)]
        )
        await message.answer(
            "Выбери вымышленный заказ. Начни с «Готов к отклику», чтобы попробовать «Черновик».",
            reply_markup=markup,
        )
        return
    await show_demo(message, store, scenario)


async def select_demo(query: CallbackQuery, callback_data: Demo, store: Store) -> None:
    message = query.message
    if (
        not isinstance(message, Message)
        or callback_data.scenario not in DEMO_COMMANDS
        or not contains_button(message.reply_markup, query.data)
    ):
        await query.answer("Действие недоступно")
        return
    await query.answer()
    await show_demo(message, store, callback_data.scenario)


async def show_demo(message: Message, store: Store, scenario: str) -> None:
    now = store.clock()
    name = "ready" if scenario == "rate" else scenario
    item = await store.find("A", name, now)
    if not item:
        (item,) = await store.ingest(publications(name, now), now)
    if scenario == "rate":
        (item,) = await store.ingest([changed_rate(item.snapshot.job.discovered_at, now)], now)
    await message.answer(render(item), reply_markup=keyboard(item))


async def notifications(message: Message, command: CommandObject, store: Store) -> None:
    pause = command.command == "pause"
    await store.set_paused(pause)
    if pause:
        await message.answer(
            "Уведомления на паузе. Поиск и напоминания по сделкам работают. "
            "Находки доступны в /today и /check. "
            "Чтобы получить накопившиеся уведомления, отправь /resume."
        )
    else:
        await message.answer("Уведомления включены. Отправлю накопившиеся находки по очереди.")


async def browse(
    message: Message, command: CommandObject, store: Store, active_sources: tuple[Source, ...]
) -> None:
    checks = command.command == "check"
    names = tuple(s.name for s in active_sources)
    items = await store.browse(names, store.clock(), checks=checks)
    if checks:
        await show_checks(message, items)
        return
    count = sum(i.snapshot.result.outcome == Outcome.CHECK for i in items)
    title = f"Находки за последние 24 часа · всего {len(items)} · для проверки {count}"
    problems = await application_bot.warnings(store)
    if problems:
        await message.answer("\n".join(problems))
    body, markup = overview(items[:7], title)
    await message.answer(body, reply_markup=markup)
    await application_bot.applications(message, store, today=True)


class CheckPage(CallbackData, prefix="checks"):
    before: int


async def show_checks(message: Message, items: list[Item]) -> None:
    body, markup = overview(items[:7], "Нужно уточнить условия · сначала новые")
    if markup and len(items) > 7:
        data = CheckPage(before=items[6].id)
        markup.inline_keyboard.append(
            [InlineKeyboardButton(text="Следующие →", callback_data=data.pack())]
        )
    await message.answer(body, reply_markup=markup)


async def next_checks(
    query: CallbackQuery, callback_data: CheckPage, store: Store, active_sources: tuple[Source, ...]
) -> None:
    message = query.message
    if not isinstance(message, Message) or not contains_button(message.reply_markup, query.data):
        await query.answer("Действие недоступно")
        return
    await query.answer()
    names = tuple(s.name for s in active_sources)
    items = await store.browse(names, store.clock(), checks=True, before=callback_data.before)
    await show_checks(message, items)


async def saved(message: Message, store: Store) -> None:
    items = await store.saved(store.clock())
    if not items:
        await message.answer("Закладок пока нет. Открой /start и нажми «Сохранить».")
    for item in items:
        await message.answer(render(item), reply_markup=keyboard(item))


async def handle_button(query: CallbackQuery, callback_data: Button, store: Store) -> None:
    if not isinstance(query.message, Message):
        return
    if not contains_button(query.message.reply_markup, query.data):
        await query.answer("Действие недоступно")
        return
    now = store.clock()
    data = callback_data
    item = await store.get(data.order_id, now)
    if not item or item.revision != data.revision:
        await query.answer(STALE)
        return
    if (
        data.action == "open"
        and item.state != "hidden"
        and item.snapshot.result.outcome != Outcome.HIDE
    ):
        await query.answer()
        await query.message.answer(render(item), reply_markup=keyboard(item))
        return
    other = await store.suggestion(item, now) if data.action == "merge" else None
    if not contains_button(keyboard(item, data.expanded, other), query.data):
        await query.answer("Действие недоступно")
        return

    if data.action == "deal":
        await query.answer()
        await application_bot.show_deal(query.message, store, item)
        return

    if data.action in ("ask", "draft"):
        await query.answer()
        body = action_text(item.snapshot.job, item.snapshot.result, store.profile)
        await query.message.answer(body, parse_mode="HTML")
        return

    if data.action == "merge" and other:
        item = await store.merge(item, other, now)
    elif data.action == "save":
        item = await store.mark(item, "saved")
    elif data.action == "hide":
        item = await store.mark(item, "hidden")
    elif data.action in ("restore", "remove"):
        item = await store.mark(item, "new")
    if item is None:
        await query.answer(STALE)
        return

    expanded = (data.expanded or data.action == "details") and item.state != "hidden"
    other = await store.suggestion(item, now) if expanded else None
    await query.answer()
    await query.message.edit_text(
        render(item, expanded, other), reply_markup=keyboard(item, expanded, other)
    )


async def old_button(query: CallbackQuery) -> None:
    await query.answer("Действие недоступно")


def create_dispatcher(store: Store, active_sources: tuple[Source, ...] = SOURCES) -> Dispatcher:
    router = Router(name="orders")
    owner = OwnerPrivateChat(store.owner_id)
    router.message.filter(owner)
    router.callback_query.filter(owner)
    privacy.register(router)
    router.message.register(start, CommandStart())
    router.message.register(start, Command("demo", "help"))
    router.message.register(pilot, Command("pilot"))
    router.message.register(sources, Command("sources"))
    router.message.register(browse, Command("today", "check"))
    router.message.register(notifications, Command("pause", "resume"))
    router.message.register(saved, Command("saved"))
    router.callback_query.register(select_demo, Demo.filter())
    router.callback_query.register(handle_button, Button.filter())
    router.callback_query.register(next_checks, CheckPage.filter())
    application_bot.register(router)
    router.callback_query.register(old_button)

    menu = CommandMenu(store.owner_id)
    dispatcher = Dispatcher(
        store=store,
        active_sources=active_sources,
        menu=menu,
        # Finish binding a ForceReply prompt before processing the user's next update.
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.startup.register(menu.publish)
    dispatcher.include_router(router)
    return dispatcher
