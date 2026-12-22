from html import escape

from .matching import format_money
from .models import Assessment, Cost, Job, Outcome, Status
from .profile import Profile

# Для каждого типа задачи указываем первый шаг на языках объявления.
STEPS = {
    "etl": (
        "Сначала замерю время каждого этапа загрузки.",
        "I would start by timing each stage of the import.",
    ),
    "sql": (
        "Сначала изучу план медленного запроса.",
        "I would start by reviewing the slow query plan.",
    ),
    "api": (
        "Сначала сверю контракт API с примерами запросов.",
        "I would first compare the API contract with sample requests.",
    ),
    "queue": (
        "Сначала проверю задержки обработки и повторные попытки.",
        "I would first check processing delays and retries.",
    ),
    "automation": (
        "Начну с разбора одного ручного запуска.",
        "I would first walk through one manual run.",
    ),
    None: (
        "Для начала воспроизведу текущий сценарий на тестовых данных.",
        "I would start by reproducing the current workflow with test data.",
    ),
}


def draft(job: Job, result: Assessment, profile: Profile) -> str:
    if result.outcome != Outcome.FIT:
        raise ValueError("Для этого заказа черновик недоступен")
    ru = job.language == "ru"
    text = [
        f"Здравствуйте! Меня заинтересовала задача «{job.title}»."
        if ru
        else f"Hi! I’m interested in your project “{job.title}”."
    ]
    text.append(STEPS[result.task][0 if ru else 1])
    skills = {term.casefold() for term in result.skills}
    for fact in profile.facts:
        if fact.language == job.language and fact.skill.casefold() in skills:
            text.append(fact.text)
            break
    text.append(
        "Какой результат вы считаете успешным?"
        if ru
        else "What would a successful outcome look like for you?"
    )
    return " ".join(text)


def clarification(job: Job, result: Assessment) -> str:
    if result.outcome != Outcome.CHECK:
        raise ValueError("Уточнение недоступно")
    if result.selected is None or result.selected.cost == Cost.UNKNOWN:
        return "Сначала проверь, можно ли связаться с заказчиком бесплатно."
    ru = job.language == "ru"
    questions = []
    if result.country.status != Status.YES:
        questions.append(
            "Вы работаете с подрядчиками из России?"
            if ru
            else "Can you work with a contractor based in Russia?"
        )
    if result.payment.status != Status.YES:
        questions.append(
            "Возможны ли договор и оплата по счёту российского ИП?"
            if ru
            else "Can you contract with and pay a Russian individual entrepreneur by invoice?"
        )
    return " ".join(questions)


def card(
    job: Job,
    result: Assessment,
    details: bool = False,
    links: tuple[tuple[str, str], ...] = (),
) -> str:
    sources = list(dict.fromkeys(name for name, _ in links))
    demo = all(name in ("A", "B") for name in sources) and not job.application_url
    lines = ["Вымышленный заказ · " + job.title] if demo else [job.title]
    if job.company:
        lines.append(job.company)
    if result.outcome == Outcome.HIDE:
        return "\n".join([*lines, "Скрыть · без рейтинга", *result.reasons])
    heading = f"{result.outcome} · {result.score}/100"
    if demo:
        lines.append(heading)
    else:
        label = " · ".join(sources) or "Himalayas"
        lines.insert(0, f"{label} · {heading}")
    terms = [result.parts[0].reason]
    if job.hours is not None:
        terms.append(f"{job.hours} ч/нед.")
    if job.budget:
        terms.append(("от " if job.application_url else "") + format_money(job.budget))
    lines.append(" · ".join(terms))
    lines.extend(result.reasons)
    if demo:
        lines.append("Другие примеры — /demo · Как пользоваться — /help")
    elif job.published_at is None:
        lines.append("Дата публикации неизвестна")
    if details:
        lines.append(
            "\nПочему подходит" if result.outcome == Outcome.FIT else "\nПочему такой балл"
        )
        for part in result.parts:
            lines.append(f"{part.name} {part.points_twice / 2:g}/{part.weight} — {part.reason}")
        for route in result.routes:
            label = "Отклик" if route == result.selected else "Другой путь"
            sources = [name for name, url in links if url == route.evidence.url]
            if sources:
                label += " · " + ", ".join(sources)
            restriction = "" if route.permitted else ", запрещён источником"
            lines.append(f"{label} — {route.cost}{restriction} («{route.evidence.quote}»)")
        if not result.notify:
            lines.append("Балл ниже порога уведомлений")
    return "\n".join(lines)


def action_text(job: Job, result: Assessment, profile: Profile) -> str:
    if result.outcome == Outcome.CHECK:
        text = clarification(job, result)
        if result.selected is None or result.selected.cost == Cost.UNKNOWN:
            return text
        label = "Уточнение"
    else:
        text = draft(job, result, profile)
        label = "Черновик"
    return f"{label} · ничего не отправлено\n<pre>{escape(text)}</pre>"
