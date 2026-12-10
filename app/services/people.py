"""Раздел «Люди»: заявки, сгруппированные по человеку (Telegram ID, а без него — по имени)."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from app.models import Application, Tour
from app.models.application import STATUS_APPROVED


def key_of(application: Application) -> str:
    if application.telegram_user_id:
        return f"tg{application.telegram_user_id}"
    return "n-" + "-".join(application.name.lower().split())


def group(applications: Iterable[Application]) -> dict[str, list[Application]]:
    groups: dict[str, list[Application]] = {}
    for application in applications:
        groups.setdefault(key_of(application), []).append(application)
    return groups


@dataclass
class Person:
    key: str
    name: str
    username: str | None
    telegram_id: int | None
    phone: str | None
    rows: list[tuple[Application, Tour]] = field(default_factory=list)
    email: str = ""
    city: str = ""
    notes: str = ""

    @property
    def paid(self) -> int:
        return sum(1 for a, _ in self.rows if a.paid)

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def approved(self) -> int:
        return sum(1 for a, _ in self.rows if a.status == STATUS_APPROVED)

    @property
    def last(self) -> tuple[Application, Tour]:
        return self.rows[0]


def summarize(rows: list[tuple[Application, Tour]], cards: dict | None = None) -> list[Person]:
    """rows — (заявка, тур), новые первыми. Данные человека берутся из самой свежей заявки."""
    people: dict[str, Person] = {}
    for application, tour in rows:
        key = key_of(application)
        person = people.get(key)
        if person is None:
            person = people[key] = Person(key, application.name, application.telegram_username,
                                          application.telegram_user_id, application.phone)
        person.phone = person.phone or application.phone
        person.username = person.username or application.telegram_username
        person.rows.append((application, tour))
    for key, card in (cards or {}).items():  # то, что организатор дописал сам, важнее данных заявок
        person = people.get(key)
        if person is None:
            continue
        person.name = card.name or person.name
        person.phone = card.phone or person.phone
        person.email, person.city, person.notes = card.email, card.city, card.notes
    return list(people.values())
