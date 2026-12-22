import os
import sqlite3
from datetime import UTC, datetime

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy import text

from lets_apply.applications import Action
from lets_apply.backup import DATABASE, WEEK, backup, generate_key, prune, restore
from lets_apply.collection import Batch
from lets_apply.database import open_database
from lets_apply.demo import publications
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.store import Store

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


@pytest.mark.parametrize("later", [False, True])
async def test_live_wal_restore_and_retention(tmp_path, later, monkeypatch):
    data = tmp_path / "data"
    target = tmp_path / "restore"
    directory = tmp_path / "backups"
    key = tmp_path / "backup.key"
    generate_key(key)
    assert key.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        generate_key(key)
    profile = load_profile(EXAMPLE)
    async with open_database(data / DATABASE) as sessions:
        store = Store(sessions, 101, profile)
        await store.complete_search("A", Batch(publications("ready", NOW)), NOW)
        item = await store.find("A", "ready", NOW)
        await store.mark(item, "saved")
        event = await store.change(item.id, 0, Action.APPLY, NOW)
        await store.change(item.id, event.id, Action.SUGGEST, NOW)
        await store.set_thresholds((78, 93))
        assert await store.claim(NOW)
        await store.set_paused(True)
        assert (data / (DATABASE + "-wal")).stat().st_size
        archive = backup(data, directory, key)
        assert archive and archive.stat().st_mode & 0o777 == 0o600
        assert b"SQLite format" not in archive.read_bytes()
        assert b"Paper Orchard" not in archive.read_bytes()
        assert key.read_bytes().strip() not in archive.read_bytes()
        await store.erase()
        assert backup(data, directory, key) is None

    wrong = tmp_path / "wrong.key"
    generate_key(wrong)
    with pytest.raises(InvalidToken):
        restore(archive, target, wrong)
    corrupt = tmp_path / "corrupt"
    corrupt.write_bytes(archive.read_bytes()[:-12])
    with pytest.raises(InvalidToken):
        restore(corrupt, target, key)
    assert not target.exists()
    stamp = NOW.timestamp() + (5 * 86400 if later else 1)
    monkeypatch.setattr("lets_apply.backup.time.time", lambda: stamp)
    restored = restore(archive, target, key)
    with pytest.raises(FileExistsError):
        restore(archive, target, key)
    async with open_database(restored) as sessions:
        store = Store(sessions, 101, profile)
        assert (await store.saved(NOW))[0].id == item.id
        assert await store.paused()
        assert (await store.preferences()).notify_fit == 78
        assert len(await store.history(item.id)) == 2
        assert (await store.instance()).restored_at == stamp
        assert len(await store.delivery_problems()) == (2 if later else 1)
        if not later:
            assert (await store.claim(datetime.fromtimestamp(stamp + WEEK, UTC))).event
        async with sessions() as session:
            assert await session.scalar(text("PRAGMA integrity_check")) == "ok"
            assert not (await session.execute(text("PRAGMA foreign_key_check"))).all()
    unrelated = directory / "other.fernet"
    unrelated.touch()
    os.utime(archive, (1, 1))
    prune(directory, WEEK)
    assert archive.exists()
    prune(directory, WEEK + 1)
    assert not archive.exists() and unrelated.exists()


def test_no_accidental_database_creation(tmp_path):
    key = tmp_path / "backup.key"
    generate_key(key)
    with pytest.raises(sqlite3.OperationalError):
        backup(tmp_path, tmp_path / "backups", key)
    assert not (tmp_path / DATABASE).exists()
