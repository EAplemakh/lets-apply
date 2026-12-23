import asyncio
import threading
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from test_himalayas import NOW, PROFILE

from lets_apply import feeds
from lets_apply.feeds import PYTHON, Feed, collect, load_feeds, parse_feed
from lets_apply.http import PYTHON_URL, SourceError, client
from lets_apply.matching import assess
from lets_apply.models import Cost
from lets_apply.sources import SOURCES

OTHER = Feed(name="Example", url="https://jobs.example.org/rss.xml", minutes=60)
BODY = "Worldwide. SQL tuning and Python automation for a data migration. 10 hours per week."


def entry(number, *, date="", body=BODY, title="SQL tuning", host="www.python.org"):
    return (
        f"<item><title>{title}</title><guid isPermaLink='false'>{number}</guid>"
        f"<link>https://{host}/jobs/{number}/</link>{date}"
        f"<description><![CDATA[<p>{body}</p>]]></description></item>"
    )


def rss(*items):
    return (
        '<rss version="2.0"><channel><title>Jobs</title>' + "".join(items) + "</channel></rss>"
    ).encode()


def response(data, **headers):
    return httpx.Response(
        200, content=data, headers={"content-type": "application/rss+xml", **headers}
    )


def test_undated_rss_keeps_discovery_independent_and_filters_html():
    xml = rss(entry(1, body=BODY + "<script>EU only</script>"), entry(1))
    batch = parse_feed(PYTHON, xml, NOW)
    assert batch.full_window and batch.duplicates == 1 and not batch.errors
    (item,) = batch.postings
    assert item.source == "Python.org" and item.external_id == "1"
    assert item.job.text == BODY and item.job.hours == 10
    assert item.job.published_at is item.job.updated_at is None
    assert item.job.discovered_at == NOW
    result = assess(item.job, PROFILE, NOW)
    assert result.notify and result.selected.cost == Cost.UNKNOWN
    assert result.parts[-1].points_twice == 10


