"""Offline administration. Only the snapshot command needs access to a live database."""

import argparse
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from cryptography.fernet import Fernet, InvalidToken

DATABASE = "lets_apply.sqlite"
ARCHIVE = re.compile(r"lets_apply-\d{8}T\d{12}Z\.fernet")
WEEK = 7 * 86400


def generate_key(path: Path) -> None:
    with open(path, "xb", opener=private_file) as file:
        file.write(Fernet.generate_key() + b"\n")


def private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def validate(db: sqlite3.Connection) -> None:
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone()
        or not db.execute("SELECT version_num FROM alembic_version").fetchone()
    ):
        raise ValueError("Invalid snapshot")
    db.execute("SELECT owner_id, status FROM outbox LIMIT 0")


def prune(directory: Path, now: float) -> None:
    for path in directory.iterdir():
        if ARCHIVE.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            if path.stat().st_mtime <= now - WEEK:
                path.unlink()


def backup(data: Path, directory: Path, key: Path) -> Path | None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    prune(directory, time.time())
    cipher = Fernet(key.read_bytes().strip())
    uri = (data / DATABASE).resolve().as_uri() + "?mode=ro"
    # Keep plaintext off the backup volume. The pilot database must fit in memory.
    with (
        closing(sqlite3.connect(uri, uri=True)) as src,
        closing(sqlite3.connect(":memory:")) as dst,
    ):
        src.backup(dst)
        validate(dst)
        if dst.execute("SELECT 1 FROM instance WHERE stopped").fetchone():
            return None
        encrypted = cipher.encrypt(dst.serialize())
    name = datetime.now(UTC).strftime("lets_apply-%Y%m%dT%H%M%S%fZ.fernet")
    archive = directory / name
    with NamedTemporaryFile(dir=directory) as output:
        output.write(encrypted)
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, archive)
    return archive


def restore(archive: Path, target: Path, key: Path) -> Path:
    cipher = Fernet(key.read_bytes().strip())
    payload = cipher.decrypt(archive.read_bytes())
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise FileExistsError("Restore requires an empty directory")
    with TemporaryDirectory(dir=target) as temp:
        snapshot = Path(temp) / DATABASE
        with open(snapshot, "xb", opener=private_file) as file:
            file.write(payload)
        with closing(sqlite3.connect(snapshot)) as db:
            validate(db)
            # Telegram may have accepted these after the snapshot. Require manual review.
            with db:
                now = int(time.time())
                db.execute("UPDATE instance SET restored_at=?", (now,))
                db.execute(
                    """UPDATE outbox SET status='unknown'
                    WHERE status='sending' OR (status='pending' AND due <= ?)""",
                    (now,),
                )
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            validate(db)
        os.link(snapshot, target / DATABASE)
    return target / DATABASE


def main() -> None:
    parser = argparse.ArgumentParser(description="Согласованные зашифрованные копии SQLite")
    parser.add_argument("--key", type=Path, default=Path("secrets/backup.key"))
    parser.add_argument("--directory", type=Path, default=Path("backups"))
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("keygen")
    commands.add_parser("prune")
    commands.add_parser("create").add_argument("--data", type=Path, default=Path("data"))
    read = commands.add_parser("restore")
    read.add_argument("archive", type=Path)
    read.add_argument("--target", type=Path, default=Path("restore"))
    args = parser.parse_args()
    try:
        if args.action == "keygen":
            generate_key(args.key)
            print("Ключ создан. Храни отдельно от копий.")
        elif args.action == "prune":
            prune(args.directory, time.time())
            print("Сроки хранения проверены.")
        elif args.action == "create":
            archive = backup(args.data, args.directory, args.key)
            print(archive.name if archive else "Сбор остановлен. Новая копия не создана.")
        else:
            restore(args.archive, args.target, args.key)
            print("Копия проверена и восстановлена. Перед запуском сверь очередь и сделки.")
    except (OSError, sqlite3.Error, InvalidToken, ValueError):
        raise SystemExit(
            "Операция не выполнена. Проверь доступ, ключ, копию и пустой каталог восстановления."
        ) from None


if __name__ == "__main__":
    os.umask(0o077)
    main()
