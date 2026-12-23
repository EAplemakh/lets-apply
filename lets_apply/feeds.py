"""Read public RSS and Atom feeds. Only the HTTP client may open a URL."""

import asyncio
import io
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import feedparser  # type: ignore[import-untyped]
import httpx
import yaml
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from .collection import Batch, Posting, url_key, weekly_hours
from .http import MAX_BYTES, PYTHON_URL, XML_TYPES, SourceError, client, read_bytes
from .models import Job


class Feed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    name: str = Field(pattern=r"^[\w][\w .-]{0,31}$")
    url: str = Field(max_length=1500)
    minutes: int = Field(ge=30, le=10080, default=30)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("URL") from None
        if (
            url.scheme != "https"
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+", url.host)
            or url.port is not None
            or url.userinfo
            or url.fragment
            or re.search(r"[\s\\]", value)
        ):
            raise ValueError("URL")
        return str(url)


PYTHON = Feed(name="Python.org", url=PYTHON_URL)
DJANGO_URL = "https://djangojobboard.com/feed/rss/"
WWR_URLS = (
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
)
WWR_MAX_BYTES = 5 * 1024 * 1024


def load_feeds(path: Path = Path("feeds.yaml")) -> tuple[Feed, ...]:
    try:
        extra = TypeAdapter(list[Feed]).validate_python(yaml.safe_load(path.read_text("utf-8")))
        feeds = (PYTHON, *extra)
        names = {feed.name.strip().casefold() for feed in feeds}
        if (
            len(names) != len(feeds)
            or names & {"a", "b", "himalayas", "hacker news"}
            or len({feed.url for feed in feeds}) != len(feeds)
        ):
            raise ValueError
        return feeds
    except FileNotFoundError:
        return (PYTHON,)
    except (OSError, ValueError, yaml.YAMLError):
        raise ValueError("Проверь feeds.yaml, имена, HTTPS-ссылки и интервалы лент.") from None


def plain(value: str) -> str:
    soup = BeautifulSoup(value, "html.parser")
    return " ".join(" ".join(soup.stripped_strings).split())


def entry_date(entry: dict[str, Any], key: str) -> datetime | None:
    # FeedParserDict aliases updated to published. Only accept explicit fields.
    parsed = dict.get(entry, key + "_parsed")
    if parsed:
        year, month, day, hour, minute, second = parsed[:6]
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    return None


def posting(feed: Feed, entry: dict[str, Any], now: datetime) -> Posting:
    link = entry.get("link", "").strip()
    if not link or len(link) > 1500 or re.search(r"[\s\\\x00-\x1f\x7f]", link):
        raise ValueError("link")
    normalized = url_key(link)
    url = httpx.URL(link)
    if not url.host or (feed == PYTHON and url.host != "www.python.org"):
        raise ValueError("host")
    if feed.url in (*WWR_URLS, DJANGO_URL) and (
        url.scheme != "https" or url.host != httpx.URL(feed.url).host or url.port is not None
    ):
        raise ValueError("board link")
    external_id = entry.get("id", "").strip() or normalized
    title = plain(entry.get("title", ""))
    content = next((part["value"] for part in entry.get("content", []) if part.get("value")), "")
    text = plain(content or entry.get("summary", ""))
    if not title or not text or len(title) > 300 or len(external_id) > 1500:
        raise ValueError("entry")
    company = ""
    expires_at = None
    if feed == PYTHON:
        role, _, employer = title.rpartition(", ")
        if role and employer:
            title, company = role, employer
    elif feed.url in WWR_URLS:
        employer, _, role = title.partition(": ")
        if employer.strip() and role:
            company, title = employer.strip(), role
        # WWR often specifies Full-Time only in the RSS extension.
        details = [plain(entry.get(field, "")) for field in ("type", "region")]
        text = "\n".join(filter(None, [*details, text]))
        if expiry := entry.get("expires_at"):
            expires_at = parsedate_to_datetime(expiry)
            if expires_at.tzinfo is None:
                raise ValueError("expires_at")
            expires_at = expires_at.astimezone(UTC)
    if len(text) > 100_000:
        raise ValueError("description")
    job = Job(
        title=title,
        company=company,
        text=text,
        url=link,
        language="ru" if re.search("[а-яА-ЯёЁ]{3}", text) else "en",
        discovered_at=now,
        published_at=entry_date(entry, "published"),
        updated_at=entry_date(entry, "updated"),
        hours=weekly_hours(text),
    )
    return Posting(feed.name, external_id, job, expires_at=expires_at)


