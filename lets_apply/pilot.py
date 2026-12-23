"""Owner's rolling pilot report. Count a mirrored order once in each relevant group."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from aiogram.types import Message
from sqlalchemy import func, select, text

from .applications import MSK, Action, Deal
from .database import ApplicationEvent, Notice, Order, Publication, SourceErrorEvent, SourceState
from .feeds import WWR_URLS
from .models import Outcome
from .sources import Source
from .store import Store


@dataclass(frozen=True)
class Finding:
    first: datetime
    outcome: str
    state: str


async def report(store: Store, sources: tuple[Source, ...], now: datetime) -> list[str]:
    owner = store.owner_id
    since = now - timedelta(days=14)
    start, end = int(since.timestamp()), int(now.timestamp())
    groups: dict[str, set[int]] = {s.name: set() for s in sources}
    found: dict[int, Finding] = {}
    delivered: set[int] = set()
    delays: dict[int, int] = {}
    issues: Counter[tuple[str, str]] = Counter()
    histories: dict[int, list[Action]] = defaultdict(list)
    deals: dict[int, Deal] = {}
    async with store.sessions() as session:
        # Keep all counts on one SQLite snapshot while collection continues.
        await session.execute(text("BEGIN"))
        states = {
            s.source: s
            for s in await session.scalars(select(SourceState).where(SourceState.owner_id == owner))
        }
        rows = await session.execute(
            select(
                Order.id,
                Order.state,
                Publication.source,
                Publication.first_seen,
                func.json_extract(Order.snapshot, "$.result.outcome"),
            )
            .join(Publication)
            .where(Order.owner_id == owner, Publication.source.not_in(("A", "B")))
        )
        for order_id, state, source, stamp, outcome in rows:
            groups.setdefault(source, set()).add(order_id)
            first = datetime.fromisoformat(stamp)
            if order_id not in found or first < found[order_id].first:
                found[order_id] = Finding(first, outcome, state)
        cohort = {i for i, job in found.items() if since <= job.first <= now}
        events = await session.scalars(
            select(ApplicationEvent)
            .where(ApplicationEvent.owner_id == owner)
            .order_by(ApplicationEvent.id)
        )
        for event in events:
            if event.order_id not in found:
                continue
            steps = histories[event.order_id]
            if event.action == Action.UNDO:
                steps.pop()
            else:
                steps.append(event.action)
            deals[event.order_id] = event.deal
        notices = await session.scalars(select(Notice).where(Notice.owner_id == owner))
        for notice in notices:
            if notice.kind == "step" and notice.order_id not in found:
                continue
            if start <= notice.due <= end:
                issues[notice.kind, notice.status] += 1
            if notice.kind == "step" or notice.message_id is None:
                continue
            for i in notice.orders or ([notice.order_id] if notice.order_id else []):
                if i not in cohort or i in delivered:
                    continue
                delivered.add(i)
                if notice.sent_at is not None:
                    delays[i] = max(0, notice.sent_at - int(found[i].first.timestamp()))
        errors = Counter(
            (row.source, row.partial)
            for row in await session.scalars(
                select(SourceErrorEvent).where(
                    SourceErrorEvent.owner_id == owner, SourceErrorEvent.created.between(start, end)
                )
            )
        )

    def funnel(ids: set[int]) -> str:
        checked = {i for i in ids if found[i].outcome == Outcome.CHECK}
        hidden = {i for i in ids if found[i].state == "hidden"}
        engaged = sum(found[i].state == "saved" or bool(histories.get(i)) for i in ids)
        replied = sum(
            bool({Action.REPLY, Action.ASK_REPLY}.intersection(histories.get(i, []))) for i in ids
        )
        times = [delays[i] for i in ids if i in delays]
        delay = f"{median(times):.0f} с" if times else "нет данных"
        return (
            f"Новых {len(ids)} · подходят {sum(found[i].outcome == Outcome.FIT for i in ids)}"
            f" · проверить {len(checked)} · прислано {len(delivered & ids)}\n"
            f"В закладках или связались {engaged} · ответили {replied}"
            f" · договорились {sum(Action.AGREE in histories.get(i, []) for i in ids)}"
            f" · оплачено {sum(Action.PAID in histories.get(i, []) for i in ids)}\n"
            f"Скрыто вручную {len(hidden)}, из «Проверить» {len(hidden & checked)}\n"
            f"От обнаружения до отправки · медиана {delay}"
        )

    active = [d for d in deals.values() if d.stage and not d.closed]
    planned = [d.step for d in active if d.step]
    lines = [
        f"Пилот · последние 14 суток с {since.astimezone(MSK):%d.%m.%Y %H:%M} МСК · без демо",
        "Уникальные заказы · по первому обнаружению и текущим данным",
        funnel(cohort),
        f"Сейчас активных сделок {len(active)} · со сроком {len(planned)}"
        f" · просрочено {sum(s.due <= end for s in planned)}",
        f"Напоминаний отправлено {issues['step', 'sent']}"
        f" · срок наступил, ждут отправки {issues['step', 'pending']}",
    ]
    for label, kinds in (("Напоминания", ("step",)), ("Карточки и сводки", ("card", "digest"))):
        failed = sum(issues[k, "failed"] for k in kinds)
        unknown = sum(issues[k, "unknown"] for k in kinds)
        lines.append(f"{label} · не доставлено {failed} · без подтверждения {unknown}")
    lines.append("История ошибок и задержек ведётся с обновления 0006.")
    wwr = {s.name for s in sources if s.feed_url in WWR_URLS}
    boards: dict[str, set[str]] = defaultdict(set)
    for name in groups.keys() | states.keys():
        boards["We Work Remotely" if name in wwr else name].add(name)
    for board, names in sorted(boards.items()):
        ids = set().union(*(groups.get(name, set()) for name in names))
        successes = [
            s.success for name in names if (s := states.get(name)) and s.success is not None
        ]
        success = "—"
        if len(successes) == len(names):
            success = datetime.fromtimestamp(min(successes), MSK).strftime("%d.%m %H:%M")
        label = "успех" if len(names) == 1 else "все ленты проверены с"
        failed = sum(errors[name, False] for name in names)
        partial = sum(errors[name, True] for name in names)
        lines.append(
            f"\n{board} · {label} {success} МСК · сбоев {failed}"
            f" · частичных обходов {partial}\n" + funnel(ids & cohort)
        )
    return lines


async def pilot(message: Message, store: Store, active_sources: tuple[Source, ...]) -> None:
    lines = await report(store, active_sources, store.clock())
    page = ""
    for line in lines:
        if len(page) + len(line) > 4000:
            await message.answer(page)
            page = ""
        page += line + "\n"
    await message.answer(page)
