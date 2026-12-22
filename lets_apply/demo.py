from dataclasses import replace
from datetime import datetime, timedelta

from .collection import Posting
from .models import Budget, Job

SCENARIOS = ("worldwide", "ready", "eu", "paid", "unknown", "fixed", "ru")
DEMO_COMMANDS = {
    "ready": "Готов к отклику",
    "worldwide": "Уточнить условия",
    "ru": "На русском",
    "fixed": "Фиксированная цена",
    "rate": "Ставка 55 USD/ч",
    "similar": "Возможный дубль",
    "role": "Другая роль",
    "eu": "Только ЕС",
    "paid": "Платный отклик",
    "unknown": "Цена отклика неясна",
}


def example(scenario: str, now: datetime) -> Job:
    if scenario not in SCENARIOS:
        raise ValueError("Нет такого примера")
    location = "Worldwide."
    contact = "Apply by email to projects@example.org."
    budget = Budget(4500, "USD")
    if scenario in ("ready", "unknown", "fixed"):
        location = "Remote from Russia. We pay Russian individual entrepreneurs."
    if scenario == "eu":
        location = "EU only."
    if scenario == "paid":
        contact = "Pay to apply."
    if scenario == "unknown":
        contact = "Apply"
    if scenario == "fixed":
        budget = Budget(45000, "USD", "fixed")
    job = Job(
        title="Speed up a PostgreSQL import",
        text=f"Python ETL. Six-week contract. {location} {contact}",
        language="en",
        url="https://example.org/projects/import",
        discovered_at=now,
        published_at=now - timedelta(hours=2),
        search="one_off",
        hours=10,
        asynchronous=True,
        calls=1,
        budget=budget,
    )
    if scenario == "ru":
        return replace(
            job,
            title="Ускорить загрузку в PostgreSQL",
            text="Python ETL. Можно из РФ. Платим ИП РФ. Бесплатная форма.",
            language="ru",
        )
    return job


def publications(scenario: str, now: datetime) -> list[Posting]:
    base = {"role": "worldwide", "similar": "ready"}.get(scenario, scenario)
    job = replace(
        example(base, now),
        company="Paper Orchard" if scenario in ("ready", "role", "similar") else "",
        url=f"https://example.org/projects/{scenario}",
    )
    if scenario == "role":
        job = replace(
            job, title="Fix slow queries in PostgreSQL", text=job.text.replace("ETL", "SQL")
        )
    if scenario == "similar":
        job = replace(job, text=job.text + " Work on the nightly pipeline.")
    result = [Posting("A", scenario, job)]
    if scenario in ("ready", "worldwide"):
        url = f"https://example.net/listings/{scenario}"
        if scenario == "worldwide":
            url = job.url + "?utm_source=B"
        result.append(Posting("B", scenario, replace(job, url=url)))
    return result


def changed_rate(first_seen: datetime, now: datetime) -> Posting:
    item = publications("ready", first_seen)[0]
    changed = replace(item.job, budget=Budget(5500, "USD"), updated_at=now, discovered_at=now)
    return replace(item, job=changed)
