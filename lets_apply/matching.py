from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from . import rules
from .models import Assessment, Budget, Condition, Cost, Job, Outcome, ScorePart, Status
from .profile import Profile


def schedule(job: Job, profile: Profile) -> ScorePart:
    reasons = []
    units: Literal[0, 1, 2] = 2
    if job.hours is None:
        reasons.append("часы не указаны")
        units = 1
    else:
        reasons.append(f"{job.hours} ч/нед. при цели {profile.hours_min}–{profile.hours_max} часов")
        if not profile.hours_min <= job.hours <= profile.hours_max:
            units = 0
    if job.calls is not None and job.calls > profile.max_calls:
        reasons.append(f"созвонов больше {profile.max_calls}")
        units = 1 if units else 0
    if profile.prefer_async and job.asynchronous is False:
        reasons.append("нужна синхронная работа")
        units = 1 if units else 0
    return ScorePart("График", profile.weights.schedule, units, ", ".join(reasons))


def format_money(value: Budget) -> str:
    amount = format(Decimal(value.minor) / 100, "f")
    suffix = "/ч" if value.kind == "hourly" else " за проект"
    return f"{amount} {value.currency}{suffix}"


def budget(value: Budget | None, profile: Profile) -> ScorePart:
    weight = profile.weights.budget
    if value is None:
        return ScorePart("Бюджет", weight, 1, "сумма не указана")
    amount = format_money(value)
    target = next((rate for code, rate in profile.hourly.items() if code == value.currency), None)
    if target is None:
        return ScorePart("Бюджет", weight, 1, f"{amount}, нет ориентира в этой валюте")
    hours = 1 if value.kind == "hourly" else value.estimated_hours
    if hours is None:
        return ScorePart("Бюджет", weight, 1, f"{amount}, нет оценки часов")
    if value.kind == "fixed":
        amount += f" за {hours} ч"
    ok = value.minor >= target * 100 * hours
    return ScorePart(
        "Бюджет", weight, 2 if ok else 0, f"{amount}, ориентир {target} {value.currency}/ч"
    )


def freshness(job: Job, now: datetime, weight: int) -> ScorePart:
    if job.published_at is None or job.published_at > now:
        return ScorePart("Свежесть", weight, 1, "дата публикации неизвестна")
    age = now - job.published_at
    if age <= timedelta(days=1):
        return ScorePart("Свежесть", weight, 2, "до суток")
    if age <= timedelta(days=3):
        return ScorePart("Свежесть", weight, 1, "до трёх суток")
    return ScorePart("Свежесть", weight, 0, "старше трёх суток")


def explain_condition(label: str, item: Condition) -> str:
    quotes = " / ".join(dict.fromkeys(e.quote for e in item.evidence))
    reason = f"{label} — {item.status}"
    return f"{reason} («{quotes}»)" if quotes else reason


def assess(
    job: Job, profile: Profile, now: datetime, *, publications: tuple[Job, ...] = ()
) -> Assessment:
    sources = publications or (job,)
    texts = [rules.normalize(f"{item.title}\n{item.text}") for item in sources]
    text = "\n".join(texts)
    task, phrase = rules.find_task(text)
    primary = tuple(term for term in profile.skills if rules.contains(text, term))
    skills = primary + tuple(term for term in profile.secondary if rules.contains(text, term))
    country = rules.combine_conditions(
        [rules.condition(item, rules.COUNTRY, item.country) for item in sources]
    )
    payment = rules.combine_conditions(
        [rules.condition(item, rules.PAYMENT, item.payment) for item in sources]
    )
    routes = tuple(route for item in sources for route in (item.routes or (rules.contact(item),)))
    selected = rules.choose_route(routes)

    blocked = list(
        dict.fromkeys(
            reason
            for item, body in zip(sources, texts, strict=True)
            for reason in rules.exclusions(item, profile, body)
        )
    )
    if not task and not skills:
        blocked.append("Нет совпадения по задаче или стеку")
    unknown = []
    conditions = [("Работа из РФ", country), ("Оплата ИП РФ", payment)]
    for label, item in conditions:
        if item.status == Status.NO:
            blocked.append(explain_condition(label, item))
        elif item.status != Status.YES:
            unknown.append(explain_condition(label, item))
    if selected is None:
        for route in routes:
            issue = route.cost if route.permitted else "путь запрещён источником"
            blocked.append(f"Отклик — {issue} («{route.evidence.quote}»)")
    elif selected.cost == Cost.UNKNOWN:
        unknown.append("Цена отклика неизвестна. Сначала проверь способ связи")

    result = Assessment(
        Outcome.HIDE, country, payment, routes, selected, tuple(blocked), skills, task
    )
    if blocked:
        return result

    weights = profile.weights
    matches = list(skills)
    if phrase and phrase not in map(rules.normalize, skills):
        matches.append(f"«{phrase}»")
    parts = (
        ScorePart(
            "Задача",
            weights.task,
            2 if task or len(primary) >= 2 else 1,
            ", ".join(matches),
        ),
        schedule(job, profile),
        ScorePart(
            "Страна",
            weights.country,
            2 if country.status == Status.YES else 1,
            explain_condition("Работа из РФ", country),
        ),
        ScorePart(
            "Оплата",
            weights.payment,
            2 if payment.status == Status.YES else 1,
            explain_condition("Оплата ИП РФ", payment),
        ),
        budget(job.budget, profile),
        freshness(job, now, weights.freshness),
    )
    threshold = profile.notify_check if unknown else profile.notify_fit
    result = replace(
        result,
        outcome=Outcome.CHECK if unknown else Outcome.FIT,
        reasons=tuple(unknown),
        parts=parts,
    )
    score = result.score
    return replace(result, notify=score is not None and score >= threshold)
