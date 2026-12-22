"""Telegram's native command menu for the owner's private chat."""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat, MenuButtonCommands

COMMANDS = {
    "today": "Находки за сутки и ближайшие дела",
    "check": "Заказы, где нужно уточнить условия",
    "saved": "Мои закладки",
    "applications": "Сделки, напоминания и оплата",
    "help": "Как искать заказы и вести сделки",
    "start": "Последняя подборка заказов",
    "demo": "Попробовать на учебном заказе",
    "settings": "Настроить уведомления",
    "pause": "Приостановить уведомления о заказах",
    "resume": "Возобновить уведомления о заказах",
    "sources": "Проверить источники и время поиска",
    "pilot": "Статистика за 14 дней",
    "continue": "Продолжить ввод по сделке",
    "cancel": "Отменить ввод по сделке",
    "privacy": "Какие данные хранит бот",
    "delete_my_data": "Удалить мои данные с подтверждением",
}

HELP = (
    "<b>С чего начать</b>\n"
    "Я ищу заказы по твоему профилю. Открой «Меню» рядом с полем ввода "
    "или нажми команду в этом сообщении.\n\n"
    "1. Открой /today — там находки за сутки и ближайшие дела. "
    "Выбери «Открыть карточку», затем «Подробнее», чтобы увидеть оценку.\n"
    "2. Нажми «Черновик» для отклика или «Уточнить условия» для вопросов. "
    "Проверь текст и отправь его заказчику сам.\n"
    "3. После отправки нажми «Сделка» → «Уточнил» или «Откликнулся». "
    "Выбери, когда напомнить о следующем шаге.\n\n"
    "<b>Заказы и сделки</b>\n"
    "/start — последняя подборка\n"
    "/check — заказы с неясными условиями\n"
    "/saved — всё, что ты отметил кнопкой «Сохранить»\n"
    "/applications — сделки, сроки и оплата\n"
    "/continue и /cancel — продолжить или отменить ввод по сделке\n\n"
    "<b>Поиск и уведомления</b>\n"
    "/settings — с какого балла присылать заказы\n"
    "/pause и /resume — выключить и включить уведомления о находках. "
    "Поиск и напоминания по сделкам продолжатся.\n"
    "/sources — когда проверялись источники и были ли ошибки\n"
    "/pilot — статистика за 14 дней без учебных заказов\n"
    "/privacy — хранение данных и /delete_my_data с подтверждением\n\n"
    "<b>Попробуй на примере</b>\n"
    "Кнопка ниже откроет учебный заказ (<code>/demo ready</code>). "
    "Другие примеры — /demo. Вернуться к этой подсказке — /help."
)


class CommandMenu:
    def __init__(self, owner_id: int) -> None:
        self.owner_id = owner_id
        self.retry = False

    async def publish(self, bot: Bot) -> None:
        try:
            await bot.set_my_commands(
                commands=[
                    BotCommand(command=name, description=text) for name, text in COMMANDS.items()
                ],
                scope=BotCommandScopeChat(chat_id=self.owner_id),
                request_timeout=5,
            )
            await bot.set_chat_menu_button(
                chat_id=self.owner_id, menu_button=MenuButtonCommands(), request_timeout=5
            )
        except TelegramAPIError:
            # A new owner may not have opened the chat yet. Keep polling.
            self.retry = True
            logging.getLogger(__name__).warning("Не удалось обновить меню Telegram")
        else:
            self.retry = False
