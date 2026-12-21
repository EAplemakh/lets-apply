import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from lets_apply.himalayas import SOURCE, collect, parse_page
from lets_apply.http import client
from lets_apply.matching import assess
from lets_apply.models import Budget, Cost, Outcome, Status
from lets_apply.profile import EXAMPLE, load_profile

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
PROFILE = load_profile(EXAMPLE)


def vacancy(slug="etl", **fields):
    url = f"https://himalayas.app/companies/example/jobs/{slug}"
    return (
        dict(
            guid=url,
            applicationLink=url + "?utm_source=api&ref=a%2Bb",
            companyName="Example",
            title="Data migration",
            description="<p>Worldwide. 10 hours per week.</p>"
            "<script>EU only</script><div>SQL &amp; ETL</div>",
            employmentType="Contractor",
            pubDate=int(NOW.timestamp()),
            expiryDate=int((NOW + timedelta(days=2)).timestamp()),
            locationRestrictions=[],
            timezoneRestrictions=[],
            minSalary=45.25,
            currency="USD",
            salaryPeriod="hourly",
        )
        | fields
    )


def parse(**fields):
    return parse_page(json.dumps({"jobs": [vacancy(**fields)]}).encode(), NOW)[0]


def test_mapping():
    item = parse()
    assert item.source == SOURCE and item.external_id == item.job.url == vacancy()["guid"]
    job = item.job
    assert job.application_url == vacancy()["applicationLink"]
    assert item.expires_at == NOW + timedelta(days=2)
    assert job.updated_at == job.discovered_at == NOW and job.published_at is None
    assert job.hours == 10 and job.budget == Budget(4525, "USD")
    assert "SQL & ETL" in job.text and "EU only" not in job.text
    result = assess(job, PROFILE, NOW)
    assert result.outcome == Outcome.CHECK and result.notify
    assert result.country.status == Status.UNKNOWN and result.selected.cost == Cost.UNKNOWN
    assert parse(salaryPeriod="annual").job.budget is None
    assert parse(minSalary=None, maxSalary=100).job.budget is None


def test_restrictions_and_tasks():
    for fields in ({"locationRestrictions": ["US"]}, {"timezoneRestrictions": [-8, -7]}):
        assert assess(parse(**fields).job, PROFILE, NOW).outcome == Outcome.HIDE
    for task in ["SQL tuning", "Data migration"]:
        job = parse(
            title=task,
            description="We pay Russian individual entrepreneurs. Free form.",
            locationRestrictions=["Russia"],
            timezoneRestrictions=[3],
        ).job
        result = assess(job, PROFILE, NOW)
        assert result.outcome == Outcome.FIT and result.notify and result.task


@pytest.mark.parametrize(
    "fields",
    [
        {"applicationLink": "http://127.0.0.1/"},
        {"guid": "https://himalayas.app@evil.test/"},
        {"guid": "https://himalayas.app/companies/../jobs/etl"},
        {"expiryDate": "123"},
        {"pubDate": True},
        {"title": " "},
    ],
)
def test_bad_entry_fails_page(fields):
    with pytest.raises(ValueError):
        parse(**fields)


async def test_pages():
    calls = []

    async def api(request):
        calls.append((request.url.params["employment_type"], request.url.params["page"]))
        assert request.url.params["sort"] == "recent"
        jobs = {"1": [vacancy()], "2": [vacancy(minSalary=55, pubDate=int(NOW.timestamp()) + 1)]}
        return httpx.Response(
            200, json={"jobs": jobs.get(request.url.params["page"], []), "totalCount": 1}
        )

    async with client(httpx.MockTransport(api)) as http:
        batch = await collect(http, NOW)
    assert calls == [(kind, str(i)) for kind in ("Contractor", "Part Time") for i in (1, 2, 3)]
    assert len(batch.postings) == 1 and batch.postings[0].job.budget == Budget(5500, "USD")


async def test_cancel():
    started = asyncio.Event()

    async def api(request):
        started.set()
        await asyncio.Event().wait()

    async with client(httpx.MockTransport(api)) as http:
        task = asyncio.create_task(collect(http, NOW))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("text", ["8–12 hours/week", "5 to 10 hours per week", "8 - 12h/week"])
def test_do_not_guess_hours(text):
    assert parse(description=text).job.hours is None


async def test_single_lookup_ignores_external_links():
    def api(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"jobs": []})
        assert request.url.path == "/jobs/api/companies/example/jobs/etl"
        return httpx.Response(200, json={"job": vacancy()})

    async with client(httpx.MockTransport(api)) as http:
        batch = await collect(http, NOW, ("https://example.org", vacancy()["guid"]))
    assert batch.postings == [parse()]
