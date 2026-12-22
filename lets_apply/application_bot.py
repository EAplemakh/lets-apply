"""Owner-only Telegram screens for manual applications and payments."""

from datetime import datetime, timedelta

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .applications import INPUT, MSK, NEXT, PAYMENT, UNPAID, Action, Deal, Step, money
from .database import ApplicationEvent, ApplicationForm
from .models import Job, Outcome
from .store import Item, Store

STALE = "Сделка изменилась. Открой её заново через /applications."
PENDING = "Есть незавершённый ввод. /continue — продолжить, /cancel — отменить."


class DealButton(CallbackData, prefix="deal"):
    order_id: int
    revision: int
    action: str


class Page(CallbackData, prefix="deals"):
    order_id: int = 0  # Zero selects the list, a positive ID selects a deal's history.
    cursor: int = 0


def contains_button(markup: InlineKeyboardMarkup | None, data: str | None) -> bool:
    return bool(
        markup and any(b.callback_data == data for row in markup.inline_keyboard for b in row)
    )


def button(label: str, data: CallbackData) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data.pack())


def total(minor: int, currency: str | None) -> str:
    return f"{minor // 100},{minor % 100:02d} {currency}"


def step_text(step: Step) -> str:
    return f"{datetime.fromtimestamp(step.due, MSK):%d.%m.%Y %H:%M} МСК · {step.title}"


def summary(deal: Deal) -> str:
    lines = [str(deal.stage or "Без статуса")]
    if deal.step:
        lines.append("Следующий шаг · " + step_text(deal.step))
        if deal.step.payment:
            lines.append("Напоминание привязано к сроку оплаты.")
    if deal.expected:
        lines.append("Договорились на " + total(deal.expected, deal.currency))
    if deal.due:
        lines.append(f"Срок оплаты · {deal.due:%d.%m.%Y}")
    if deal.received and deal.paid_on:
        lines.append(f"Получено {total(deal.received, deal.currency)} · {deal.paid_on:%d.%m.%Y}")
    if deal.channel:
        lines.append(f"Канал · {deal.channel}")
    if deal.note:
        lines.append(f"Заметка · {deal.note}")
    return "\n".join(lines)


