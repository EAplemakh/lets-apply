import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select, text

from lets_apply.collection import Batch, Posting, same_order, url_key
from lets_apply.database import Order, Publication, open_database
from lets_apply.demo import changed_rate, example, publications
from lets_apply.models import Budget, Cost, Outcome, Status
from lets_apply.offline import run
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.store import SNAPSHOT, Store

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
PROFILE = load_profile(EXAMPLE)
A, B = publications("ready", NOW)
ROLE = publications("role", NOW)[0]


@pytest.fixture
async def store(tmp_path):
    async with open_database(tmp_path / "test.sqlite") as db:
        yield Store(db, 101, PROFILE)


async def test_restart_replay_rate_and_history(tmp_path):
    path = tmp_path / "test.sqlite"
    async with open_database(path) as db:
        store = Store(db, 101, PROFILE)
        ready, role = await store.ingest([A, ROLE, B, A], NOW)
        assert ready.id != role.id
        assert ready.snapshot.links == (("A", A.job.url), ("B", B.job.url))
        saved = await store.mark(ready, "saved")
        assert await store.mark(ready, "hidden") is None
        assert await store.saved(NOW) == [saved]

    async with open_database(path) as db:
        store = Store(db, 101, PROFILE)
        again = replace(A, job=replace(A.job, discovered_at=LATER))
        assert await store.ingest([B, again, ROLE], LATER) == [saved, role]
        (changed,) = await store.ingest([changed_rate(NOW, LATER)], LATER)
        assert changed.id == ready.id and changed.revision > saved.revision
        assert changed.snapshot.job.discovered_at == NOW
        assert changed.snapshot.job.updated_at == LATER
        assert changed.snapshot.job.budget == Budget(5500, "USD")
        assert changed.snapshot.links == ready.snapshot.links
        assert await store.ingest([A, B], LATER) == [changed]
        assert await store.saved(LATER) == [changed]
        async with db() as session:
            assert await session.scalar(text("PRAGMA journal_mode")) == "wal"
            assert await session.scalar(text("PRAGMA foreign_keys")) == 1
            assert await session.scalar(text("SELECT version_num FROM alembic_version")) == "0007"
            assert await session.scalar(select(func.count()).select_from(Publication)) == 3
            assert await session.scalar(select(func.count()).select_from(Order)) == 2
            order = await session.get(Order, saved.id)
            assert SNAPSHOT.validate_json(order.snapshot) == changed.snapshot


async def test_rollback_includes_new_orders_and_edits(store):
    (original,) = await store.ingest([A], NOW)
    with pytest.raises(ValueError):
        await store.ingest([ROLE, changed_rate(NOW, LATER), replace(B, external_id="")], LATER)
    assert await store.get(original.id, LATER) == original
    assert await store.find(ROLE.source, ROLE.external_id, LATER) is None


async def test_owner_isolation_and_concurrent_import(store):
    other = Store(store.sessions, 202, PROFILE)
    first, second = await asyncio.gather(store.ingest([A], NOW), store.ingest([B], NOW))
    assert first[0].id == second[0].id
    current = await store.get(first[0].id, NOW)
    assert len(current.snapshot.links) == 2
    assert await other.get(current.id, NOW) is None
    assert await other.mark(current, "saved") is None
    calls = await asyncio.gather(store.mark(current, "saved"), store.mark(current, "saved"))
    assert calls.count(None) == 1
    assert await other.saved(NOW) == []
    (separate,) = await other.ingest([A], NOW)
    assert separate.id != current.id


async def test_simultaneous_feeds_do_not_rely_on_sqlite_busy_timeout(store):
    # Simulate another import taking longer than the driver's busy timeout.
    @event.listens_for(store.sessions.kw["bind"].sync_engine, "checkout")
    def no_wait(connection, *_):
        connection.execute("PRAGMA busy_timeout=0")

    names = ("First", "Second", "Third", "Fourth")
    results = await asyncio.gather(
        *(store.complete_search(name, Batch([replace(A, source=name)]), NOW) for name in names),
        return_exceptions=True,
    )
    assert results == [None] * len(names)
    for name in names:
        assert (await store.source_state(name)).success == NOW.timestamp()
    assert len((await store.find(names[0], A.external_id, NOW)).snapshot.links) == len(names)


