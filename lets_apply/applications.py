"""Manual deal transitions. Listing prices and Telegram are independent of this state."""

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

MSK = ZoneInfo("Europe/Moscow")


class Action(StrEnum):
    ASK = "Уточнил"
    ASK_REPLY = "Ответили на уточнение"
    APPLY = "Откликнулся"
    REPLY = "Ответили"
    AGREE = "Договорились"
    WORK = "В работе"
    WAIT = "Жду оплату"
    PAID = "Оплачено"
    REJECT = "Отказ"
    WITHDRAWN = "Сняли заказ"
    DECLINE = "Сам отказался"
    NOTE = "Заметка"
    CHANNEL = "Канал связи"
    EXPECTED = "Исправить сумму договора"
    DUE = "Исправить срок оплаты"
    RECEIVED = "Исправить платёж"
    SUGGEST = "Напомнить"
    PLAN = "Следующее действие"
    MOVE = "Напомнить позже"
    DONE = "Шаг выполнен"
    CANCEL = "Отменить напоминание"
    UNDO = "Отменить последнее изменение"


UNPAID = (Action.REJECT, Action.WITHDRAWN, Action.DECLINE)
NEXT = {
    None: (Action.ASK, Action.APPLY),
    Action.ASK: (Action.ASK_REPLY, Action.APPLY),
    Action.ASK_REPLY: (Action.APPLY,),
    Action.APPLY: (Action.REPLY,),
    Action.REPLY: (Action.AGREE,),
    Action.AGREE: (Action.WORK,),
    Action.WORK: (Action.WAIT,),
    Action.WAIT: (Action.PAID,),
}
PAYMENT = (Action.PAID, Action.RECEIVED)
INPUT = (
    Action.AGREE,
    Action.EXPECTED,
    Action.WAIT,
    Action.DUE,
    *PAYMENT,
    Action.NOTE,
    Action.CHANNEL,
    Action.PLAN,
    Action.MOVE,
)


class Step(BaseModel, frozen=True):
    # The revision on which the owner scheduled this step is globally unique.
    key: int
    title: str
    due: int
    payment: bool = False


def suggested(stage: Action | None, due: date | None, created: int, key: int) -> Step | None:
    if stage == Action.WAIT and due:
        day, title = due, "Проверить оплату"
    elif stage in (Action.ASK, Action.APPLY):
        day = datetime.fromtimestamp(created, MSK).date() + timedelta(days=2)
        title = "Проверить ответ"
    else:
        return None
    stamp = datetime.combine(day, time(10), MSK).timestamp()
    return Step(key=key, title=title, due=int(stamp), payment=stage == Action.WAIT)


def parse_step(value: str, now: datetime, key: int, moving: Step | None) -> Step:
    parts = value.strip().split(maxsplit=2)
    if len(parts) != (2 if moving else 3) or not re.fullmatch(
        r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{2}:[0-9]{2}", " ".join(parts[:2])
    ):
        raise ValueError("Проверь формат ответа.")
    try:
        stamp = datetime.strptime(" ".join(parts[:2]), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
    except ValueError:
        raise ValueError("Проверь дату и время.") from None
    if stamp <= now:
        raise ValueError("Укажи будущее время по Москве.")
    title = moving.title if moving else parts[2]
    if len(title) > 160:
        raise ValueError("Сократи действие до 160 символов.")
    return Step(key=key, title=title, due=int(stamp.timestamp()))


class Deal(BaseModel, frozen=True):
    stage: Action | None = None
    channel: str = ""
    note: str = ""
    currency: Literal["USD", "RUB"] | None = None
    expected: int | None = None
    due: date | None = None
    received: int | None = None
    paid_on: date | None = None
    step: Step | None = None

    @property
    def closed(self) -> bool:
        return self.stage in (*UNPAID, Action.PAID)

    def actions(self) -> tuple[Action, ...]:
        if not self.stage:
            return NEXT[None]
        actions = list(NEXT.get(self.stage, ()))
        if not self.closed:
            actions.append(Action.PLAN)
            if self.step:
                actions.extend((Action.MOVE, Action.DONE, Action.CANCEL))
            elif self.stage in (Action.ASK, Action.APPLY, Action.WAIT):
                actions.append(Action.SUGGEST)
            actions.extend(UNPAID)
        actions.extend((Action.NOTE, Action.CHANNEL))
        if self.expected:
            actions.append(Action.EXPECTED)
        if self.due:
            actions.append(Action.DUE)
        if self.received:
            actions.append(Action.RECEIVED)
        actions.append(Action.UNDO)
        return tuple(actions)

    def change(
        self,
        action: Action,
        today: date,
        value: str = "",
        amount: int | None = None,
        *,
        step: Step | None = None,
    ) -> "Deal":
        if action not in self.actions() or action == Action.UNDO:
            raise ValueError("Недоступный переход")
        value = value.strip()
        if action in (Action.PLAN, Action.MOVE, Action.SUGGEST):
            if not step:
                raise ValueError("Нужно следующее действие.")
            return self.model_copy(update={"step": step})
        if action in (Action.DONE, Action.CANCEL):
            return self.model_copy(update={"step": None})
        if action in (Action.NOTE, Action.CHANNEL):
            limit = 500 if action == Action.NOTE else 60
            if not 1 <= len(value) <= limit:
                raise ValueError(f"Введи от 1 до {limit} символов.")
            return self.model_copy(update={action.name.lower(): value})
        if action in (Action.AGREE, Action.EXPECTED):
            expected, currency = money(value, self.currency if self.received else None)
            return self.model_copy(
                update={
                    "stage": self.stage if action == Action.EXPECTED else action,
                    "step": self.step if action == Action.EXPECTED else None,
                    "expected": expected,
                    "currency": currency,
                }
            )
        if action in (Action.WAIT, Action.DUE):
            return self.model_copy(
                update={
                    "stage": self.stage if action == Action.DUE else action,
                    "step": self.step if action == Action.DUE else None,
                    "due": parse_day(value),
                }
            )
        if action in PAYMENT:
            paid_on = parse_day(value)
            if paid_on > today:
                raise ValueError("Дата получения не может быть в будущем.")
            if not amount or amount < 0:
                raise ValueError("Укажи полученную сумму.")
            return self.model_copy(
                update={"stage": Action.PAID, "paid_on": paid_on, "received": amount, "step": None}
            )
        return self.model_copy(update={"stage": action, "step": None})


def money(value: str, currency: str | None = None) -> tuple[int, str]:
    match = re.fullmatch(
        r"([0-9]{1,14}(?:[.,][0-9]{1,2})?)(?:\s+(USD|RUB))?", value.strip().upper()
    )
    if not match or not (unit := match[2] or currency):
        raise ValueError("Укажи сумму и валюту, например 450,50 USD или 42000 RUB.")
    if currency and unit != currency:
        raise ValueError(f"Валюта сделки — {currency}.")
    minor = int(Decimal(match[1].replace(",", ".")) * 100)
    if minor <= 0:
        raise ValueError("Сумма должна быть больше нуля.")
    return minor, unit


def parse_day(value: str) -> date:
    if re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
        day, month, year = value.split(".")
        try:
            return date(int(year), int(month), int(day))
        except ValueError:
            pass
    raise ValueError("Проверь дату. Нужен формат ДД.ММ.ГГГГ.")
