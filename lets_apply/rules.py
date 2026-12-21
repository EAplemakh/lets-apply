"""Правила для текста объявления. Структурированные данные задаются в Job."""

import re
import unicodedata

from .models import Condition, Cost, Job, Route, Status
from .profile import Profile, Search


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return re.sub(r"[‐‑–—]", "-", text)


def contains(text: str, term: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(normalize(term))}(?!\w)", text))


TASKS = {
    "etl": r"\betl\b|data (?:migration|import)|перенос\w* данн|миграци\w* данн|загрузк\w* данн",
    "sql": (
        r"slow (?:sql|queries|query)|sql tuning|query optimiz\w*|"
        r"медленн\w* (?:sql|запрос\w*)|оптимизац\w* запрос\w*"
    ),
    "api": r"(?:fix|extend|build|integrate) (?:an? |the )?api|(?:доработ|интеграц|разработ)\w* api",
    "queue": r"(?:stuck|slow|fix|broken) (?:the )?queue|(?:завис|почин|ремонт)\w* очеред",
    "automation": r"\bautomat(?:e|ion|ing)\b|автоматиз",
}


def find_task(text: str) -> tuple[str | None, str]:
    for name, pattern in TASKS.items():
        if match := re.search(pattern, text):
            return name, match[0]
    return None, ""


def search_type(text: str) -> Search | None:
    if re.search(r"one[- ](?:off|time)|разов\w*|fixed[- ]price", text):
        return "one_off"
    if re.search(r"startup|стартап", text):
        return "startup"
    if re.search(r"part[- ]time|подработк|частичн\w* занятост", text):
        return "part_time"
    return None


EXCLUSIONS = {
    "Резюме": (
        r"(?<!\w)#(?:cv|resume|резюме)\b|(?:^|\n)резюме\b|\b(?:ищу работу|looking for work)\b"
    ),
    "Реклама курса": r"запис\w* на курс|онлайн[- ]курс|enroll in (?:our |a )?course|buy our course",
    "Нет денежной оплаты": (
        r"\bunpaid\b|no (?:cash|pay)\b|equity[- ]only|only equity|без оплаты|"
        r"неоплачива\w*|(?:только|лишь) (?:за )?дол[яюе]|оплата долей\b|"
        r"только за процент|без денежной оплаты|volunteer only"
    ),
    "Обязательный полный день": r"\bfull[- ]?time\b|полный (?:рабочий )?день|полная занятость",
    "Дежурства": r"\bon[- ]call\b|дежурств\w*",
    "Переезд": r"\brelocation\b|переезд\w*|релокаци\w*|must relocate",
    "Только офис": r"on[- ]?site only|office only|только (?:в |из )?офис\w*|без удаленки",
}

EXCEPTIONS = (
    r"(?:no|without|not|без|нет|не нужны|не требуется)\s+(?:mandatory |обязательных )?"
    r"(?:on[- ]call|relocation|дежурств\w*|переезда?|релокации|full[- ]time|unpaid)|"
    r"(?:on[- ]call|relocation|full[- ]time|дежурств\w*|переезд|релокация) "
    r"(?:(?:is |are )?(?:optional|not required)|не (?:нуж\w*|обязател\w*|требу\w*))|"
    r"(?:full[- ]time|part[- ]time)\s*(?:or|/|или)\s*(?:full[- ]time|part[- ]time)|"
    r"полн\w*(?: (?:день|занятость))? или частичн\w*(?: занятость)?|"
    r"не только долей|not equity[- ]only"
)


def exclusions(job: Job, profile: Profile, text: str) -> list[str]:
    cleaned = re.sub(EXCEPTIONS, " ", text)
    reasons = []
    for label, pattern in EXCLUSIONS.items():
        if match := re.search(pattern, cleaned):
            reasons.append(f"{label} — «{match[0].strip()}»")

    searchable = normalize(
        " ".join(
            [job.company, text, job.url]
            + [f"{r.evidence.url} {r.evidence.quote}" for r in job.routes]
        )
    )
    blocked = any(contains(searchable, term) for term in profile.blocked_aliases)
    for domain in profile.blocked_domains:
        host = re.escape(normalize(domain).strip("."))
        if re.search(rf"(?<![\w-]){host}(?![\w-]|\.\w)", searchable):
            blocked = True
    if blocked:
        reasons.append("Совпадение с приватным стоп-листом")
    if job.budget is not None and job.budget.minor == 0:
        reasons.append("Нет денежной оплаты — нулевой бюджет")
    if job.language not in profile.languages:
        reasons.append("Язык вне профиля")
    if (kind := job.search or search_type(text)) and kind not in profile.searches:
        reasons.append("Направление поиска выключено")
    return reasons


