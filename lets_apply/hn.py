"""Public whoishiring items via https://github.com/HackerNews/API."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .collection import Batch, Posting, weekly_hours
from .http import HN_HOST, HN_LIMIT, ResponseError, SourceError, client, read_json
from .models import Job

SOURCE = "Hacker News"
API = f"https://{HN_HOST}/v0/"
PARALLEL = HN_LIMIT
INTERVAL = 15 * 60
TIMEOUT = 12
MONTHS = (
    "January February March April May June July August September October November December"
).split()
HIRING = "who is hiring?"
FREELANCE = "freelancer? seeking freelancer?"
Id = Annotated[int, Field(gt=0, le=2**63 - 1)]
# Thread -> comment -> time of last successful check, including rejected comments.
CURSOR = TypeAdapter(dict[int, dict[int, int]])


class User(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    id: Literal["whoishiring"]
    submitted: list[Id] = Field(min_length=1)


class Item(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    id: Id
    type: str = ""
    by: str = ""
    title: str = ""
    kids: list[Id] = Field(default_factory=list, max_length=5000)
    dead: bool = False
    deleted: bool = False
    parent: Id | None = None
    time: int | None = Field(default=None, gt=0, le=253402300799)
    text: str = Field(default="", max_length=100_000)

    def category(self, now: datetime) -> str | None:
        if self.dead or self.deleted or self.type != "story" or self.by != "whoishiring":
            return None
        previous = now.replace(day=1) - timedelta(days=1)
        title = " ".join(self.title.split()).casefold().removeprefix("ask hn: ")
        for date in (now, previous):
            month = MONTHS[date.month - 1].lower()
            for kind in (HIRING, FREELANCE):
                if title == f"{kind} ({month} {date.year})":
                    return kind
        return None

    def posting(self, parent: int, freelance: bool, now: datetime) -> Posting | None:
        if self.dead or self.deleted:
            return None
        if self.type != "comment" or self.parent is None or self.time is None:
            raise ValueError("comment")
        if self.parent != parent:
            return None
        soup = BeautifulSoup(self.text, "html.parser")
        for tag in soup.find_all(["p", "br"]):
            tag.insert_before("\n")
        lines = [" ".join(s.split()) for s in soup.get_text().splitlines() if s.strip()]
        if not lines:
            raise ValueError("empty comment")
        text = "\n".join(lines)
        if re.match(r"seeking work\b", text, re.I) or (
            freelance and not re.match(r"seeking freelancer\b", text, re.I)
        ):
            return None
        title = re.sub(r"^seeking freelancer\b[\s:|–—-]*", "", lines[0], flags=re.I)
        company, sep, role = title.partition("|")
        job = Job(
            title=(role.strip() or title or lines[0])[:200],
            company=company.strip()[:120] if sep else "",
            text=text,
            language="ru" if re.search("[а-яА-ЯёЁ]{3}", text) else "en",
            url=f"https://news.ycombinator.com/item?id={self.id}",
            published_at=datetime.fromtimestamp(self.time, UTC),
            discovered_at=now,
            hours=weekly_hours(text),
        )
        return Posting(SOURCE, str(self.id), job, thread_id=parent, freelance=freelance)


async def item(http: httpx.AsyncClient, number: int) -> Item:
    async with asyncio.timeout(TIMEOUT):
        data = await read_json(http, f"{API}item/{number}.json")
    result = Item.model_validate_json(data)
    if result.id != number:
        raise ValueError("item id")
    return result


async def threads(http: httpx.AsyncClient, now: datetime) -> list[Item]:
    user = User.model_validate_json(await read_json(http, API + "user/whoishiring.json"))
    found = []
    for number in dict.fromkeys(user.submitted[:8]):
        story = await item(http, number)
        if story.category(now):
            found.append(story)
    if not any(s.category(now) == HIRING for s in found):
        raise SourceError("Нет свежей ветки Who is hiring?")
    return found


def to_check(kids: set[int], checked: dict[int, int], stamp: int) -> list[int]:
    new = kids - checked.keys()
    missing = checked.keys() - kids
    # Check recent posts promptly and rotate older ones without depending on rank.
    due = {n for n in kids & checked.keys() if stamp - checked[n] >= INTERVAL}
    recent = set(sorted(due, reverse=True)[:4])
    older = sorted(due - recent, key=lambda n: (checked[n], n))[:8]
    return sorted(new | missing | recent | set(older))


async def collect(
    http: httpx.AsyncClient,
    now: datetime,
    cursor: str | None = None,
    bookmarks: tuple[tuple[int, int, bool], ...] = (),
) -> Batch:
    previous = CURSOR.validate_json(cursor) if cursor else {}
    checked: dict[int, dict[int, int]] = {}
    stamp = int(now.timestamp())
    work = []
    duplicates = 0
    stories = await threads(http, now)
    for story in stories:
        ids = set(story.kids)
        duplicates += len(story.kids) - len(ids)
        seen = checked[story.id] = previous.get(story.id, {})
        freelance = story.category(now) == FREELANCE
        for number in to_check(ids, seen, stamp):
            work.append((number, story.id, freelance, number in ids))

    for number, parent, freelance in bookmarks:
        if parent not in checked:
            work.append((number, parent, freelance, False))

    slots = asyncio.Semaphore(PARALLEL)
    postings: list[Posting] = []
    closed: list[str] = []
    errors = 0
    limited: list[ResponseError] = []

    async def read(number: int, parent: int, freelance: bool, listed: bool) -> None:
        nonlocal errors
        async with slots:
            if limited:
                return
            try:
                raw = await item(http, number)
                posting = await asyncio.to_thread(raw.posting, parent, freelance, now)
            except ResponseError as exc:
                if exc.status == 429 or exc.retry_after:
                    limited.append(exc)
                else:
                    errors += 1
                return
            except (TimeoutError, httpx.HTTPError, SourceError, ValueError):
                errors += 1
                return
            if posting:
                postings.append(posting)
            else:
                closed.append(str(number))
            if parent not in checked:
                return
            if listed or posting:
                checked[parent][number] = stamp
            else:
                checked[parent].pop(number, None)

    async with asyncio.TaskGroup() as group:
        for args in work:
            group.create_task(read(*args))
    if limited:
        raise max(limited, key=lambda e: e.retry_after)
    if errors and errors == len(work):
        raise SourceError("Не удалось прочитать комментарии")
    postings.sort(key=lambda p: int(p.external_id))
    return Batch(
        postings,
        tuple(sorted(closed)),
        len(stories),
        duplicates,
        cursor=CURSOR.dump_json(checked).decode(),
        skipped=len(closed),
        errors=errors,
        threads=tuple(checked),
    )


async def probe() -> None:
    try:
        now = datetime.now(UTC)
        async with client() as http:
            stories = await threads(http, now)
            story = next(s for s in stories if s.category(now) == HIRING and s.kids)
            comment = await item(http, story.kids[0])
            posting = comment.posting(story.id, False, now)
    except SourceError as exc:
        raise SystemExit(f"{SOURCE} · {exc} · Retry-After {exc.retry_after} с") from None
    except Exception as exc:
        raise SystemExit(f"{SOURCE} · ошибка проверки · {type(exc).__name__}") from None
    print(f"{SOURCE} · веток {len(stories)} · прямых ответов {len(set(story.kids))}")
    if posting:
        print(posting.job.url)


if __name__ == "__main__":
    asyncio.run(probe())
