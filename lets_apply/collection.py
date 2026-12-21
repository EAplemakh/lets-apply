"""Identity rules and construction of a single card from current publications."""

import re
from dataclasses import dataclass, replace
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .matching import assess
from .models import Assessment, Job
from .profile import Profile
from .rules import normalize


@dataclass(frozen=True)
class Posting:
    source: str
    external_id: str
    job: Job
    expires_at: datetime | None = None
    thread_id: int | None = None
    freelance: bool = False


@dataclass(frozen=True)
class Snapshot:
    job: Job
    result: Assessment
    links: tuple[tuple[str, str], ...]


def key(value: str) -> str:
    return " ".join(normalize(value).split())


def url_key(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("Нужна ссылка на публикацию без учётных данных")
    # Keep job IDs in query strings and fragments. Never change the displayed link.
    params = sorted(
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if not name.lower().startswith("utm_") and name.lower() not in ("gclid", "fbclid")
    )
    host = parts.netloc.lower()
    host = host.removesuffix(":443" if parts.scheme == "https" else ":80")
    return urlunsplit(
        (parts.scheme, host, parts.path.rstrip("/"), urlencode(params), parts.fragment)
    )


def same_order(a: Posting, b: Posting) -> bool:
    left, right = a.job, b.job
    if key(left.title) != key(right.title):
        return False
    if left.company and right.company and key(left.company) != key(right.company):
        return False
    if url_key(left.url) == url_key(right.url):
        return True
    # Short stock descriptions and different IDs on the same board are ambiguous.
    body = key(left.text)
    return bool(
        a.source != b.source
        and key(left.company)
        and key(left.company) == key(right.company)
        and len(body) >= 80
        and body == key(right.text)
    )


def possible_duplicate(a: Job, b: Job) -> bool:
    if not key(a.company) or key(a.company) != key(b.company) or key(a.title) != key(b.title):
        return False
    left = set(re.findall(r"\w+", normalize(a.text)))
    right = set(re.findall(r"\w+", normalize(b.text)))
    return len(left & right) >= max(5, 0.6 * len(left | right))


def summarize(
    postings: list[Posting], first_seen: datetime, profile: Profile, now: datetime
) -> Snapshot:
    # Prefer the most recently amended terms, filling gaps from other sources.
    jobs = tuple(
        sorted(
            (p.job for p in postings),
            key=lambda j: (j.updated_at or j.published_at or j.discovered_at, j.discovered_at),
            reverse=True,
        )
    )
    latest = jobs[0]
    job = replace(
        latest,
        discovered_at=first_seen,
        application_url=next((j.application_url for j in jobs if j.application_url), None),
        published_at=min((j.published_at for j in jobs if j.published_at), default=None),
        budget=next((j.budget for j in jobs if j.budget is not None), None),
        hours=next((j.hours for j in jobs if j.hours is not None), None),
        calls=next((j.calls for j in jobs if j.calls is not None), None),
        asynchronous=next((j.asynchronous for j in jobs if j.asynchronous is not None), None),
    )
    result = assess(job, profile, now, publications=jobs)
    return Snapshot(job, result, tuple((p.source, p.job.url) for p in postings))


@dataclass(frozen=True)
class Batch:
    postings: list[Posting]
    closed: tuple[str, ...] = ()
    pages: int = 0
    duplicates: int = 0
    cursor: str | None = None
    skipped: int = 0
    errors: int = 0
    threads: tuple[int, ...] = ()
    full_window: bool = False


def weekly_hours(text: str) -> int | None:
    # Avoid treating the upper bound of a range as exact hours.
    hours = re.search(
        r"(?<![\d.,–—-])(\d{1,3})\s*(?:h(?:ours?|rs?)?|ч(?:ас(?:а|ов)?)?)"
        r"\s*(?:/\s*|per |a |в )(?:week|неделю|нед)\b",
        text,
        re.I,
    )
    if hours and re.search(r"(?:[-–—]|\bto|\bдо)\s*$", text[: hours.start()], re.I):
        hours = None
    return int(hours[1]) if hours else None