def valid_structure(data: bytes, count: int) -> bool:
    # feedparser also accepts misplaced entries, e.g. RSS items outside a channel.
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, LookupError, ValueError):
        return False
    tag = root.tag.split("}")[-1]
    paths = {"rss": "{*}channel/{*}item", "RDF": "{*}item", "feed": "{*}entry"}
    return tag in paths and len(root.findall(paths[tag])) == count


def parse_feed(feed: Feed, data: bytes, now: datetime) -> Batch:
    # Even bytes can be treated as a filename by feedparser. Always pass a stream.
    if b"<!DOCTYPE" in data.replace(b"\0", b"").upper():
        raise SourceError("RSS/Atom · DTD")
    parsed = feedparser.parse(io.BytesIO(data))
    if not parsed.get("version", "").startswith(("rss", "atom")) or not parsed.entries:
        raise SourceError("RSS/Atom · нет записей")
    seen: dict[str, Posting] = {}
    errors = int(bool(parsed.bozo) or not valid_structure(data, len(parsed.entries)))
    duplicates = 0
    for entry in parsed.entries:
        try:
            item = posting(feed, entry, now)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, httpx.InvalidURL):
            errors += 1
            continue
        if previous := seen.get(item.external_id):
            duplicates += 1
            # A promoted WWR listing may also appear with an older publication date.
            date = item.job.published_at
            if (
                feed.url not in WWR_URLS
                or not date
                or (previous.job.published_at and previous.job.published_at >= date)
            ):
                continue
        seen[item.external_id] = item
    if not seen:
        raise SourceError("RSS/Atom · нет пригодных записей")
    return Batch(
        list(seen.values()),
        pages=1,
        duplicates=duplicates,
        errors=errors,
        full_window=not errors,
    )


async def collect(
    feed: Feed, http: httpx.AsyncClient, now: datetime, cursor: str | None = None
) -> Batch:
    cache = json.loads(cursor) if cursor else {}
    if cache.get("url") != feed.url:
        cache = {}
    validators = {}
    if cache.get("etag"):
        validators["If-None-Match"] = cache["etag"]
    if cache.get("last-modified"):
        validators["If-Modified-Since"] = cache["last-modified"]
    limit = WWR_MAX_BYTES if feed.url in WWR_URLS else MAX_BYTES
    data, headers = await read_bytes(
        http, feed.url, types=XML_TYPES, validators=validators, max_bytes=limit
    )
    if data is None:
        batch = Batch([])
    else:
        batch = await asyncio.to_thread(parse_feed, feed, data, now)
        if batch.errors:
            return replace(batch, cursor=cursor)
        cache = {"url": feed.url}
    for key in ("etag", "last-modified"):
        value = headers.get(key, "")
        if value and value.isascii() and value.isprintable() and len(value) <= 1024:
            cache[key] = value
    return replace(batch, cursor=json.dumps(cache))


async def probe() -> None:
    candidates = [
        Feed(
            name="RWFA " + kind,
            url=f"https://www.realworkfromanywhere.com/remote-{kind}-jobs/rss.xml",
        )
        for kind in ("backend", "software-developer")
    ]
    feeds = [PYTHON, *candidates]
    async with client(feeds=(f.url for f in feeds)) as http:
        for feed in feeds:
            try:
                batch = await collect(feed, http, datetime.now(UTC))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, SourceError) else type(exc).__name__
                print(f"{feed.name} · ошибка · {reason}")
                continue
            undated = sum(p.job.published_at is None for p in batch.postings)
            print(
                f"{feed.name} · записей {len(batch.postings)} · без даты {undated} "
                f"· ошибок XML и записей {batch.errors} · дублей {batch.duplicates}"
            )


if __name__ == "__main__":
    asyncio.run(probe())