async def test_manual_merge_preserves_bookmark_and_rejects_stale_click(store):
    (similar,) = publications("similar", NOW)
    first, second = await store.ingest([A, similar], NOW)
    assert await store.suggestion(first, NOW) == second
    saved = await store.mark(second, "saved")
    assert await store.merge(first, second, NOW) is None
    merged = await store.merge(first, saved, NOW)
    assert await store.saved(NOW) == [merged]
    assert len(merged.snapshot.links) == 2
    assert await store.get(second.id, NOW) is None
    assert await store.ingest([A, similar], NOW) == [merged]
    assert await store.merge(first, saved, NOW) is None
    (role,) = await store.ingest([ROLE], NOW)
    assert role.id != second.id
    assert await store.merge(merged, role, NOW) is None
    assert await store.suggestion(merged, NOW) is None


async def test_hidden_survives_reimport_and_can_be_restored(store):
    (item,) = await store.ingest([A], NOW)
    saved = await store.mark(item, "saved")
    hidden = await store.mark(saved, "hidden")
    assert await store.saved(NOW) == []
    (edited,) = await store.ingest([B, changed_rate(NOW, LATER)], LATER)
    assert edited.id == hidden.id and edited.state == "hidden"
    assert await store.mark(hidden, "new") is None
    restored = await store.mark(edited, "new")
    assert restored.state == "new"


async def test_combines_independent_routes_and_conflicting_evidence(store):
    paid = replace(A, job=replace(A.job, text="Python. Pay to apply. EU only."))
    (first,) = await store.ingest([paid], NOW)
    assert first.snapshot.result.outcome == Outcome.HIDE
    free = replace(B, job=replace(B.job, url=A.job.url + "/?utm_source=board"))
    (combined,) = await store.ingest([free], NOW)
    result = combined.snapshot.result
    assert result.outcome == Outcome.CHECK and result.country.status == Status.CONFLICT
    assert {e.url for e in result.country.evidence} == {paid.job.url, free.job.url}
    assert [r.cost for r in result.routes] == [Cost.PAID, Cost.DIRECT]
    assert result.selected.evidence.url == free.job.url
    edited = replace(paid, job=replace(paid.job, text="Python. Pay to apply. Worldwide."))
    (updated,) = await store.ingest([edited], LATER)
    assert updated.snapshot.result.outcome == Outcome.FIT


async def test_different_roles_and_external_ids(store):
    role = replace(ROLE, job=replace(ROLE.job, url=A.job.url, text=A.job.text))
    first, second = await store.ingest([A, role], NOW)
    assert first.id != second.id
    changed = replace(A, job=replace(A.job, url="https://example.net/new", text="Python ETL"))
    assert (await store.ingest([changed], LATER))[0].id == first.id


def test_url_and_text_identity():
    assert (
        url_key("https://EXAMPLE.ORG:443/x/?utm_source=B&b=2&a=1")
        == "https://example.org/x?a=1&b=2"
    )
    assert url_key("https://example.org/?id=1") != url_key("https://example.org/?id=2")
    assert url_key("https://example.org/#1") != url_key("https://example.org/#2")
    assert same_order(A, replace(B, job=replace(B.job, company=" PAPER  orchard ")))
    assert not same_order(A, replace(B, job=replace(B.job, company="Elsewhere")))
    assert not same_order(A, replace(B, source="A"))
    assert not same_order(A, Posting("C", "42", example("ready", NOW)))


async def test_offline_demo(tmp_path, capsys):
    await run(tmp_path / "demo.sqlite")
    output = capsys.readouterr().out
    for part in (
        "публикаций 3 · заказов 2",
        "Подходит · 1",
        "Проверить · 1",
        "Черновик",
        "Закладок 1 · ссылок 2",
        "55 USD/ч",
    ):
        assert part in output


async def test_mirror_does_not_join_two_listings_from_one_source(store):
    second = replace(A, external_id="two", job=replace(A.job, url=A.job.url + "/two"))
    first, other = await store.ingest([A, B, second], NOW)
    assert first.id != other.id
    mirror = replace(B, external_id="two", job=replace(B.job, url=second.job.url + "?utm_medium=x"))
    (matched,) = await store.ingest([mirror], NOW)
    assert matched.id == other.id
    assert len(matched.snapshot.links) == 2


async def test_saved_refreshes_after_time_and_profile_change(store):
    (order,) = await store.ingest([A, B], NOW)
    saved = await store.mark(order, "saved")
    later = NOW + timedelta(days=4)
    (older,) = await store.saved(later)
    assert older.revision > saved.revision and older.snapshot.result.score == 90
    blocked = PROFILE.model_copy(update={"blocked_domains": ["example.net"]})
    (filtered,) = await Store(store.sessions, store.owner_id, blocked).saved(later)
    assert filtered.snapshot.result.outcome == Outcome.HIDE
    assert filtered.revision > older.revision
    assert await store.mark(older, "hidden") is None
