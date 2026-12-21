from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    StringConstraints,
    model_validator,
)

Language = Literal["ru", "en"]
Search = Literal["one_off", "part_time", "startup"]
Percent = Annotated[int, Field(ge=0, le=100)]
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
EXAMPLE = Path(__file__).resolve().parents[1] / "profile.example.yaml"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class Weights(Config):
    task: Percent
    schedule: Percent
    country: Percent
    payment: Percent
    budget: Percent
    freshness: Percent

    @model_validator(mode="after")
    def check_sum(self) -> Self:
        if sum(self.model_dump().values()) != 100:
            raise ValueError("Сумма весов должна быть равна 100")
        return self


class Fact(Config):
    skill: Term
    language: Language
    text: Annotated[Term, Field(max_length=400)]


class Profile(Config):
    skills: list[Term] = Field(min_length=1)
    secondary: list[Term]
    languages: list[Language] = Field(min_length=1)
    searches: list[Search] = Field(min_length=1)
    hours_min: PositiveInt
    hours_max: PositiveInt
    prefer_async: bool
    max_calls: NonNegativeInt
    hourly: dict[Literal["USD", "RUB"], PositiveInt]
    blocked_domains: list[Term]
    blocked_aliases: list[Term]
    facts: list[Fact]
    weights: Weights
    notify_fit: Percent
    notify_check: Percent

    @model_validator(mode="after")
    def check_hours(self) -> Self:
        if self.hours_max < self.hours_min:
            raise ValueError("Неверный диапазон часов")
        return self


def load_profile(path: Path = Path("profile.yaml")) -> Profile:
    try:
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            content = EXAMPLE.read_text(encoding="utf-8")
        return Profile.model_validate(yaml.safe_load(content))
    except (OSError, ValueError, yaml.YAMLError):
        raise ValueError(
            "Проверь YAML профиля, обязательные поля, часы и сумму весов (100)."
        ) from None
