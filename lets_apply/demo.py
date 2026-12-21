from dataclasses import replace
from datetime import datetime, timedelta

from .models import Budget, Job

SCENARIOS = ("worldwide", "ready", "eu", "paid", "unknown", "fixed", "ru")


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
