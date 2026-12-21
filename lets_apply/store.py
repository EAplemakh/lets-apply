from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from pydantic import TypeAdapter
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .collection import Posting, Snapshot, key, possible_duplicate, same_order, summarize, url_key
from .database import Order, Publication
from .models import Job
from .profile import Profile

JOB = TypeAdapter(Job)
SNAPSHOT = TypeAdapter(Snapshot)


@dataclass(frozen=True)
class Item:
    id: int
    revision: int
    state: str
    snapshot: Snapshot


def posting(row: Publication) -> Posting:
    return Posting(row.source, row.external_id, JOB.validate_json(row.payload))


class Store:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], owner_id: int, profile: Profile
    ) -> None:
        self.sessions = sessions
        self.owner_id = owner_id
        self.profile = profile

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions.begin() as session:
            # Reserve the single SQLite writer before checking identity or revision.
            await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    async def _order(self, session: AsyncSession, order_id: int) -> Order | None:
        return await session.scalar(
            select(Order).where(Order.owner_id == self.owner_id, Order.id == order_id)
        )

    async def _match(self, session: AsyncSession, item: Posting) -> int:
        job = item.job
        url = url_key(job.url)
        candidates = await session.scalars(
            select(Publication).where(
                Publication.owner_id == self.owner_id,
                or_(
                    Publication.url_key == url,
                    and_(
                        Publication.company_key == key(job.company),
                        Publication.role_key == key(job.title),
                        Publication.company_key != "",
                    ),
                ),
            )
        )
        by_link: set[int] = set()
        by_text: set[int] = set()
        same_source: set[int] = set()
        for row in candidates:
            if row.source == item.source:
                same_source.add(row.order_id)
            if same_order(item, posting(row)):
                matches = by_link if row.url_key == url else by_text
                matches.add(row.order_id)
        # A mirror mustn't join two distinct IDs from the original board by text.
        matches = by_link or (by_text - same_source)
        if len(matches) == 1:
            return matches.pop()
        order = Order(owner_id=self.owner_id)
        session.add(order)
        await session.flush()
        return order.id

    async def _upsert(self, session: AsyncSession, item: Posting) -> int:
        job = item.job
        if not item.source.strip() or not item.external_id.strip() or not key(job.title):
            raise ValueError("Нужны источник, внешний ID и роль")
        row = await session.get(Publication, (self.owner_id, item.source, item.external_id))
        if row is None:
            row = Publication(
                owner_id=self.owner_id,
                source=item.source,
                external_id=item.external_id,
                order_id=await self._match(session, item),
                first_seen=job.discovered_at.isoformat(),
            )
            session.add(row)
        else:
            previous = posting(row).job
            if previous.updated_at and (not job.updated_at or job.updated_at < previous.updated_at):
                return row.order_id
            if replace(job, discovered_at=previous.discovered_at) == previous:
                return row.order_id
        row.url_key = url_key(job.url)
        row.company_key = key(job.company)
        row.role_key = key(job.title)
        row.payload = JOB.dump_json(job).decode()
        await session.flush()
        return row.order_id

    async def _refresh(self, session: AsyncSession, order: Order, now: datetime) -> Item:
        rows = (
            await session.scalars(
                select(Publication)
                .where(Publication.owner_id == self.owner_id, Publication.order_id == order.id)
                .order_by(Publication.source, Publication.external_id)
            )
        ).all()
        snapshot = summarize(
            [posting(row) for row in rows],
            min(datetime.fromisoformat(row.first_seen) for row in rows),
            self.profile,
            now,
        )
        data = SNAPSHOT.dump_json(snapshot).decode()
        if data != order.snapshot:
            order.snapshot = data
            order.revision += 1
        return Item(order.id, order.revision, order.state, snapshot)

    async def ingest(self, batch: Iterable[Posting], now: datetime) -> list[Item]:
        async with self._transaction() as session:
            ids = dict.fromkeys([await self._upsert(session, p) for p in batch])
            items = []
            for order_id in ids:
                order = await self._order(session, order_id)
                assert order is not None
                items.append(await self._refresh(session, order, now))
            return items

    async def get(self, order_id: int, now: datetime) -> Item | None:
        async with self._transaction() as session:
            order = await self._order(session, order_id)
            return await self._refresh(session, order, now) if order else None

    async def find(self, source: str, external_id: str, now: datetime) -> Item | None:
        async with self.sessions() as session:
            row = await session.get(Publication, (self.owner_id, source, external_id))
        return await self.get(row.order_id, now) if row else None

    async def saved(self, now: datetime) -> list[Item]:
        async with self._transaction() as session:
            rows = await session.scalars(
                select(Order)
                .where(Order.owner_id == self.owner_id, Order.state == "saved")
                .order_by(Order.id.desc())
            )
            return [await self._refresh(session, order, now) for order in rows]

    async def mark(self, item: Item, state: Literal["saved", "hidden", "new"]) -> Item | None:
        async with self._transaction() as session:
            order = await self._order(session, item.id)
            if not order or order.revision != item.revision or order.state == state:
                return None
            order.state = state
            order.revision += 1
            return replace(item, state=state, revision=order.revision)

    async def suggestion(self, item: Item, now: datetime) -> Item | None:
        job = item.snapshot.job
        if not key(job.company):
            return None
        async with self._transaction() as session:
            rows = await session.scalars(
                select(Order)
                .join(Publication)
                .where(
                    Order.owner_id == self.owner_id,
                    Order.id != item.id,
                    Order.state != "hidden",
                    Publication.company_key == key(job.company),
                    Publication.role_key == key(job.title),
                )
                .distinct()
                .order_by(Order.id)
            )
            for order in rows:
                other = await self._refresh(session, order, now)
                if possible_duplicate(job, other.snapshot.job):
                    return other
        return None

    async def merge(self, item: Item, other: Item, now: datetime) -> Item | None:
        async with self._transaction() as session:
            target = await self._order(session, item.id)
            source = await self._order(session, other.id)
            if not target or not source or target.id == source.id:
                return None
            for order, expected in ((target, item), (source, other)):
                current = await self._refresh(session, order, now)
                if current != expected or current.state == "hidden":
                    return None
            if not possible_duplicate(item.snapshot.job, other.snapshot.job):
                return None
            await session.execute(
                update(Publication)
                .where(Publication.owner_id == self.owner_id, Publication.order_id == source.id)
                .values(order_id=target.id)
            )
            if source.state == "saved":
                target.state = "saved"
            await session.delete(source)
            return await self._refresh(session, target, now)