def test_atom_content_dates_original_link_and_russian():
    xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <title>SQL</title><id>urn:abc</id><updated>2026-12-21T15:00:00+03:00</updated>
    <link rel="alternate" href="https://example.org/job?a=1&amp;utm_source=rss"/>
    <summary>Short</summary><content type="html">&lt;p&gt;Нужен Python&lt;/p&gt;</content>
    </entry></feed>"""
    (item,) = parse_feed(OTHER, xml.encode(), NOW).postings
    assert item.external_id == "urn:abc" and item.job.published_at is None
    assert item.job.updated_at == NOW and item.job.language == "ru"
    assert item.job.text == "Нужен Python"
    assert item.job.url == "https://example.org/job?a=1&utm_source=rss"


def test_publication_not_update_and_link_fallback():
    item = entry(1, date="<pubDate>Mon, 21 Dec 2026 11:00:00 GMT</pubDate>")
    xml = rss(item.replace("<guid isPermaLink='false'>1</guid>", ""))
    (post,) = parse_feed(PYTHON, xml, NOW).postings
    assert post.external_id == "https://www.python.org/jobs/1"
    assert post.job.published_at == NOW - timedelta(hours=1)
    assert post.job.updated_at is None


@pytest.mark.parametrize("data", [b"", b"/etc/hosts", b"<html/>", rss(), rss(entry(1, title=""))])
def test_unusable_document_is_failure(data):
    with pytest.raises(SourceError):
        parse_feed(PYTHON, data, NOW)


@pytest.mark.parametrize(
    "bad",
    [
        entry(2, body=""),
        entry(2, host="other.example.org"),
        entry(2).replace("https://", "javascript:"),
        entry(2).replace("https://", "https://user@"),
        entry(2, title=""),
        entry(2).replace("<link>", "<unused>").replace("</link>", "</unused>"),
    ],
)
def test_one_bad_entry_preserves_good_sibling(bad):
    batch = parse_feed(PYTHON, rss(entry(1), bad), NOW)
    assert batch.errors == 1 and not batch.full_window
    assert [p.external_id for p in batch.postings] == ["1"]


def test_local_config(tmp_path):
    path = tmp_path / "feeds.yaml"
    assert load_feeds(path) == (PYTHON,)
    path.write_text(f"- name: Example\n  url: {OTHER.url}\n  minutes: 60\n")
    assert load_feeds(path) == (PYTHON, OTHER)
    assert [s.name for s in SOURCES] == ["Himalayas", "Hacker News", "Python.org"]


@pytest.mark.parametrize(
    "item",
    [
        "name: A, url: https://jobs.example.org/feed",
        "name: Hacker News, url: https://jobs.example.org/feed",
        "name: Example, url: https://www.python.org/jobs/feed/rss/",
        "name: Example, url: https://localhost/feed",
        "name: Example, url: http://jobs.example.org/feed",
        "name: Example, url: https://user:pass@jobs.example.org/feed",
        "name: Example, url: https://jobs.example.org:8000/feed",
        "name: Example, url: https://jobs.example.org/feed, minutes: 0",
    ],
)
def test_invalid_config(tmp_path, item):
    path = tmp_path / "feeds.yaml"
    path.write_text("- {" + item + "}")
    with pytest.raises(ValueError, match="feeds.yaml"):
        load_feeds(path)


async def test_exact_urls_and_dns(monkeypatch):
    lookup = AsyncMock(return_value=[(0, 0, 0, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)

    async def transport(self, request):
        assert request.url.host == "8.8.8.8"
        assert request.extensions["sni_hostname"] == request.headers["host"] == "jobs.example.org"
        assert "application/atom+xml" in request.headers["accept"]
        return response(rss(entry(1)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    async with client(feeds=[PYTHON_URL, OTHER.url]) as http:
        for path in [PYTHON_URL + "other", OTHER.url + "?token=1", "https://example.com/"]:
            with pytest.raises(SourceError, match="URL"):
                await http.get(path)
        lookup.assert_not_called()
        assert len((await collect(OTHER, http, NOW)).postings) == 1
        lookup.return_value = [(0, 0, 0, "", ("127.0.0.1", 443))]
        with pytest.raises(SourceError, match="DNS"):
            await collect(PYTHON, http, NOW)


async def test_slow_parser_off_event_loop(monkeypatch):
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()

    def parse(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        return parse_feed(*args)

    monkeypatch.setattr(feeds, "parse_feed", parse)
    async with client(httpx.MockTransport(lambda req: response(rss(entry(1))))) as http:
        task = asyncio.create_task(collect(PYTHON, http, NOW))
        await asyncio.wait_for(started.wait(), 1)
        assert not task.done()
        release.set()
        assert (await task).full_window


def test_items_outside_channel_do_not_count_as_full_success():
    xml = rss(entry(1)).replace(b"<channel>", b"").replace(b"</channel>", b"")
    assert parse_feed(PYTHON, xml, NOW).errors == 1
    with pytest.raises(SourceError, match="DTD"):
        parse_feed(PYTHON, b"<!DOCTYPE rss>" + rss(entry(1)), NOW)


def test_django_uses_original_link_without_guessing_company_or_date():
    feed = Feed(name="Django Job Board", url=feeds.DJANGO_URL)
    xml = rss(entry(1, host="djangojobboard.com"), entry(2, host="other.example.org"))
    batch = parse_feed(feed, xml, NOW)
    assert batch.errors == 1
    (item,) = batch.postings
    assert item.job.url == "https://djangojobboard.com/jobs/1/"
    assert item.job.title == "SQL tuning" and not item.job.company
    assert item.job.published_at is None


@pytest.mark.parametrize("url", feeds.WWR_URLS)
def test_wwr_role_employment_original_link_and_expiry(url):
    feed = Feed(name="We Work Remotely Test", url=url, minutes=60)
    fields = (
        "<type>Full-Time</type><region>US only</region>"
        "<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate>"
        "<expires_at>Tue, 22 Dec 2026 12:00:00 GMT</expires_at>"
    )
    job = entry(
        10, host="weworkremotely.com", title="Example : Engineer: Python", date=fields
    ).replace("/jobs/10/", "/remote-jobs/example?utm_source=feed")
    older = job.replace("10:00:00", "09:00:00")
    for pair in [(job, older), (older, job)]:
        batch = parse_feed(feed, rss(*pair), NOW)
        assert batch.duplicates == 1 and not batch.errors
        (item,) = batch.postings
        assert item.external_id == "10"
        assert item.job.company == "Example" and item.job.title == "Engineer: Python"
        assert item.job.url == "https://weworkremotely.com/remote-jobs/example?utm_source=feed"
        assert item.job.published_at == NOW - timedelta(hours=2)
        assert item.expires_at == NOW + timedelta(days=1)
        result = assess(item.job, PROFILE, NOW)
        assert not result.notify and any("полный день" in r for r in result.reasons)
        assert "US only" in item.job.text
    for invalid in (
        job.replace("weworkremotely.com", "elsewhere.example.org"),
        job.replace("https:", "http:"),
        job.replace("Tue, 22 Dec 2026", "invalid"),
    ):
        assert parse_feed(feed, rss(job, invalid), NOW).errors == 1


async def test_larger_response_limit_only_for_wwr_categories():
    wwr = Feed(name="We Work Remotely Full-Stack", url=feeds.WWR_URLS[1])
    data = rss(entry(1, host="weworkremotely.com")) + b" " * feeds.MAX_BYTES
    async with client(httpx.MockTransport(lambda req: response(data))) as http:
        assert (await collect(wwr, http, NOW)).full_window
        with pytest.raises(SourceError, match="size"):
            await collect(OTHER, http, NOW)
        data = b" " * (feeds.WWR_MAX_BYTES + 1)
        with pytest.raises(SourceError, match="size"):
            await collect(wwr, http, NOW)
