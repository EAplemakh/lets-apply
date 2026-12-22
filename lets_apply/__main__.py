import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.token import TokenValidationError
from pydantic import PositiveInt, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from .bot import create_dispatcher
from .database import open_database
from .feeds import load_feeds
from .http import client
from .profile import load_profile
from .search import background
from .sources import HIMALAYAS, HN, feed_source
from .store import Store


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", hide_input_in_errors=True)

    bot_token: SecretStr
    owner_id: PositiveInt


async def main() -> None:
    config = Path(os.environ.get("LETS_APPLY_CONFIG", "."))
    try:
        profile = load_profile(config / "profile.yaml")
        feeds = load_feeds(config / "feeds.yaml")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    try:
        settings = Settings(_env_file=config / ".env")
        bot = Bot(
            token=settings.bot_token.get_secret_value(),
            default=DefaultBotProperties(link_preview_is_disabled=True),
        )
    except (ValidationError, TokenValidationError):
        raise SystemExit(
            "Проверь BOT_TOKEN и OWNER_ID в .env или окружении. "
            "Нужны токен от BotFather и положительный числовой ID владельца."
        ) from None

    if bot.id == settings.owner_id:
        raise SystemExit("В OWNER_ID нужен ID личного аккаунта, указан ID бота.")
    async with open_database(Path("data/lets_apply.sqlite")) as sessions:
        store = Store(sessions, settings.owner_id, profile)
        sources = (HIMALAYAS, HN, *(feed_source(feed) for feed in feeds))
        dispatcher = create_dispatcher(store, sources)
        print(
            "Запускаю polling. Отправь /start боту в личном чате. Для остановки нажми Ctrl+C.",
            flush=True,
        )
        async with (
            bot,
            client(feeds=(feed.url for feed in feeds)) as http,
            background(store, http, bot, sources) as workers,
        ):
            await dispatcher.start_polling(bot, close_bot_session=False, workers=workers)


class SafeFormatter(logging.Formatter):
    """Third-party exceptions and URLs may contain credentials, chat or posting data."""

    def format(self, record: logging.LogRecord) -> str:
        component = record.name.split(".")[0]
        if component not in {"aiogram", "asyncio", "httpx", "sqlalchemy", "lets_apply"}:
            component = "runtime"
        if record.name == "lets_apply.search" and record.msg in (
            "Search: %s",
            "Outbox: %s",
            "Cleanup: %s",
            "Telegram: %s",
        ):
            component = record.msg.split(":")[0]
        return f"{record.levelname} · {component}"


def run() -> None:
    os.umask(0o077)
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logging.captureWarnings(True)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit(
            "Ошибка запуска или работы бота. Проверь доступ, настройки и базу."
        ) from None


if __name__ == "__main__":
    run()
