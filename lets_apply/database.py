from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import JSON, URL, Connection, ForeignKeyConstraint, UniqueConstraint, event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .applications import Action, Deal, Step, suggested


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("owner_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    state: Mapped[str] = mapped_column(default="new")
    revision: Mapped[int] = mapped_column(default=0)
    snapshot: Mapped[str] = mapped_column(default="")


class ApplicationEvent(Base):
    __tablename__ = "application_events"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    order_id: Mapped[int]
    previous: Mapped[int]
    created: Mapped[int]
    action: Mapped[Action]
    snapshot: Mapped[str]

    @property
    def deal(self) -> Deal:
        return Deal.model_validate_json(self.snapshot)

    @property
    def suggestion(self) -> Step | None:
        if self.action not in (Action.ASK, Action.APPLY, Action.WAIT, Action.DUE):
            return None
        deal = self.deal
        if deal.step or deal.closed:
            return None
        return suggested(deal.stage, deal.due, self.created, self.id)


class ApplicationForm(Base):
    __tablename__ = "application_forms"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int]
    revision: Mapped[int]
    action: Mapped[Action]
    prompt_id: Mapped[int]
    amount: Mapped[int | None]


class Publication(Base):
    __tablename__ = "publications"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(primary_key=True)
    order_id: Mapped[int]
    url_key: Mapped[str]
    company_key: Mapped[str]
    role_key: Mapped[str]
    first_seen: Mapped[str]
    payload: Mapped[str]
    expires_at: Mapped[int | None]
    checked_at: Mapped[int | None]
    thread_id: Mapped[int | None]
    freelance: Mapped[bool] = mapped_column(default=False)
    listed: Mapped[bool] = mapped_column(default=True)
    inactive_since: Mapped[int | None]


class Thresholds(Base):
    __tablename__ = "thresholds"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    notify_fit: Mapped[int]
    notify_check: Mapped[int]


class Instance(Base):
    __tablename__ = "instance"

    id: Mapped[int] = mapped_column(primary_key=True)
    stopped: Mapped[bool]
    restored_at: Mapped[int]


class SourceState(Base):
    __tablename__ = "sources"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(primary_key=True)
    attempt: Mapped[int]
    success: Mapped[int | None]
    due: Mapped[int]
    failures: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None]
    pages: Mapped[int] = mapped_column(default=0)
    received: Mapped[int] = mapped_column(default=0)
    duplicates: Mapped[int] = mapped_column(default=0)
    added: Mapped[int] = mapped_column(default=0)
    errors: Mapped[int] = mapped_column(default=0)
    cursor: Mapped[str | None]
    reasons: Mapped[str | None]


class SourceErrorEvent(Base):
    __tablename__ = "source_errors"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    source: Mapped[str]
    created: Mapped[int]
    partial: Mapped[bool]


class Paused(Base):
    __tablename__ = "paused"

    owner_id: Mapped[int] = mapped_column(primary_key=True)


class Notice(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "order_id"], ["orders.owner_id", "orders.id"], ondelete="CASCADE"
        ),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    order_id: Mapped[int | None]
    orders: Mapped[list[int] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(default="pending")
    due: Mapped[int]
    message_id: Mapped[int | None]
    sent_at: Mapped[int | None]
    recheck: Mapped[bool] = mapped_column(default=False)


def migrate(connection: Connection) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


@asynccontextmanager
async def open_database(path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(path)), hide_parameters=True
    )

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection: Any, _: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA secure_delete=ON")
        cursor.close()

    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            await connection.run_sync(migrate)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
