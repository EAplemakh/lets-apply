from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lets_apply.demo import example
from lets_apply.matching import assess
from lets_apply.models import Budget, Condition, Cost, Outcome, Route, Status
from lets_apply.presentation import action_text, card, clarification, draft
from lets_apply.profile import EXAMPLE, Fact, load_profile

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
PROFILE = load_profile(EXAMPLE)
BASE = example("worldwide", NOW)
READY = example("ready", NOW)


def evaluate(**fields):
    return assess(replace(BASE, **fields), PROFILE, NOW)


def test_worldwide_does_not_confirm_access_or_payment():
    result = evaluate()
    assert result.outcome == Outcome.CHECK and result.notify
    assert result.score == 90
    assert result.country.status == result.payment.status == Status.UNKNOWN
    assert result.country.evidence == (BASE.evidence("Worldwide"),)
    assert result.selected.cost == Cost.DIRECT
    assert "projects@example.org" in result.selected.evidence.quote
    assert result.selected.evidence.observed_at == NOW
    assert result.selected.evidence.url == BASE.url
    assert "Russia" in clarification(BASE, result)
    with pytest.raises(ValueError):
        draft(BASE, result, PROFILE)


def test_eu_and_paid_are_both_explained_before_scoring():
    result = evaluate(text="ETL. EU only. Pay to apply.")
    assert result.outcome == Outcome.HIDE and not result.notify
    assert result.score is None and not result.parts
    assert "EU only" in result.reasons[0]
    assert "платный" in result.reasons[1]


@pytest.mark.parametrize(
    "text",
    [
        "#CV Python",
        "Ищу работу",
        "обязательный переезд",
        "Relocation required",
        "full-time only",
        "полный рабочий день",
        "on-call",
        "ночные дежурства",
        "Equity only startup",
        "Оплата только долей",
        "Unpaid internship",
        "без оплаты",
        "Записаться на курс",
        "enroll in our course",
        "Office only",
        "EU only",
        "только из ЕС",
        "Не платим ИП РФ",
        "Can't pay Russian individual entrepreneurs",
        "Платный отклик",
        "Для отклика нужно 25 лайков",
        "25 likes required",
        "credits required",
    ],
)
def test_exclusions(text):
    result = evaluate(text=f"Python ETL. {text}")
    assert result.outcome == Outcome.HIDE
    assert result.reasons and result.score is None


@pytest.mark.parametrize(
    "text",
    [
        "без дежурств",
        "дежурства не нужны",
        "no on-call",
        "without relocation",
        "full-time or part-time",
        "part time / full time",
        "переезд не требуется",
        "contractor",
        "Send your CV to lab@example.org",
    ],
)
def test_alternatives_and_negations(text):
    assert evaluate(text=f"Python ETL. {text}").outcome == Outcome.CHECK


@pytest.mark.parametrize(
    "text",
    [
        "Fix slow queries",
        "Медленный SQL",
        "Доработка API",
        "зависает очередь",
        "Перенос данных",
        "Fix queue",
        "automation",
        "Build an API",
    ],
)
def test_task_without_stack(text):
    result = evaluate(title=text, text="")
    assert result.task and result.outcome == Outcome.CHECK


def test_task_required():
    assert evaluate(title="Product designer", text="Worldwide").outcome == Outcome.HIDE


@pytest.mark.parametrize(
    "text, cost",
    [
        ("Пишите на jobs@example.org", Cost.DIRECT),
        ("Бесплатный прямой контакт", Cost.DIRECT),
        ("Бесплатная форма", Cost.FORM),
        ("Free application form", Cost.FORM),
        ("25 лайков", Cost.ACTIVITY),
        ("Контакт платный", Cost.PAID),
        ("Apply", Cost.UNKNOWN),
        ("Free to read. Apply", Cost.UNKNOWN),
        ("Free quota. Free application form", Cost.UNKNOWN),
        ("Адрес рассылки news@example.org", Cost.UNKNOWN),
    ],
)
def test_contact(text, cost):
    result = evaluate(text=f"ETL. {text}")
    assert result.routes[0].cost == cost


def test_independent_paths_and_source_restrictions():
    paid = Route(BASE.evidence("Платно"), Cost.PAID)
    unknown = Route(BASE.evidence("Apply"), Cost.UNKNOWN)
    free = Route(BASE.evidence("Пишите на jobs@example.org"), Cost.DIRECT)
    original = Route(BASE.evidence("Бесплатная форма"), Cost.FORM, original=True)
    assert evaluate(routes=(paid, unknown)).selected == unknown
    assert evaluate(routes=(paid, replace(original, permitted=False))).outcome == Outcome.HIDE
    result = evaluate(routes=(free, paid, original), text=READY.text)
    assert result.selected == original
    assert len(result.routes) == 3
    assert result.outcome == Outcome.FIT


def test_price_unknown_even_with_maximum_score():
    job = example("unknown", NOW)
    result = assess(job, PROFILE, NOW)
    assert result.outcome == Outcome.CHECK and result.score == 100
    assert "Сначала проверь" in clarification(job, result)


