from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher

from lets_apply.__main__ import main


@pytest.fixture
def polling(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("OWNER_ID", raising=False)
    start = AsyncMock()
    monkeypatch.setattr(Dispatcher, "start_polling", start)
    return start


async def test_start_from_dotenv(polling, tmp_path):
    (tmp_path / ".env").write_text("BOT_TOKEN=123:dummy\nOWNER_ID=101\n")
    await main()
    polling.assert_awaited_once()
    assert polling.await_args.args[0].id == 123


async def test_missing_settings(polling):
    with pytest.raises(SystemExit, match="BOT_TOKEN.*OWNER_ID"):
        await main()
    polling.assert_not_awaited()


@pytest.mark.parametrize(
    ("token", "owner_id"),
    [("", "101"), ("invalid-token", "101"), ("123:dummy", "0"), ("123:dummy", "@name")],
)
async def test_invalid_settings_stop_before_polling(monkeypatch, polling, token, owner_id):
    monkeypatch.setenv("BOT_TOKEN", token)
    monkeypatch.setenv("OWNER_ID", owner_id)

    with pytest.raises(SystemExit, match="BOT_TOKEN.*OWNER_ID") as error:
        await main()

    polling.assert_not_awaited()
    if token:
        assert token not in str(error.value)


async def test_bot_is_not_the_owner(polling, tmp_path):
    (tmp_path / ".env").write_text("BOT_TOKEN=123:dummy\nOWNER_ID=123\n")
    with pytest.raises(SystemExit, match="ID бота"):
        await main()
    polling.assert_not_awaited()


async def test_invalid_profile_not_silently_replaced(polling, tmp_path):
    (tmp_path / "profile.yaml").write_text("invalid: [")
    with pytest.raises(SystemExit, match="Проверь YAML"):
        await main()
    polling.assert_not_awaited()


async def test_mounted_config_instead_of_local_dotenv(monkeypatch, polling, tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / ".env").write_text("BOT_TOKEN=bad\nOWNER_ID=invalid\n")
    (tmp_path / "profile.yaml").write_text("invalid: [")
    (config / ".env").write_text("BOT_TOKEN=123:dummy\nOWNER_ID=101\n")
    monkeypatch.setenv("LETS_APPLY_CONFIG", str(config))
    await main()
    polling.assert_awaited_once()
    assert polling.await_args.args[0].id == 123
    assert "workers" in polling.await_args.kwargs
