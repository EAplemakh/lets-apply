import asyncio
from datetime import timedelta

import httpx
import pytest
from test_himalayas import NOW, PROFILE

from lets_apply import hn
from lets_apply.http import ResponseError, client
from lets_apply.matching import assess
from lets_apply.models import Cost

TEXT = "Example | SQL tuning | Remote<p>10 hours per week. Email us at jobs@example.test."


def story(number, kids, month="December 2026", title="Who is hiring?"):
    return dict(
        id=number, type="story", by="whoishiring", title=f"Ask HN: {title} ({month})", kids=kids
    )


def comment(number, parent=100, text=TEXT, **fields):
    return (
        dict(id=number, type="comment", parent=parent, text=text, time=int(NOW.timestamp()))
        | fields
    )


class Feed:
    def __init__(self, *items):
        self.items = {item["id"]: item for item in items}
        self.calls = []

    async def __call__(self, request):
        assert request.url.host == "hacker-news.firebaseio.com"
        if request.url.path == "/v0/user/whoishiring.json":
            submitted = [n for n, item in self.items.items() if item.get("type") == "story"]
            return httpx.Response(200, json=dict(id="whoishiring", submitted=submitted))
        number = int(request.url.path.split("/")[-1].split(".")[0])
        self.calls.append(number)
        return httpx.Response(200, json=self.items.get(number))


async def test_threads_links_and_direct_children():
    feed = Feed(
        story(100, [101, 102, 103, 104, 105]),
        story(90, [91], "November 2026"),
        story(80, [81], "October 2026"),
        story(120, [121], title="Who wants to be hired?"),
        story(130, [131, 132, 133], title="Freelancer? Seeking freelancer?"),
        comment(101, kids=[110]),
        comment(102, dead=True),
        dict(id=103, deleted=True),
        comment(104, parent=101),
        comment(105, text="SEEKING WORK | ETL"),
        comment(91, 90),
        comment(131, 130, "<b>SEEKING FREELANCER</b> | ETL"),
        comment(132, 130, "SEEKING WORK | ETL"),
        comment(133, 130),
    )
    async with client(httpx.MockTransport(feed)) as http:
        batch = await hn.collect(http, NOW)
    found = {p.external_id: p.job for p in batch.postings}
    assert found.keys() == {"101", "91", "131"}
    assert not {81, 110, 121}.intersection(feed.calls)
    job = found["101"]
    assert job.url == "https://news.ycombinator.com/item?id=101"
    assert job.published_at == NOW and job.hours == 10 and "<p>" not in job.text
    result = assess(job, PROFILE, NOW)
    assert result.notify and result.selected.cost == Cost.DIRECT


async def test_reorder_edit_and_removal():
    feed = Feed(story(100, [103, 101]), comment(103), comment(101), comment(102))
    async with client(httpx.MockTransport(feed)) as http:
        first = await hn.collect(http, NOW)
        feed.calls.clear()
        feed.items[100]["kids"] = [101, 102, 103, 101]
        second = await hn.collect(http, NOW + timedelta(minutes=5), first.cursor)
        assert [p.external_id for p in second.postings] == ["102"]
        assert sorted(feed.calls) == [100, 102]
        feed.items[100]["kids"] = [103, 102]
        feed.items[101] = dict(id=101, deleted=True)
        feed.items[103]["text"] = "Example | ETL | EU only"
        third = await hn.collect(http, NOW + timedelta(minutes=15), second.cursor)
    assert third.closed == ("101",)
    assert any("EU only" in p.job.text for p in third.postings)


async def test_parallel_limit_and_retry_after():
    feed = Feed(story(100, list(range(101, 151))))
    active = peak = 0

    async def api(request):
        nonlocal active, peak
        if "/item/1" in request.url.path and not request.url.path.endswith("/100.json"):
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(0)
                return httpx.Response(429, headers={"Retry-After": "2400"})
            finally:
                active -= 1
        return await feed(request)

    async with client(httpx.MockTransport(api)) as http:
        with pytest.raises(ResponseError) as err:
            await hn.collect(http, NOW)
    assert err.value.retry_after == 2400
    assert 1 < peak <= hn.PARALLEL and active == 0


def test_rechecks_rotate_and_visit_low_ranked_ids():
    checked = dict.fromkeys(range(1, 41), 0)
    visited = set()
    for stamp in range(900, 5401, 900):
        selected = set(hn.to_check(set(checked), checked, stamp))
        assert {37, 38, 39, 40} <= selected
        assert len(selected) == 12
        visited |= selected
        checked.update(dict.fromkeys(selected, stamp))
    assert visited == set(checked)


async def test_previous_thread_until_new_month_posted():
    feed = Feed(story(100, [101]), comment(101))
    january = NOW.replace(year=2027, month=1, day=1)
    async with client(httpx.MockTransport(feed)) as http:
        assert (await hn.collect(http, january)).threads == (100,)
        with pytest.raises(hn.SourceError, match="Нет свежей ветки"):
            await hn.collect(http, january.replace(month=2))


async def test_unavailable_comment_is_not_a_deletion():
    feed = Feed(story(100, [101, 102]), comment(101), comment(102))
    async with client(httpx.MockTransport(feed)) as http:
        first = await hn.collect(http, NOW)
        feed.items[100]["kids"] = [102]
        del feed.items[101]
        partial = await hn.collect(http, NOW + timedelta(minutes=15), first.cursor)
        assert partial.errors == 1 and not partial.closed
        feed.items[101] = dict(id=101, dead=True)
        recovered = await hn.collect(http, NOW + timedelta(minutes=30), partial.cursor)
        assert recovered.closed == ("101",)
