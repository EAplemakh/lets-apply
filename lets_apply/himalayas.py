"""Public search only. See https://himalayas.app/api and terms §113."""

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .collection import Batch, Posting
from .http import ResponseError, client, read_json
from .models import Budget, Condition, Job, Status

SOURCE = "Himalayas"
KINDS = ("Contractor", "Part Time")
# A window of recent results, not a crawl of the entire archive.
WINDOW = 3
GUID = re.compile(r"https://himalayas\.app/companies/[\w-]+/jobs/[\w-]+", re.ASCII)
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Timestamp = Annotated[int, Field(gt=0, le=253402300799)]


class Vacancy(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True, allow_inf_nan=False)
    guid: str = Field(max_length=1500)
    applicationLink: str = Field(max_length=1500)
    title: Name
    companyName: Name
    description: str = Field(min_length=1, max_length=100_000)
    employmentType: Name
    pubDate: Timestamp | None = None
    expiryDate: Timestamp
    locationRestrictions: list[Name] | None = None
    timezoneRestrictions: list[float] = Field(default_factory=list)
    minSalary: float | None = Field(default=None, ge=0, le=1e10)
    salaryPeriod: str | None = None
    currency: str | None = None

    @field_validator("guid")
    @classmethod
    def validate_guid(cls, value: str) -> str:
        if not GUID.fullmatch(value):
            raise ValueError("guid")
        return value

    @field_validator("applicationLink")
    @classmethod
    def validate_link(cls, value: str) -> str:
        if not re.fullmatch(r"https://himalayas\.app/[^\s\\\x00-\x1f\x7f]+", value):
            raise ValueError("applicationLink")
        return value

    def posting(self, now: datetime) -> Posting:
        soup = BeautifulSoup(self.description, "html.parser")
        text = " ".join(" ".join(soup.stripped_strings).split())
        if not text:
            raise ValueError("description")
        budget = None
        if (
            self.salaryPeriod == "hourly"
            and self.minSalary is not None
            and self.currency in ("USD", "RUB", "EUR", "GBP")
        ):
            budget = Budget(int(Decimal(str(self.minSalary)) * 100), self.currency)
        # Avoid treating the upper bound of a range as exact hours.
        hours = re.search(
            r"(?<![\d.,–—-])(\d{1,3})\s*(?:h(?:ours?|rs?)?|ч(?:ас(?:а|ов)?)?)"
            r"\s*(?:/\s*|per |a |в )(?:week|неделю|нед)\b",
            text,
            re.I,
        )
        if hours and re.search(r"(?:[-–—]|\bto|\bдо)\s*$", text[: hours.start()], re.I):
            hours = None
        job = Job(
            title=" ".join(self.title.split()),
            company=" ".join(self.companyName.split()),
            text=f"{self.employmentType}\n{text}",
            language="ru" if re.search("[а-яА-ЯёЁ]{3}", text) else "en",
            url=self.guid,
            application_url=self.applicationLink,
            discovered_at=now,
            updated_at=datetime.fromtimestamp(self.pubDate, UTC) if self.pubDate else None,
            budget=budget,
            hours=int(hours[1]) if hours else None,
        )
        locations = {v.casefold() for v in self.locationRestrictions or []}
        if self.timezoneRestrictions and not any(
            h in range(2, 13) for h in self.timezoneRestrictions
        ):
            job = replace(
                job,
                country=(
                    Condition(
                        Status.NO,
                        (job.evidence(f"timezoneRestrictions = {self.timezoneRestrictions}"),),
                    ),
                ),
            )
        elif locations and "worldwide" not in locations:
            status = Status.YES if locations & {"ru", "russia", "russian federation"} else Status.NO
            job = replace(
                job,
                country=(
                    Condition(
                        status,
                        (job.evidence("locationRestrictions = " + ", ".join(sorted(locations))),),
                    ),
                ),
            )
        return Posting(SOURCE, self.guid, job, datetime.fromtimestamp(self.expiryDate, UTC))


class Page(BaseModel):
    jobs: list[Vacancy] = Field(max_length=50)


def parse_page(data: bytes, now: datetime) -> list[Posting]:
    return [v.posting(now) for v in Page.model_validate_json(data).jobs]


async def collect(
    http: httpx.AsyncClient,
    now: datetime,
    recheck: tuple[str, ...] = (),
    *,
    window: int = WINDOW,
) -> Batch:
    seen: dict[str, Posting] = {}
    pages = duplicates = 0
    for kind in KINDS:
        for page in range(1, window + 1):
            data = await read_json(
                http, "search", {"employment_type": kind, "sort": "recent", "page": str(page)}
            )
            postings = await asyncio.to_thread(parse_page, data, now)
            pages += 1
            if not postings:
                break
            for item in postings:
                old = seen.get(item.external_id)
                if old:
                    duplicates += 1
                    if old.job.updated_at and (
                        not item.job.updated_at or item.job.updated_at <= old.job.updated_at
                    ):
                        continue
                seen[item.external_id] = item

    closed = []
    for guid in recheck:
        if guid in seen or not GUID.fullmatch(guid):
            continue
        try:
            data = await read_json(http, guid.removeprefix("https://himalayas.app/"))
        except ResponseError as exc:
            if exc.status not in (404, 410):
                raise
            closed.append(guid)
        else:
            vacancy = Single.model_validate_json(data).job
            if vacancy.guid != guid:
                raise ValueError("guid")
            seen[guid] = await asyncio.to_thread(vacancy.posting, now)
    return Batch(list(seen.values()), tuple(closed), pages, duplicates)


class Single(BaseModel):
    job: Vacancy


async def probe() -> None:
    try:
        async with client() as http:
            batch = await collect(http, datetime.now(UTC))
    except ResponseError as exc:
        raise SystemExit(f"Himalayas · {exc} · Retry-After {exc.retry_after} с") from None
    except Exception as exc:
        raise SystemExit(f"Himalayas · ошибка проверки · {type(exc).__name__}") from None
    print(f"Himalayas · страниц {batch.pages} · уникальных записей {len(batch.postings)}")


if __name__ == "__main__":
    asyncio.run(probe())