def test_contradiction_retains_both_sources():
    negative = Condition(Status.NO, (BASE.evidence("EU only"),))
    result = evaluate(text=READY.text, country=(negative,))
    assert result.outcome == Outcome.CHECK and result.country.status == Status.CONFLICT
    assert len(result.country.evidence) == 2
    assert result.payment.status == Status.YES
    assert "invoice" not in clarification(READY, result)


def test_stop_list_and_boundaries():
    profile = PROFILE.model_copy(
        update={"blocked_domains": ["example.org"], "blocked_aliases": ["Acme"]}
    )
    job = replace(BASE, url="https://notexample.org", text="Python. Remote.")
    for changed in [
        replace(job, company="Acme Inc"),
        replace(job, url="https://jobs.example.org/a"),
        replace(job, text="Python. Email us at contact@example.org"),
    ]:
        result = assess(changed, profile, NOW)
        assert result.outcome == Outcome.HIDE and "стоп-лист" in result.reasons[0]
    assert assess(replace(job, company="AcmeLabs"), profile, NOW).outcome == Outcome.CHECK


def test_weak_matches_and_configurable_thresholds():
    assert not evaluate(hours=25, budget=None).notify
    assert evaluate(hours=25, budget=None).outcome == Outcome.CHECK
    profile = PROFILE.model_copy(update={"notify_check": 91, "notify_fit": 100})
    assert not assess(BASE, profile, NOW).notify
    assert assess(READY, profile, NOW).notify
    assert not assess(replace(READY, budget=None), profile, NOW).notify


@pytest.mark.parametrize(
    "hours, expected", [(0, 10), (24, 10), (25, 5), (72, 5), (73, 0), (None, 5)]
)
def test_age_uses_publication_only(hours, expected):
    published = None if hours is None else NOW - timedelta(hours=hours)
    result = evaluate(published_at=published, updated_at=NOW)
    assert result.parts[-1].points_twice == 2 * expected


def test_round_once_and_no_invented_rate():
    fixed = Budget(45000, "USD", "fixed")
    result = evaluate(budget=fixed)
    assert result.score == 83
    assert "нет оценки часов" in result.parts[4].reason
    assert "USD/ч" not in card(replace(BASE, budget=fixed), result, details=True)
    assert evaluate(hours=None, budget=fixed).score == 70
    assert evaluate(budget=replace(fixed, estimated_hours=10)).score == 90
    assert evaluate(budget=replace(fixed, estimated_hours=20)).score == 75
    assert evaluate(budget=Budget(200000, "RUB")).score == 90
    assert evaluate(budget=Budget(99999, "EUR")).score == 83
    assert evaluate(budget=None).score == 83


def test_fact_matches_language_and_skill_and_is_escaped():
    facts = [
        Fact(skill="ETL", language="ru", text="Другой язык."),
        Fact(skill="Rust", language="en", text="Other skill."),
        Fact(skill="ETL", language="en", text="Handled <files> & imports."),
        Fact(skill="ETL", language="en", text="Second fact."),
    ]
    profile = PROFILE.model_copy(update={"facts": facts})
    result = assess(READY, profile, NOW)
    html = action_text(READY, result, profile)
    assert "Handled &lt;files&gt; &amp; imports." in html
    assert all(f.text not in html for f in facts)
    assert "Handled" not in draft(READY, result, PROFILE)


def test_ru_clarification_only_for_missing_payment():
    job = replace(BASE, language="ru", text="Python ETL. Можно из РФ. Бесплатная форма.")
    result = assess(job, PROFILE, NOW)
    assert result.country.status == Status.YES and result.payment.status == Status.UNKNOWN
    assert "ИП" in clarification(job, result) and "подрядчиками" not in clarification(job, result)


def test_conditions_require_evidence():
    with pytest.raises(ValueError):
        Condition(Status.YES)
    result = evaluate(text="ETL. Можно из РФ? Платим ИП РФ? Пишите @tester")
    assert result.country.status == result.payment.status == Status.UNKNOWN


@pytest.mark.parametrize("text", ["Startup with equity only", "Unpaid startup", "Не платим ИП РФ"])
def test_unpaid_or_incompatible(text):
    assert evaluate(text=f"Python ETL. {text}").outcome == Outcome.HIDE


def test_zero_budget_excluded():
    assert evaluate(budget=Budget(0, "USD")).outcome == Outcome.HIDE


@pytest.mark.parametrize(
    "text,kind",
    [
        ("One-off task", "one_off"),
        ("part-time", "part_time"),
        ("Оплачиваемый стартап", "startup"),
    ],
)
def test_search_preferences(text, kind):
    job = replace(BASE, text=f"ETL. {text}", search=None)
    assert assess(job, PROFILE, NOW).outcome == Outcome.CHECK
    profile = PROFILE.model_copy(update={"searches": [s for s in PROFILE.searches if s != kind]})
    assert assess(job, profile, NOW).outcome == Outcome.HIDE


def test_schedule_preferences():
    assert evaluate(hours=8, calls=1).parts[1].units == 2
    assert evaluate(hours=12, calls=2).parts[1].units == 1
    assert evaluate(hours=10, asynchronous=False).parts[1].units == 1
    assert evaluate(hours=30).parts[1].units == 0
