import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Literal

from pydantic import TypeAdapter
from sqlalchemy import Select, and_, case, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .applications import INPUT, MSK, Action, Deal, Step, parse_step, suggested
from .collection import (
    Batch,
    Posting,
    Snapshot,
    key,
    possible_duplicate,
    same_order,
    summarize,
    url_key,
)
from .database import (
    ApplicationEvent,
    ApplicationForm,
    Instance,
    Notice,
    Order,
    Paused,
    Publication,
    SourceErrorEvent,
    SourceState,
    Thresholds,
)
from .models import Job, Outcome
from .profile import Profile

JOB = TypeAdapter(Job)
SNAPSHOT = TypeAdapter(Snapshot)


@dataclass(frozen=True)
class Item:
    id: int
    revision: int
    state: str
    snapshot: Snapshot


@dataclass(frozen=True)
class Delivery:
    notice: Notice
    items: list[Item]
    event: ApplicationEvent | None = None


def posting(row: Publication) -> Posting:
    expires = datetime.fromtimestamp(row.expires_at, UTC) if row.expires_at is not None else None
    return Posting(
        row.source,
        row.external_id,
        JOB.validate_json(row.payload),
        expires,
        row.thread_id,
        row.freelance,
    )


def content(job: Job) -> object:
    # Re-observing identical evidence does not change the listing or invalidate buttons.
    evidence = {"__all__": {"evidence": {"__all__": {"observed_at"}}}}
    return JOB.dump_python(
        job,
        exclude={
            "discovered_at": True,
            "country": evidence,
            "payment": evidence,
            "routes": {"__all__": {"evidence": {"observed_at"}}},
        },
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


class Store:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        owner_id: int,
        profile: Profile,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.clock = clock
        self.sessions = sessions
        self.owner_id = owner_id
        self.profile = profile
        self.ready = asyncio.Event()
        self._writer = asyncio.Lock()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        # A large feed can hold SQLite's writer longer than the driver's busy timeout.
        # Queue local writers before they acquire connections. Readers stay independent.
        async with self._writer, self.sessions.begin() as session:
            # Reserve the single SQLite writer before checking identity or revision.
            await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    async def instance(self) -> Instance:
        async with self.sessions() as session:
            return (await session.scalars(select(Instance))).one()

    async def stopped(self) -> bool:
        return (await self.instance()).stopped

    async def restart(self) -> None:
        async with self._transaction() as session:
            await session.execute(update(Instance).values(stopped=False))

    async def erase(self) -> None:
        # The caller stops and joins the workers before entering this transaction.
        async with self._transaction() as session:
            for model in (
                Notice,
                ApplicationForm,
                ApplicationEvent,
                Publication,
                Order,
                SourceErrorEvent,
                SourceState,
                Paused,
                Thresholds,
            ):
                await session.execute(delete(model).where(model.owner_id == self.owner_id))
            await session.execute(update(Instance).values(stopped=True))
        async with self.sessions() as session:
            await session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))

    async def preferences(self) -> Thresholds | None:
        async with self.sessions() as session:
            return await session.get(Thresholds, self.owner_id)

    async def set_thresholds(self, values: tuple[int, int] | None) -> None:
        async with self._transaction() as session:
            # Reconsider queued first sends only when settings change. A pause alone
            # must not drop a finding just because its freshness score has fallen.
            await session.execute(
                update(Notice)
                .where(
                    Notice.owner_id == self.owner_id,
                    Notice.status.in_(("pending", "sending")),
                    Notice.message_id.is_(None),
                    Notice.kind.in_(("card", "digest")),
                )
                .values(recheck=True)
            )
            if values is None:
                await session.execute(
                    delete(Thresholds).where(Thresholds.owner_id == self.owner_id)
                )
            else:
                fit, check = values
                await session.merge(
                    Thresholds(owner_id=self.owner_id, notify_fit=fit, notify_check=check)
                )

    async def _profile(self, session: AsyncSession) -> Profile:
        # One consistent pair of thresholds per batch, including after a restart.
        if "profile" not in session.info:
            profile = self.profile
            if prefs := await session.get(Thresholds, self.owner_id):
                profile = profile.model_copy(
                    update={
                        "notify_fit": prefs.notify_fit,
                        "notify_check": prefs.notify_check,
                    }
                )
            session.info["profile"] = profile
        return session.info["profile"]

    async def prune(self, now: datetime) -> None:
        cutoff = int((now - timedelta(days=14)).timestamp())
        async with self._transaction() as session:
            await session.execute(
                delete(SourceErrorEvent).where(
                    SourceErrorEvent.owner_id == self.owner_id,
                    SourceErrorEvent.created < cutoff,
                )
            )
            # Give rows archived before migration 0007 a full grace period.
            await session.execute(
                update(Publication)
                .where(
                    Publication.owner_id == self.owner_id,
                    Publication.inactive_since.is_(None),
                    or_(~Publication.listed, Publication.expires_at == 0),
                )
                .values(inactive_since=int(now.timestamp()))
            )
            eligible = select(Order.id).where(
                Order.owner_id == self.owner_id,
                Order.state == "new",
                ~select(ApplicationEvent.id).where(ApplicationEvent.order_id == Order.id).exists(),
                ~select(Publication.order_id)
                .where(
                    Publication.order_id == Order.id,
                    or_(Publication.inactive_since.is_(None), Publication.inactive_since > cutoff),
                )
                .exists(),
            )
            ids = set(await session.scalars(eligible))
            if not ids:
                return
            digests = await session.scalars(
                select(Notice).where(
                    Notice.owner_id == self.owner_id,
                    Notice.kind == "digest",
                )
            )
            for digest in digests:
                digest.orders = [i for i in digest.orders or [] if i not in ids]
                if not digest.orders:
                    await session.delete(digest)
            for batch in batched(ids, 500, strict=False):
                await session.execute(delete(Publication).where(Publication.order_id.in_(batch)))
                await session.execute(delete(Order).where(Order.id.in_(batch)))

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
                        Publication.source != item.source,
                        Publication.company_key == key(job.company),
                        Publication.role_key == key(job.title),
                        Publication.company_key != "",
                    ),
                ),
            )
        )
        by_link: set[int] = set()
        by_text: set[int] = set()
        for row in candidates:
            if same_order(item, posting(row)):
                matches = by_link if row.url_key == url else by_text
                matches.add(row.order_id)
        # A mirror mustn't join two distinct IDs from the original board by text.
        if by_text and not by_link:
            same_source = await session.scalars(
                select(Publication.order_id).where(
                    Publication.owner_id == self.owner_id,
                    Publication.source == item.source,
                    Publication.order_id.in_(by_text),
                )
            )
            by_text.difference_update(same_source)
        matches = by_link or by_text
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
        previous = None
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
            # A cached search page cannot revive a confirmed closure.
            if row.expires_at == 0 and item.thread_id is None:
                return row.order_id
            previous = posting(row).job
            if previous.updated_at and (not job.updated_at or job.updated_at < previous.updated_at):
                return row.order_id
        row.thread_id = item.thread_id
        row.freelance = item.freelance
        row.expires_at = int(item.expires_at.timestamp()) if item.expires_at else None
        row.checked_at = int(job.discovered_at.timestamp())
        if row.listed:
            row.inactive_since = None
        if previous and content(job) == content(previous):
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
        active = [r for r in rows if r.expires_at is None or r.expires_at > now.timestamp()]
        snapshot = summarize(
            [posting(row) for row in active or rows],
            min(datetime.fromisoformat(row.first_seen) for row in rows),
            await self._profile(session),
            now,
        )
        if not active:
            result = replace(
                snapshot.result,
                outcome=Outcome.HIDE,
                notify=False,
                parts=(),
                reasons=("Публикация закрыта",),
            )
            snapshot = replace(snapshot, result=result, links=())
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

    async def source_state(self, source: str) -> SourceState | None:
        async with self.sessions() as session:
            return await session.get(SourceState, (self.owner_id, source))

    async def failed(self, source: str, now: datetime, error: str, delay: int) -> None:
        async with self._transaction() as session:
            state = await session.get(SourceState, (self.owner_id, source))
            if not state:
                state = SourceState(owner_id=self.owner_id, source=source, failures=0)
                session.add(state)
            state.attempt = int(now.timestamp())
            session.add(
                SourceErrorEvent(
                    owner_id=self.owner_id, source=source, created=state.attempt, partial=False
                )
            )
            state.error = error
            state.failures += 1
            state.due = state.attempt + max(delay, min(3600, 60 * 2 ** min(state.failures - 1, 6)))

    async def recheck(self, source: str, now: datetime) -> tuple[str, ...]:
        """Rotate through older live listings, with a small per-run request budget."""
        async with self.sessions() as session:
            return tuple(
                await session.scalars(
                    select(Publication.external_id)
                    .join(Order)
                    .where(
                        Publication.owner_id == self.owner_id,
                        Publication.source == source,
                        Publication.expires_at > now.timestamp(),
                        Publication.checked_at <= now.timestamp() - 86400,
                        Order.state != "hidden",
                    )
                    .order_by((Order.state == "saved").desc(), Publication.checked_at)
                    .limit(2)
                )
            )

    async def bookmarks(self, source: str, now: datetime) -> tuple[tuple[int, int, bool], ...]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(Publication)
                .join(Order)
                .where(
                    Publication.owner_id == self.owner_id,
                    Publication.source == source,
                    Publication.thread_id.is_not(None),
                    Publication.expires_at.is_(None),
                    Publication.checked_at <= now.timestamp() - 86400,
                    Order.state == "saved",
                )
                .order_by(Publication.listed, Publication.checked_at)
                .limit(4)
            )
            return tuple(
                (int(r.external_id), r.thread_id, r.freelance)
                for r in rows
                if r.thread_id is not None
            )

    async def complete_search(
        self, source: str, batch: Batch, now: datetime, interval: int = 3600
    ) -> None:
        stamp = int(now.timestamp())
        async with self._transaction() as session:
            state = await session.get(SourceState, (self.owner_id, source))
            if not state:
                state = SourceState(owner_id=self.owner_id, source=source)
                session.add(state)
            initial = state.success is None and state.cursor is None
            state.attempt = stamp
            if not batch.errors:
                state.success = stamp
            else:
                session.add(
                    SourceErrorEvent(
                        owner_id=self.owner_id, source=source, created=stamp, partial=True
                    )
                )
            state.due = stamp + interval
            state.failures = 0
            state.error = None
            state.pages = batch.pages
            state.received = len(batch.postings)
            state.duplicates = batch.duplicates
            state.added = 0
            state.cursor = batch.cursor
            state.errors = batch.errors
            rejected: Counter[str] = Counter()
            if batch.skipped:
                rejected["Удалено или вне темы"] = batch.skipped
            digest = []
            ids = dict.fromkeys([await self._upsert(session, p) for p in batch.postings])
            if batch.full_window or batch.threads:
                # Leaving a feed or a monthly thread is not proof of closure. Keep bookmarks.
                listed = (
                    Publication.thread_id.in_(batch.threads)
                    if batch.threads
                    else Publication.external_id.in_([p.external_id for p in batch.postings])
                )
                await session.execute(
                    update(Publication)
                    .where(
                        Publication.owner_id == self.owner_id,
                        Publication.source == source,
                        Publication.listed != listed,
                    )
                    .values(
                        listed=listed,
                        inactive_since=case(
                            (
                                and_(
                                    listed,
                                    or_(
                                        Publication.expires_at.is_(None),
                                        Publication.expires_at > stamp,
                                    ),
                                ),
                                None,
                            ),
                            else_=func.coalesce(Publication.inactive_since, stamp),
                        ),
                    )
                )
            for external_id in batch.closed:
                row = await session.get(Publication, (self.owner_id, source, external_id))
                if row and row.expires_at != 0:
                    row.expires_at = 0
                    row.inactive_since = row.inactive_since or stamp
                    ids[row.order_id] = None
            for order_id in ids:
                order = await self._order(session, order_id)
                assert order is not None
                previous = SNAPSHOT.validate_json(order.snapshot) if order.snapshot else None
                item = await self._refresh(session, order, now)
                result = item.snapshot.result
                if not previous:
                    state.added += 1
                elif previous == item.snapshot:
                    state.duplicates += 1
                if result.outcome == Outcome.HIDE:
                    # Only fixed labels, never evidence or excerpts from a posting.
                    rejected.update({r.partition(" — ")[0] for r in result.reasons})
                if item.state == "hidden":
                    continue
                if initial and not previous:
                    date = item.snapshot.job.published_at
                    if result.notify and date and now - timedelta(days=1) <= date <= now:
                        digest.append((result.score, order_id))
                    continue
                notice = await session.get(Notice, (self.owner_id, "card", str(order_id)))
                if (
                    not initial
                    and not notice
                    and result.notify
                    and (not previous or not previous.result.notify)
                ):
                    session.add(
                        Notice(
                            owner_id=self.owner_id,
                            kind="card",
                            key=str(order_id),
                            order_id=order_id,
                            due=stamp,
                        )
                    )
                elif notice and notice.status == "sent" and previous != item.snapshot:
                    notice.status = "pending"
                    notice.due = stamp
            if digest and not (batch.errors and batch.cursor is None):
                ids_to_send = [i for _, i in sorted(digest, reverse=True)[:7]]
                session.add(
                    Notice(
                        owner_id=self.owner_id,
                        kind="digest",
                        key=source,
                        orders=ids_to_send,
                        due=stamp,
                    )
                )
            state.reasons = json.dumps(dict(rejected.most_common()), ensure_ascii=False)

    async def paused(self) -> bool:
        async with self.sessions() as session:
            return await session.get(Paused, self.owner_id) is not None

    async def set_paused(self, paused: bool) -> None:
        async with self._transaction() as session:
            current = await session.get(Paused, self.owner_id)
            if paused and not current:
                session.add(Paused(owner_id=self.owner_id))
            elif not paused and current:
                await session.delete(current)
        if not paused:
            self.ready.set()

    async def expire(self, now: datetime) -> None:
        async with self._transaction() as session:
            rows = await session.scalars(
                select(Publication).where(
                    Publication.owner_id == self.owner_id,
                    Publication.expires_at > 0,
                    Publication.expires_at <= now.timestamp(),
                )
            )
            ids = set()
            for row in rows:
                ids.add(row.order_id)
                row.inactive_since = row.inactive_since or row.expires_at
                row.expires_at = 0
            for order_id in ids:
                order = await self._order(session, order_id)
                assert order is not None
                await self._refresh(session, order, now)
                notice = await session.get(Notice, (self.owner_id, "card", str(order_id)))
                if notice and notice.status == "sent":
                    notice.status = "pending"
                    notice.due = int(now.timestamp())

    def _active(self, sources: tuple[str, ...], now: datetime) -> Select[Order]:
        return (
            select(Order)
            .join(Publication)
            .where(
                Order.owner_id == self.owner_id,
                Order.state != "hidden",
                Publication.source.in_(sources),
                Publication.listed,
                or_(Publication.expires_at.is_(None), Publication.expires_at > now.timestamp()),
            )
            .distinct()
            .order_by(Order.id.desc())
        )

    async def browse(
        self, sources: tuple[str, ...], now: datetime, *, checks: bool = False, before: int = 0
    ) -> list[Item]:
        """Return today's ranked matches, or up to eight checks for a seven-item page."""
        since = now - timedelta(days=1)
        query = self._active(sources, now)
        if before:
            query = query.where(Order.id < before)
        if not checks:
            query = query.where(Publication.first_seen >= since.isoformat())
        async with self._transaction() as session:
            orders = await session.scalars(query)
            items = []
            for order in orders:
                item = await self._refresh(session, order, now)
                outcome = item.snapshot.result.outcome
                if checks:
                    if outcome == Outcome.CHECK:
                        items.append(item)
                        if len(items) == 8:
                            break
                elif outcome != Outcome.HIDE and since <= item.snapshot.job.discovered_at <= now:
                    items.append(item)
            if checks:
                return items
            return sorted(items, key=lambda i: i.snapshot.result.score or 0, reverse=True)

    async def recent(self, source: str, now: datetime) -> list[Item]:
        async with self._transaction() as session:
            orders = await session.scalars(self._active((source,), now).limit(120))
            items = [await self._refresh(session, order, now) for order in orders]
            visible = [i for i in items if i.snapshot.result.outcome != Outcome.HIDE]
            return sorted(visible, key=lambda i: i.snapshot.result.score or 0, reverse=True)[:7]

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
            items = [await self._refresh(session, order, now) for order in rows]
            return [item for item in items if item.snapshot.links]

    async def mark(self, item: Item, state: Literal["saved", "hidden", "new"]) -> Item | None:
        async with self._transaction() as session:
            order = await self._order(session, item.id)
            if not order or order.revision != item.revision or order.state == state:
                return None
            order.state = state
            order.revision += 1
            return replace(item, state=state, revision=order.revision)

    def _events(self, order_id: int) -> Select[ApplicationEvent]:
        return (
            select(ApplicationEvent)
            .where(
                ApplicationEvent.owner_id == self.owner_id, ApplicationEvent.order_id == order_id
            )
            .order_by(ApplicationEvent.id.desc())
        )

    async def history(
        self, order_id: int, before: int = 0, limit: int = 5
    ) -> list[ApplicationEvent]:
        query = self._events(order_id)
        if before:
            query = query.where(ApplicationEvent.id < before)
        async with self.sessions() as session:
            return list(await session.scalars(query.limit(limit)))

    async def applications(self) -> list[tuple[ApplicationEvent, Job]]:
        latest = (
            select(func.max(ApplicationEvent.id))
            .where(ApplicationEvent.owner_id == self.owner_id)
            .group_by(ApplicationEvent.order_id)
        )
        async with self.sessions() as session:
            rows = await session.execute(
                select(ApplicationEvent, Order.snapshot)
                .join(Order)
                .where(ApplicationEvent.id.in_(latest))
                .order_by(ApplicationEvent.id.desc())
            )
            return [(event, SNAPSHOT.validate_json(snapshot).job) for event, snapshot in rows]

    async def form(self) -> ApplicationForm | None:
        async with self.sessions() as session:
            return await session.get(ApplicationForm, self.owner_id)

    async def cancel_form(self) -> bool:
        async with self._transaction() as session:
            form = await session.get(ApplicationForm, self.owner_id)
            if not form:
                return False
            await session.delete(form)
            return True

    async def save_form(self, form: ApplicationForm, previous_prompt: int = 0) -> bool:
        async with self._transaction() as session:
            pending = await session.get(ApplicationForm, self.owner_id)
            if (pending.prompt_id if pending else 0) != previous_prompt:
                return False
            if form.owner_id != self.owner_id or form.action not in INPUT:
                return False
            current = await session.scalar(self._events(form.order_id).limit(1))
            if (
                not current
                or current.id != form.revision
                or form.action not in current.deal.actions()
            ):
                return False
            await session.merge(form)
            return True

    async def change(
        self,
        order_id: int,
        revision: int,
        action: Action,
        now: datetime,
        *,
        prompt_id: int | None = None,
        value: str = "",
    ) -> ApplicationEvent | None:
        async with self._transaction() as session:
            if not await self._order(session, order_id):
                return None
            current = await session.scalar(self._events(order_id).limit(1))
            deal = current.deal if current else Deal()
            if revision != (current.id if current else 0) or action not in deal.actions():
                return None
            form = await session.get(ApplicationForm, self.owner_id)
            amount = None
            if action in INPUT:
                if not form or (form.order_id, form.revision, form.action, form.prompt_id) != (
                    order_id,
                    revision,
                    action,
                    prompt_id,
                ):
                    return None
                amount = form.amount
                await session.delete(form)
            elif form and form.order_id == order_id:
                return None

            previous = revision
            if action == Action.UNDO:
                # Append a new revision, but skip the undone change on the next undo.
                assert current
                parent = await session.scalar(
                    self._events(order_id).where(ApplicationEvent.id == current.previous)
                )
                updated = parent.deal if parent else Deal()
                previous = parent.previous if parent else 0
            else:
                step = None
                if action == Action.SUGGEST:
                    assert current
                    step = current.suggestion
                    if not step or step.due <= now.timestamp():
                        return None
                elif action in (Action.PLAN, Action.MOVE):
                    moving = deal.step if action == Action.MOVE else None
                    step = parse_step(value, now, revision, moving)
                updated = deal.change(action, now.astimezone(MSK).date(), value, amount, step=step)
                if (
                    action == Action.DUE
                    and deal.step
                    and deal.step.payment
                    and updated.due != deal.due
                ):
                    linked = suggested(updated.stage, updated.due, int(now.timestamp()), revision)
                    updated = updated.model_copy(update={"step": linked})
            if updated.step != deal.step:
                await self._schedule(session, order_id, deal.step, updated.step)
            event = ApplicationEvent(
                owner_id=self.owner_id,
                order_id=order_id,
                previous=previous,
                created=int(now.timestamp()),
                action=action,
                snapshot=updated.model_dump_json(),
            )
            session.add(event)
            await session.flush()
        if updated.step != deal.step:
            self.ready.set()
        return event

    async def _schedule(
        self, session: AsyncSession, order_id: int, old: Step | None, new: Step | None
    ) -> None:
        if old:
            prior = await session.get(Notice, (self.owner_id, "step", str(old.key)))
            if prior and prior.status == "pending":
                prior.status = "skipped"
        if new:
            notice = await session.get(Notice, (self.owner_id, "step", str(new.key)))
            if not notice:
                session.add(
                    Notice(
                        owner_id=self.owner_id,
                        kind="step",
                        key=str(new.key),
                        order_id=order_id,
                        due=new.due,
                    )
                )
            elif notice.status == "skipped":
                # Undo restores the original key, never replay a sent or uncertain reminder.
                notice.status = "pending"

    async def suggestion(self, item: Item, now: datetime) -> Item | None:
        job = item.snapshot.job
        if not key(job.company):
            return None
        async with self._transaction() as session:
            tracked = await session.scalar(self._events(item.id).limit(1))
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
                if tracked and await session.scalar(self._events(order.id).limit(1)):
                    continue
                other = await self._refresh(session, order, now)
                if other.snapshot.links and possible_duplicate(job, other.snapshot.job):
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
            # Keep the identity of the tracked order. Two timelines cannot be combined safely.
            if await session.scalar(self._events(source.id).limit(1)):
                if await session.scalar(self._events(target.id).limit(1)):
                    return None
                target, source = source, target
            await session.execute(
                update(Publication)
                .where(Publication.owner_id == self.owner_id, Publication.order_id == source.id)
                .values(order_id=target.id)
            )
            if source.state == "saved":
                target.state = "saved"
            await session.delete(source)
            return await self._refresh(session, target, now)

    async def recover(self) -> None:
        async with self._transaction() as session:
            await session.execute(
                update(Notice)
                .where(
                    Notice.owner_id == self.owner_id,
                    Notice.status == "sending",
                )
                .values(status="unknown")
            )

    async def _current_step(self, session: AsyncSession, notice: Notice) -> ApplicationEvent | None:
        assert notice.order_id is not None
        event = await session.scalar(self._events(notice.order_id).limit(1))
        step = event.deal.step if event else None
        return event if step and str(step.key) == notice.key else None

    async def _prepare(
        self, session: AsyncSession, notice: Notice, now: datetime
    ) -> Delivery | None:
        if notice.kind == "digest":
            items = []
            for order_id in notice.orders or []:
                order = await self._order(session, order_id)
                if order and order.state != "hidden":
                    item = await self._refresh(session, order, now)
                    result = item.snapshot.result
                    if result.outcome != Outcome.HIDE and (not notice.recheck or result.notify):
                        items.append(item)
            if items:
                notice.orders = [i.id for i in items]
                return Delivery(notice, items)
            return None
        assert notice.order_id is not None
        order = await self._order(session, notice.order_id)
        assert order is not None
        if notice.kind == "step":
            event = await self._current_step(session, notice)
            if not event:
                return None
            # A hidden or expired listing still has an independent deal.
            return Delivery(notice, [await self._refresh(session, order, now)], event)
        item = await self._refresh(session, order, now)
        if item.state == "hidden" or (
            notice.message_id is None
            and (
                item.snapshot.result.outcome == Outcome.HIDE
                or (notice.recheck and not item.snapshot.result.notify)
            )
        ):
            return None
        return Delivery(notice, [item])

    async def claim(self, now: datetime) -> Delivery | None:
        async with self._transaction() as session:
            query = select(Notice).where(
                Notice.owner_id == self.owner_id,
                Notice.status == "pending",
                Notice.due <= now.timestamp(),
            )
            if await session.get(Paused, self.owner_id):
                query = query.where(Notice.kind == "step")
            pending = await session.scalars(
                query.order_by(
                    (Notice.kind == "step").desc(),
                    Notice.due,
                    (Notice.kind == "digest").desc(),
                    Notice.order_id,
                )
            )
            for notice in pending:
                delivery = await self._prepare(session, notice, now)
                if delivery:
                    notice.status = "sending"
                    return delivery
                notice.status = "skipped"
        return None

    async def finish(
        self, claimed: Notice, status: str, message_id: int | None, due: datetime
    ) -> None:
        async with self._transaction() as session:
            notice = await session.get(Notice, (self.owner_id, claimed.kind, claimed.key))
            if not notice or notice.status != "sending" or claimed.owner_id != self.owner_id:
                return
            # A rate-limit response can arrive after the owner changed the step.
            if status == "pending" and notice.kind == "step":
                if not await self._current_step(session, notice):
                    status = "skipped"
            notice.status = status
            notice.message_id = message_id
            notice.due = int(due.timestamp())
            if status == "sent" and claimed.message_id is None:
                notice.sent_at = notice.due

    async def delivery_problems(self) -> list[Notice]:
        async with self.sessions() as session:
            problems = await session.scalars(
                select(Notice)
                .where(Notice.owner_id == self.owner_id, Notice.status.in_(("unknown", "failed")))
                .order_by(Notice.due.desc())
            )
            return [n for n in problems if n.kind != "step" or await self._current_step(session, n)]

    async def next_wakeup(self, now: datetime) -> float:
        async with self.sessions() as session:
            query = select(func.min(Notice.due)).where(
                Notice.owner_id == self.owner_id, Notice.status == "pending"
            )
            if await session.get(Paused, self.owner_id):
                query = query.where(Notice.kind == "step")
            due = await session.scalar(query)
            return 60 if due is None else min(60, max(0, due - now.timestamp()))
