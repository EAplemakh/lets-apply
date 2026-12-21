import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lets_apply.applications import Action, Deal
from lets_apply.database import ApplicationForm, open_database
from lets_apply.demo import publications
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.store import Store

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
PROFILE = load_profile(EXAMPLE)


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "test.sqlite") as db:
        yield Store(db, 101, PROFILE)


async def test_double_click_and_undo(store):
    (order,) = await store.ingest(publications("ready", NOW), NOW)
    assert await store.history(order.id) == []
    clicks = await asyncio.gather(*(store.change(order.id, 0, Action.ASK, NOW) for _ in range(2)))
    assert clicks.count(None) == 1
    (asked,) = await store.history(order.id)
    assert asked.deal.stage == Action.ASK
    applied = await store.change(order.id, asked.id, Action.APPLY, NOW)
    corrected = await store.change(order.id, applied.id, Action.UNDO, NOW)
    assert corrected.deal == asked.deal
    assert await store.change(order.id, asked.id, Action.APPLY, NOW) is None
    empty = await store.change(order.id, corrected.id, Action.UNDO, NOW)
    assert empty.deal == Deal()
    assert await store.change(order.id, empty.id, Action.UNDO, NOW) is None
    assert [event.action for event in await store.history(order.id)] == [
        Action.UNDO,
        Action.UNDO,
        Action.APPLY,
        Action.ASK,
    ]


def test_steps_and_two_distinct_replies():
    today = NOW.date()
    deal = Deal()
    assert deal.actions() == (Action.ASK, Action.APPLY)
    with pytest.raises(ValueError):
        deal.change(Action.REPLY, today)
    asked = deal.change(Action.ASK, today)
    assert Action.AGREE not in asked.actions()
    assert asked.change(Action.APPLY, today) == deal.change(Action.APPLY, today)
    clarification = asked.change(Action.ASK_REPLY, today)
    assert Action.AGREE not in clarification.actions()
    applied = clarification.change(Action.APPLY, today)
    assert Action.AGREE not in applied.actions()
    answered = applied.change(Action.REPLY, today)
    assert Action.AGREE in answered.actions()
    assert Action.WORK not in answered.actions()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0 USD",
        "-1 RUB",
        "3.456 USD",
        "2e5 USD",
        "NaN USD",
        "100 EUR",
        "1",
        "3,2,1 RUB",
        "1" * 50 + " USD",
    ],
)
def test_invalid_amount(value):
    with pytest.raises(ValueError):
        Deal(stage=Action.REPLY).change(Action.AGREE, NOW.date(), value)


def test_amounts_dates_and_corrections():
    today = NOW.date()
    agreed = Deal(stage=Action.REPLY).change(Action.AGREE, today, "125000,3 rub")
    assert agreed.expected == 12500030 and agreed.currency == "RUB"
    assert Action.PAID not in agreed.actions()
    work = agreed.change(Action.WORK, today)
    waiting = work.change(Action.WAIT, today, "31.12.2026")
    waiting = waiting.change(Action.DUE, today, "30.12.2026")
    assert waiting.stage == Action.WAIT and waiting.due.day == 30
    with pytest.raises(ValueError):
        waiting.change(Action.PAID, today, "21.12.2026")
    paid = waiting.change(Action.PAID, today, "21.12.2026", 10999999)
    assert paid.closed and paid.received == 10999999
    with pytest.raises(ValueError):
        paid.change(Action.EXPECTED, today, "420 USD")
    corrected = paid.change(Action.EXPECTED, today, "110000.01 RUB")
    assert corrected.expected == 11000001 and corrected.received == 10999999
    assert corrected.stage == Action.PAID and corrected.paid_on == today
    for action, value in [(Action.NOTE, " "), (Action.NOTE, "a" * 501), (Action.CHANNEL, "x" * 61)]:
        with pytest.raises(ValueError):
            paid.change(action, today, value)


@pytest.mark.parametrize("reason", [Action.REJECT, Action.WITHDRAWN, Action.DECLINE])
async def test_unpaid_outcome_and_owner_isolation(store, reason):
    other = Store(store.sessions, 202, PROFILE)
    (item,) = await store.ingest(publications("ready", NOW), NOW)
    assert await other.change(item.id, 0, Action.APPLY, NOW) is None
    applied = await store.change(item.id, 0, Action.APPLY, NOW)
    closed = await store.change(item.id, applied.id, reason, NOW)
    assert closed.deal.stage == reason and closed.deal.closed and not closed.deal.received
    assert await store.change(item.id, closed.id, Action.REPLY, NOW) is None
    assert await other.history(item.id) == []
    assert await other.applications() == []
    assert await other.change(item.id, closed.id, Action.UNDO, NOW) is None
    assert (await store.change(item.id, closed.id, Action.UNDO, NOW)).deal == applied.deal


async def test_expired_listing_preserves_pending_form_and_history(store):
    (source,) = publications("ru", NOW)
    (item,) = await store.ingest([replace(source, expires_at=NOW + timedelta(minutes=1))], NOW)
    applied = await store.change(item.id, 0, Action.APPLY, NOW)
    form = ApplicationForm(
        owner_id=101, order_id=item.id, revision=applied.id, action=Action.NOTE, prompt_id=77
    )
    other = Store(store.sessions, 202, PROFILE)
    assert not await other.save_form(form)
    assert await store.save_form(form)
    assert await other.form() is None and not await other.cancel_form()
    later = NOW + timedelta(hours=1)
    await store.expire(later)
    assert not (await store.get(item.id, later)).snapshot.links
    assert (
        await store.change(
            item.id, applied.id, Action.NOTE, later, prompt_id=76, value="Не тот вопрос"
        )
        is None
    )
    with pytest.raises(ValueError):
        await store.change(item.id, applied.id, Action.NOTE, later, prompt_id=77, value="")
    assert (await store.form()).prompt_id == 77
    calls = await asyncio.gather(
        *(
            store.change(item.id, applied.id, Action.NOTE, later, prompt_id=77, value="Заметка")
            for _ in range(2)
        )
    )
    assert calls.count(None) == 1
    assert await store.form() is None
    ((event, job),) = await store.applications()
    assert event.deal.note == "Заметка" and job.title == source.job.title
    assert [row.action for row in await store.history(item.id)] == [Action.NOTE, Action.APPLY]


@pytest.mark.parametrize("both", [True, False])
async def test_merge_keeps_tracked_order_or_refuses_two_histories(store, both):
    first, second = await store.ingest(
        publications("ready", NOW) + publications("similar", NOW), NOW
    )
    await store.change(second.id, 0, Action.ASK, NOW)
    if both:
        await store.change(first.id, 0, Action.APPLY, NOW)
        assert await store.suggestion(first, NOW) is None
        assert await store.merge(first, second, NOW) is None
        assert len(await store.applications()) == 2
    else:
        merged = await store.merge(first, second, NOW)
        assert merged.id == second.id and len(merged.snapshot.links) == 3
        assert (await store.history(merged.id))[0].action == Action.ASK