COUNTRY = {
    Status.NO: (
        r"\b(?:eu|uk|us|usa)[- ]only\b|(?:exclude[sd]?|except|outside|no|excluding) "
        r"(?:candidates (?:in|from) )?russia\b|not available in russia|"
        r"not (?:hiring|remote) (?:in|from) russia|russia (?:is )?not (?:allowed|eligible)|"
        r"только (?:из |в )?(?:ес|сша|европ\w*)|кроме (?:рф|россии)|"
        r"из (?:рф|россии) нельзя|не (?:работаем|нанимаем) (?:с |из )?(?:рф|росси\w*)|"
        r"нельзя (?:работать )?из (?:рф|россии)|(?:can't|cannot) work from russia"
    ),
    Status.YES: (
        r"(?:can work|work remotely|remote|hiring|open to contractors) (?:in|from) russia\b|"
        r"russia (?:is )?(?:allowed|welcome|eligible|supported)|including russia\b|"
        r"(?:можно|разрешен\w*|работать|удаленно|нанимаем) из (?:рф|россии)\b|"
        r"(?:рф|россия) (?:разрешена|подходит)"
    ),
    Status.UNKNOWN: r"worldwide|remote|удален\w*|по всему миру",
}
PAYMENT = {
    Status.NO: (
        r"(?:cannot|can't|do not|don't) (?:pay|contract with) russian "
        r"(?:ie\b|individual entrepreneurs?)|no russian (?:ie\b|individual entrepreneurs?)|"
        r"не (?:платим|работаем) (?:с )?(?:российск\w* )?ип\b"
        r"|оплата ип (?:рф )?невозможна"
    ),
    Status.YES: (
        r"(?:we |can )pay (?:invoices (?:issued )?by )?russian (?:ie\b|individual entrepreneurs?)|"
        r"russian (?:ie|individual entrepreneur) invoices (?:are )?accepted|"
        r"(?:платим|оплачиваем счета) (?:российск\w* ип|ип (?:рф|из россии))|"
        r"оплата (?:российск\w* ип|ип рф) (?:возможна|подтверждена)"
    ),
}


def condition(job: Job, rules: dict[Status, str], fields: tuple[Condition, ...]) -> Condition:
    observations = list(fields)
    for phrase in re.findall(r"[^.!?;\n]+\??", f"{job.title}\n{job.text}"):
        if not phrase.strip() or phrase.endswith("?"):
            continue
        for status, pattern in rules.items():
            if re.search(pattern, normalize(phrase)):
                observations.append(Condition(status, (job.evidence(phrase.strip()),)))
                break
    return combine_conditions(observations)


def combine_conditions(observations: list[Condition]) -> Condition:
    known = [item for item in observations if item.status != Status.UNKNOWN]
    statuses = {item.status for item in known}
    status = Status.CONFLICT if len(statuses) > 1 else next(iter(statuses), Status.UNKNOWN)
    evidence = tuple(e for item in (known or observations) for e in item.evidence)
    return Condition(status, evidence)


COSTS = {
    Cost.ACTIVITY: (
        r"\d+\s*(?:likes?|points?|credits?|лайк\w*|балл\w*|кредит\w*)|"
        r"нужн\w* (?:активность|баллы)|(?:activity|points|credits) required"
    ),
    Cost.PAID: (
        r"\bплатн\w* (?:отклик|контакт)|(?:отклик|контакт) (?:платн\w*|стоит)|"
        r"\bpaid (?:application|contact)|pay to apply|(?<!no )application fee|costs? .+ to apply"
    ),
    Cost.UNKNOWN: (
        r"квот\w*|free quota|free credits|free applications left|"
        r"do not (?:apply|email|contact)|не пишите|не присылайте|не бесплатн\w*|not free"
    ),
    Cost.FORM: (
        r"бесплатн\w* форм\w*|free (?:application )?form|"
        r"apply for free (?:via|using) (?:the )?form"
    ),
    Cost.DIRECT: (
        r"бесплатн\w* (?:прямой )?контакт|"
        r"(?:apply (?:by|via) e-?mail|send (?:your )?(?:cv|resume|application) to|"
        r"пишите|присылайте (?:резюме|отклик) на|email us at|contact us at)"
        r"[:\s]*(?:(?:на|to) )?[\w.+-]+@[\w.-]+\.\w+|пишите @[a-z0-9_]+"
    ),
}


def contact(job: Job) -> Route:
    # Здесь один неразмеченный путь. Для нескольких независимых путей нужны Job.routes.
    text = normalize(job.text)
    for cost, pattern in COSTS.items():
        if match := re.search(pattern, text):
            quote = job.text[match.start() : match.end()]
            if normalize(quote) != match[0]:
                quote = match[0]
            return Route(job.evidence(quote), cost)
    return Route(job.evidence("Нет подтверждения цены отклика"), Cost.UNKNOWN)


def choose_route(routes: tuple[Route, ...]) -> Route | None:
    available = [
        route
        for route in routes
        if route.permitted and (route.cost.free or route.cost == Cost.UNKNOWN)
    ]
    return max(available, key=lambda route: (route.cost.free, route.original), default=None)