def controls(
    item: Item, revision: int, deal: Deal, closing: bool = False, offer: Step | None = None
) -> InlineKeyboardMarkup:
    def choice(action: Action, label: str = "") -> InlineKeyboardButton:
        data = DealButton(order_id=item.id, revision=revision, action=action.name)
        return button(label or str(action), data)

    rows: list[list[InlineKeyboardButton]] = []
    if closing:
        rows.extend([choice(action)] for action in UNPAID)
        back = DealButton(order_id=item.id, revision=revision, action="open")
        rows.append([button("Назад", back)])
        return InlineKeyboardMarkup(inline_keyboard=rows)
    if steps := NEXT.get(deal.stage):
        rows.append([choice(action) for action in steps])
    if deal.stage:
        if not deal.closed:
            if offer:
                stamp = datetime.fromtimestamp(offer.due, MSK)
                rows.append([choice(Action.SUGGEST, f"Напомнить {stamp:%d.%m в %H:%M} МСК")])
            if deal.step:
                rows.append([choice(Action.MOVE), choice(Action.DONE)])
                rows.append([choice(Action.PLAN, "Заменить шаг"), choice(Action.CANCEL)])
            else:
                rows.append([choice(Action.PLAN)])
        rows.append([choice(Action.NOTE), choice(Action.CHANNEL)])
        for action in (Action.EXPECTED, Action.DUE, Action.RECEIVED):
            if action in deal.actions():
                rows.append([choice(action)])
        if not deal.closed:
            close = DealButton(order_id=item.id, revision=revision, action="close")
            rows.append([button("Закрыть без оплаты", close)])
        rows.append([choice(Action.UNDO)])
    if revision:
        rows.append([button("История", Page(order_id=item.id))])
    if item.state != "hidden" and item.snapshot.result.outcome != Outcome.HIDE:
        rows.append(
            [
                InlineKeyboardButton(text=f"Источник {name}", url=url)
                for name, url in item.snapshot.links
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def heading(item: Item) -> str:
    job = item.snapshot.job
    title = " · ".join(filter(None, (job.company[:90], job.title[:150])))
    return f"Сделка №{item.id} · {title}"


def reminder(item: Item, event: ApplicationEvent) -> tuple[str, InlineKeyboardMarkup]:
    deal = event.deal
    return (
        f"Напоминание · {heading(item)}\n{summary(deal)}\n/applications — все сделки",
        controls(item, event.id, deal),
    )


async def show_deal(message: Message, store: Store, item: Item) -> None:
    latest = await store.history(item.id, limit=1)
    deal = latest[0].deal if latest else Deal()
    revision = latest[0].id if latest else 0
    lines = [heading(item)]
    if not item.snapshot.links:
        lines.append("Публикация закрыта")
    lines.append(summary(deal))
    offer = latest[0].suggestion if latest else None
    if offer and offer.due <= store.clock().timestamp():
        offer = None
    if offer:
        lines.append(f"Предложение · {step_text(offer)}. Для напоминания нажми кнопку.")
    if deal.step and deal.step.due <= store.clock().timestamp():
        lines.append("Срок шага наступил.")
        lines.extend(await warnings(store, deal.step))
    if not deal.stage:
        lines.append("Отметь, что уже сделал. Бот ничего не отправит заказчику.")
    lines.append("/applications — все сделки")
    await message.answer("\n".join(lines), reply_markup=controls(item, revision, deal, offer=offer))


async def warnings(store: Store, step: Step | None = None) -> list[str]:
    problems = await store.delivery_problems()
    if step:
        problems = [n for n in problems if n.kind == "step" and n.key == str(step.key)]
    lines = []
    for status, label in (("unknown", "Доставка не подтверждена"), ("failed", "Не доставлено")):
        affected = [n for n in problems if n.status == status]
        if affected:
            labels = {"card": "заказ", "step": "шаг сделки"}
            ids = [
                f"{labels[n.kind]} №{n.order_id}" if n.order_id else f"сводка {n.key}"
                for n in affected[:5]
            ]
            lines.append(f"{label} · {len(affected)} ({', '.join(ids)}). Сверь с чатом.")
    return lines


async def applications(
    message: Message, store: Store, offset: int = 0, *, today: bool = False
) -> None:
    entries = await store.applications()
    now = store.clock().timestamp()
    if today:
        entries = [(event, job) for event, job in entries if event.deal.step]
    if not entries:
        if not today:
            await message.answer("Сделок пока нет. Открой заказ и нажми «Сделка».")
        return
    groups: dict[str, list[tuple[ApplicationEvent, Deal, Job]]] = {
        "Просроченные": [],
        "Ближайшие": [],
        "Активные": [],
        "Закрытые": [],
        "Отменённые": [],
    }
    for event, job in entries:
        deal = event.deal
        group = "Закрытые" if deal.closed else "Активные" if deal.stage else "Отменённые"
        if deal.step:
            group = "Просроченные" if deal.step.due <= now else "Ближайшие"
        groups[group].append((event, deal, job))
    for group in ("Просроченные", "Ближайшие"):
        groups[group].sort(key=lambda row: row[1].step.due if row[1].step else 0)
    lines = ["Мои следующие шаги · /applications" if today else "Мои сделки · сначала по сроку"]
    if not today:
        problems = await store.delivery_problems()
        issues = {n.key: n.status for n in problems if n.kind == "step"}
    else:
        issues = {}
    if await store.form():
        lines.append(PENDING)
    rows: list[list[InlineKeyboardButton]] = []
    next_offset = offset + 7
    for group, items in groups.items():
        page = items[offset : offset + 7 - len(rows)]
        offset = max(0, offset - len(items))
        if not page:
            continue
        lines.append(f"\n{group} · {len(items)}")
        for event, deal, job in page:
            label = f"№{event.order_id} · {deal.stage or 'Без статуса'}"
            lines.append(" · ".join(filter(None, (label, job.company[:60], job.title[:100]))))
            if deal.step:
                lines.append(step_text(deal.step))
                status = issues.get(str(deal.step.key))
                if status:
                    lines.append(
                        "Доставка не подтверждена" if status == "unknown" else "Не доставлено"
                    )
            if deal.stage == Action.WAIT and deal.due and deal.expected:
                lines.append(f"{total(deal.expected, deal.currency)} до {deal.due:%d.%m.%Y}")
            elif deal.received and deal.paid_on:
                lines.append(f"{total(deal.received, deal.currency)} · {deal.paid_on:%d.%m.%Y}")
            data = DealButton(order_id=event.order_id, revision=event.id, action="open")
            rows.append([button(label, data)])
    if not today and next_offset < len(entries):
        rows.append([button("Следующие →", Page(cursor=next_offset))])
    if not rows:
        await message.answer("Список изменился. Открой /applications.")
        return
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def describe(event: ApplicationEvent) -> str:
    deal, action = event.deal, event.action
    if action == Action.UNDO:
        return "Изменение отменено. Восстановлено\n" + summary(deal)
    if action in (Action.SUGGEST, Action.PLAN, Action.MOVE) and deal.step:
        return f"{action} · {step_text(deal.step)}"
    if action == Action.CHANNEL:
        return f"Канал · {deal.channel}"
    if action == Action.NOTE:
        return f"Заметка · {deal.note}"
    if action in (Action.AGREE, Action.EXPECTED) and deal.expected:
        label = "Договорились" if action == Action.AGREE else "Сумма договора исправлена"
        return f"{label} · {total(deal.expected, deal.currency)}"
    if action in (Action.WAIT, Action.DUE) and deal.due:
        label = "Жду оплату" if action == Action.WAIT else "Срок оплаты исправлен"
        date_line = f"{label} · {deal.due:%d.%m.%Y}"
        if deal.step and deal.step.payment:
            date_line += "\nНапоминание · " + step_text(deal.step)
        return date_line
    if action in PAYMENT and deal.received and deal.paid_on:
        label = "Оплачено" if action == Action.PAID else "Платёж исправлен"
        return f"{label} · {total(deal.received, deal.currency)} · {deal.paid_on:%d.%m.%Y}"
    return str(action)


async def history(message: Message, store: Store, page: Page) -> None:
    events = await store.history(page.order_id, before=page.cursor, limit=5)
    lines = [f"История сделки №{page.order_id} · МСК · сначала новые"]
    for event in events[:4]:
        stamp = datetime.fromtimestamp(event.created, MSK)
        line = f"\n{stamp:%d.%m.%Y %H:%M} · {describe(event)}"
        if len("\n".join(lines)) + len(line) > 4000:
            break
        lines.append(line)
    rows = []
    shown = len(lines) - 1
    if len(events) > shown:
        rows.append([button("Раньше →", Page(order_id=page.order_id, cursor=events[shown - 1].id))])
    if events:
        rows.append(
            [
                button(
                    "К сделке",
                    DealButton(order_id=page.order_id, revision=events[0].id, action="open"),
                )
            ]
        )
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def navigate(query: CallbackQuery, callback_data: Page, store: Store) -> None:
    message = query.message
    if not isinstance(message, Message) or not contains_button(message.reply_markup, query.data):
        await query.answer("Действие недоступно")
        return
    await query.answer()
    if callback_data.order_id:
        await history(message, store, callback_data)
    else:
        await applications(message, store, callback_data.cursor)


def question(action: Action, deal: Deal, amount: int | None, now: datetime) -> str:
    if action == Action.PLAN:
        tomorrow = now.astimezone(MSK).date() + timedelta(days=1)
        return (
            "Введи ДД.ММ.ГГГГ ЧЧ:ММ и действие до 160 символов (МСК). "
            f"Например, {tomorrow:%d.%m.%Y} 10:00 Отправить оценку"
        )
    if action == Action.MOVE:
        return "На когда перенести? Введи ДД.ММ.ГГГГ ЧЧ:ММ (МСК)."
    if action == Action.NOTE:
        return "Напиши заметку до 500 символов. Предыдущая останется в истории."
    if action == Action.CHANNEL:
        return "Где общаетесь? До 60 символов, например email."
    if action in (Action.AGREE, Action.EXPECTED):
        if deal.received:
            return f"Введи сумму договора в {deal.currency}."
        return "Введи сумму договора и валюту, например 450 USD или 42000,50 RUB."
    if action in (Action.WAIT, Action.DUE):
        return "Когда ожидаешь оплату? Введи дату ДД.ММ.ГГГГ."
    if amount is None:
        return f"Сколько получил в {deal.currency}? Введи сумму, например 425,50."
    return f"Получено {total(amount, deal.currency)}. Введи дату получения ДД.ММ.ГГГГ (МСК)."


async def prompt(
    message: Message,
    store: Store,
    event: ApplicationEvent,
    action: Action,
    *,
    previous: int = 0,
    amount: int | None = None,
    error: str = "",
) -> None:
    text = question(action, event.deal, amount, store.clock())
    body = f"Сделка №{event.order_id} · {action}\n{text}"
    if error:
        body = f"{error}\n{body}"
    sent = await message.answer(
        body + "\nОтветь на это сообщение или /cancel.", reply_markup=ForceReply(force_reply=True)
    )
    form = ApplicationForm(
        owner_id=store.owner_id,
        order_id=event.order_id,
        revision=event.id,
        action=action,
        prompt_id=sent.message_id,
        amount=amount,
    )
    if not await store.save_form(form, previous):
        await message.answer("Этот запрос уже неактуален. Проверь /applications.")


async def handle_deal(query: CallbackQuery, callback_data: DealButton, store: Store) -> None:
    message, data = query.message, callback_data
    if not isinstance(message, Message) or not contains_button(message.reply_markup, query.data):
        await query.answer("Действие недоступно")
        return
    now = store.clock()
    item = await store.get(data.order_id, now)
    if not item:
        await query.answer(STALE)
        return
    if data.action == "open":
        await query.answer()
        await show_deal(message, store, item)
        return
    latest = await store.history(item.id, limit=1)
    current = latest[0] if latest else None
    deal = current.deal if current else Deal()
    if data.revision != (current.id if current else 0):
        await query.answer(STALE)
        return
    if data.action == "close" and deal.stage and not deal.closed:
        await query.answer()
        await message.answer(
            f"Сделка №{item.id} · почему закрываешь без оплаты?",
            reply_markup=controls(item, data.revision, deal, closing=True),
        )
        return
    action = Action.__members__.get(data.action)
    if action not in deal.actions():
        await query.answer("Действие недоступно")
        return
    if await store.form():
        await query.answer(PENDING, show_alert=True)
        return
    if action in INPUT and current:
        await query.answer()
        await prompt(message, store, current, action)
        return
    if not await store.change(item.id, data.revision, action, now):
        await query.answer(STALE)
        return
    await query.answer()
    await show_deal(message, store, item)


async def cancel(message: Message, store: Store) -> None:
    if await store.cancel_form():
        await message.answer("Ввод отменён. Сделка не изменилась. /applications")
    else:
        await message.answer("Нет незавершённого ввода.")


async def answer_form(message: Message, store: Store) -> None:
    form = await store.form()
    if not message.text:
        return
    if not form:
        if message.text.startswith("/continue"):
            await message.answer("Нет незавершённого ввода. Открой /applications.")
        return
    (current,) = await store.history(form.order_id, limit=1)
    if message.text.startswith("/continue"):
        await prompt(
            message, store, current, form.action, previous=form.prompt_id, amount=form.amount
        )
        return
    if not message.reply_to_message or message.reply_to_message.message_id != form.prompt_id:
        await message.answer("Ответь на последний вопрос бота. " + PENDING)
        return
    now = store.clock()
    try:
        if form.action in PAYMENT and form.amount is None:
            amount, _ = money(message.text, current.deal.currency)
            await prompt(
                message, store, current, form.action, previous=form.prompt_id, amount=amount
            )
            return
        saved = await store.change(
            form.order_id,
            form.revision,
            form.action,
            now,
            prompt_id=form.prompt_id,
            value=message.text,
        )
    except ValueError as exc:
        await prompt(
            message,
            store,
            current,
            form.action,
            previous=form.prompt_id,
            amount=form.amount,
            error=str(exc),
        )
        return
    if not saved:
        await message.answer(STALE)
        return
    item = await store.get(form.order_id, now)
    assert item
    await show_deal(message, store, item)


def register(router: Router) -> None:
    router.message.register(applications, Command("applications"))
    router.message.register(cancel, Command("cancel"))
    router.message.register(answer_form, Command("continue"))
    router.message.register(answer_form, F.text, ~F.text.startswith("/"))
    router.callback_query.register(navigate, Page.filter())
    router.callback_query.register(handle_deal, DealButton.filter())
