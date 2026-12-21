from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from .profile import Language, Search


class Outcome(StrEnum):
    FIT = "Подходит"
    CHECK = "Проверить"
    HIDE = "Скрыть"


class Status(StrEnum):
    YES = "подтверждено"
    NO = "не подходит"
    UNKNOWN = "нет подтверждения"
    CONFLICT = "противоречие"


class Cost(StrEnum):
    DIRECT = "бесплатный прямой контакт"
    FORM = "бесплатная форма"
    UNKNOWN = "цена неизвестна"
    PAID = "платный отклик"
    ACTIVITY = "нужны баллы или активность"

    @property
    def free(self) -> bool:
        return self in (Cost.DIRECT, Cost.FORM)


@dataclass(frozen=True)
class Evidence:
    quote: str
    url: str
    observed_at: datetime


@dataclass(frozen=True)
class Condition:
    status: Status
    evidence: tuple[Evidence, ...] = ()

    def __post_init__(self) -> None:
        if self.status != Status.UNKNOWN and not self.evidence:
            raise ValueError("Для вывода по стране или оплате нужно основание")


@dataclass(frozen=True)
class Route:
    evidence: Evidence
    cost: Cost
    original: bool = False
    permitted: bool = True


@dataclass(frozen=True)
class Budget:
    minor: int
    currency: str
    kind: Literal["hourly", "fixed"] = "hourly"
    estimated_hours: int | None = None

    def __post_init__(self) -> None:
        if self.minor < 0 or (self.estimated_hours is not None and self.estimated_hours <= 0):
            raise ValueError("Проверь сумму и оценку часов")


@dataclass(frozen=True)
class Job:
    title: str
    text: str
    language: Language
    url: str
    discovered_at: datetime
    published_at: datetime | None = None
    updated_at: datetime | None = None
    company: str = ""
    search: Search | None = None
    hours: int | None = None
    calls: int | None = None
    asynchronous: bool | None = None
    budget: Budget | None = None
    # Каждый путь оценивается независимо. При отсутствии полей разбираем текст.
    routes: tuple[Route, ...] = ()
    country: tuple[Condition, ...] = ()
    payment: tuple[Condition, ...] = ()
    application_url: str | None = None

    def evidence(self, quote: str) -> Evidence:
        return Evidence(quote, self.url, self.discovered_at)


@dataclass(frozen=True)
class ScorePart:
    name: str
    weight: int
    # 0, 1, 2 означают ноль, половину и полный вес.
    units: Literal[0, 1, 2]
    reason: str

    @property
    def points_twice(self) -> int:
        return self.units * self.weight


@dataclass(frozen=True)
class Assessment:
    outcome: Outcome
    country: Condition
    payment: Condition
    routes: tuple[Route, ...]
    selected: Route | None
    reasons: tuple[str, ...]
    skills: tuple[str, ...]
    task: str | None
    parts: tuple[ScorePart, ...] = ()
    notify: bool = False

    @property
    def score(self) -> int | None:
        if not self.parts:
            return None
        return (sum(part.points_twice for part in self.parts) + 1) // 2
