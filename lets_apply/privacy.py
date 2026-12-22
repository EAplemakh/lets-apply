"""Private settings and one-use confirmations, scoped to this dispatcher."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .application_bot import button, contains_button
from .store import Store

if TYPE_CHECKING:
    from .search import Workers

STOPPED = "Данные удалены. Сбор и запись остановлены до команды /start."
SCOPE = (
    "Удалятся заказы, публикации, отметки, сделки и их история, ввод, напоминания, "
    "очередь, пороги, пауза, состояние и ошибки поиска. Сбор остановится до /start. "
    "Останутся файлы настроек, чат Telegram и отдельные копии. "
    "Уже отправленный запрос отозвать нельзя."
)
PRIVACY = (
    "Бот принимает команды только от владельца в личном чате. "
    "В SQLite хранит ID владельца, объявления и оценки, выбор, параметры уведомлений, "
    "сделки с суммами и заметками, историю, сроки, номера сообщений и состояние поиска. "
    "Telegram получает команды, карточки, напоминания и черновики. "
    "Заказчикам и внешним моделям данные не отправляются.\n\n"
    "Заказ без отметок и истории сделок удаляется через 14 суток после того, "
    "как все публикации закрылись или вышли из выдачи. История ошибок — 14 суток. "
    "Остальные данные — до удаления. Срок для резервных копий — 7 суток, "
    "очистку запускает владелец.\n\n"
    "/delete_my_data — удаление с подтверждением. " + SCOPE
)
STALE = "Кнопка устарела. Открой команду заново."


class Edit(CallbackData, prefix="settings"):
    token: str
    field: Literal["fit", "check", "reset", "pause", "resume"]
    delta: int = 0


class Erase(CallbackData, prefix="erase"):
    token: str
    confirm: bool


async def stopped(event: Message, store: Store) -> bool:
    return await store.stopped()


async def privacy(message: Message) -> None:
    await message.answer(PRIVACY)


async def inactive(message: Message) -> None:
    await message.answer(STOPPED)


async def unavailable(query: CallbackQuery, store: Store) -> bool | dict[str, str]:
    instance = await store.instance()
    if instance.stopped:
        return {"reason": STOPPED}
    # Restoring also rewinds SQLite sequences. Never apply a pre-restore button
    # to an order or event that may now have the same number.
    if isinstance(query.message, Message):
        stamp = query.message.edit_date or query.message.date
        if (stamp if isinstance(stamp, int) else stamp.timestamp()) <= instance.restored_at:
            return {"reason": STALE}
    return False


async def inactive_click(query: CallbackQuery, reason: str) -> None:
    await query.answer(reason)


@dataclass
class Controls:
    settings_token: str = ""
    confirmation: tuple[str, int, datetime] | None = None

    async def screen(self, store: Store) -> tuple[str, InlineKeyboardMarkup]:
        token = self.settings_token = secrets.token_hex(8)
        profile = store.profile
        values = await store.preferences() or profile
        paused = await store.paused()
        body = (
            f"Уведомления о находках · {'пауза' if paused else 'включены'}\n"
            f"Подходит от {values.notify_fit} · Проверить от {values.notify_check} из 100\n"
            f"Пороги из {'YAML' if values is profile else 'Telegram'}\n"
            f"Занятость {profile.hours_min}–{profile.hours_max} ч в неделю · "
            f"созвонов до {profile.max_calls}\n"
            "Изменения действуют сразу, включая ещё не отправленные находки. "
            "Пауза не отключает напоминания по сделкам.\n/privacy — данные и удаление"
        )
        rows = []
        for field, name, value in (
            ("fit", "Подходит", values.notify_fit),
            ("check", "Проверить", values.notify_check),
        ):
            rows.append(
                [
                    button(f"{name} {delta:+d}", Edit(token=token, field=field, delta=delta))
                    for delta in (-5, -1, 1, 5)
                    if 0 <= value + delta <= 100
                ]
            )
        if values is not profile:
            rows.append([button("Вернуть пороги из YAML", Edit(token=token, field="reset"))])
        rows.append(
            [
                button(
                    "Возобновить" if paused else "Пауза",
                    Edit(token=token, field="resume" if paused else "pause"),
                )
            ]
        )
        return body, InlineKeyboardMarkup(inline_keyboard=rows)

    async def settings(self, message: Message, store: Store) -> None:
        body, markup = await self.screen(store)
        await message.answer(body, reply_markup=markup)

    async def edit(self, query: CallbackQuery, callback_data: Edit, store: Store) -> None:
        data = callback_data
        message = query.message
        if (
            not isinstance(message, Message)
            or data.token != self.settings_token
            or not contains_button(message.reply_markup, query.data)
        ):
            await query.answer(STALE)
            return
        self.settings_token = ""
        if data.field in ("pause", "resume"):
            await store.set_paused(data.field == "pause")
        elif data.field == "reset":
            await store.set_thresholds(None)
        else:
            values = await store.preferences() or store.profile
            fit, check = values.notify_fit, values.notify_check
            if data.field == "fit":
                fit += data.delta
            else:
                check += data.delta
            if data.delta not in (-5, -1, 1, 5) or not (0 <= fit <= 100 and 0 <= check <= 100):
                await query.answer(STALE)
                return
            await store.set_thresholds((fit, check))
        await query.answer()
        body, markup = await self.screen(store)
        await message.edit_text(body, reply_markup=markup)

    async def request(self, message: Message, store: Store) -> None:
        self.confirmation = None
        token = secrets.token_hex(16)
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    button("Отмена", Erase(token=token, confirm=False)),
                    button("Удалить мои данные", Erase(token=token, confirm=True)),
                ]
            ]
        )
        prompt = await message.answer(
            "Удалить данные без возможности отмены? Подтверждение действует 5 минут.\n" + SCOPE,
            reply_markup=markup,
        )
        self.confirmation = (token, prompt.message_id, store.clock() + timedelta(minutes=5))

    async def erase(
        self,
        query: CallbackQuery,
        callback_data: Erase,
        store: Store,
        workers: Workers | None = None,
    ) -> None:
        message = query.message
        if (
            not isinstance(message, Message)
            or not self.confirmation
            or self.confirmation[:2] != (callback_data.token, message.message_id)
            or store.clock() >= self.confirmation[2]
            or not contains_button(message.reply_markup, query.data)
        ):
            await query.answer(STALE)
            return
        self.confirmation = None
        if not callback_data.confirm:
            await query.answer()
            await message.edit_text("Удаление отменено.")
            return
        self.settings_token = ""
        if workers:
            await workers.stop()
        try:
            await store.erase()
        except Exception:
            if workers:
                await workers.start()
            raise
        await query.answer()
        await message.edit_text(STOPPED + " Чат, файлы и копии нужно удалить отдельно.")

    async def restart(self, message: Message, store: Store, workers: Workers | None = None) -> None:
        await store.restart()
        if workers:
            await workers.start()
        await message.answer("Сбор возобновлён с пустой базой. /settings · /sources")


def register(router: Router) -> None:
    controls = Controls()
    router.message.register(privacy, Command("privacy"))
    router.message.register(controls.restart, CommandStart(deep_link=False), stopped)
    router.message.register(inactive, stopped)
    router.callback_query.register(inactive_click, unavailable)
    router.message.register(controls.settings, Command("settings"))
    router.message.register(controls.request, Command("delete_my_data"))
    router.callback_query.register(controls.edit, Edit.filter())
    router.callback_query.register(controls.erase, Erase.filter())
