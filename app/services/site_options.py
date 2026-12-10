"""Настройки, которые администратор меняет в админке (раздел «Настройки»), — хранятся в app_settings."""
from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.database import session_scope
from app.services import app_settings

PREFIX = "opt:"

# ключ -> (подпись, значение по умолчанию). Ключи с "ask_"/"auto_"/"notify_" — переключатели "1"/"0".
FIELDS: dict[str, tuple[str, str]] = {
    "organizer_name": ("Имя организатора", ""),
    "organizer_phone": ("Телефон", ""),
    "organizer_email": ("E-mail", ""),
    "organizer_telegram": ("Telegram (без @)", ""),
    "organizer_about": ("Об организаторе (для страницы «О нас»)", ""),
    "payment_info": ("Текст об оплате", ""),
    "ask_phone": ("Спрашивать телефон", "1"),
    "ask_party": ("Спрашивать, сколько человек и детей", "1"),
    "ask_rooms": ("Спрашивать, сколько номеров", "1"),
    "ask_room_type": ("Спрашивать тип номера", "1"),
    "notify_applications": ("Присылать уведомления о новых заявках", "1"),
    "auto_group_publish": ("Новые туры сами появляются в группе (тема и анонс)", "1"),
}
TOGGLES = {key for key in FIELDS if key.startswith(("ask_", "notify_", "auto_"))}
MAX_LEN = {"organizer_about": 1500, "payment_info": 1500}
MULTILINE = {"organizer_about", "payment_info"}


QUESTIONS_KEY = "custom_questions"
MAX_QUESTIONS = 10


def questions(session: Session | None = None) -> list[str]:
    """Дополнительные вопросы анкеты в боте (задаёт организатор в «Настройках»)."""
    if session is None:
        with session_scope() as own:
            return questions(own)
    raw = app_settings.get_value(session, PREFIX + QUESTIONS_KEY)
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(q) for q in items if str(q).strip()]


def add_question(session: Session, text: str) -> None:
    text = " ".join((text or "").split())[:200]
    items = questions(session)
    if text and len(items) < MAX_QUESTIONS:
        app_settings.set_value(session, PREFIX + QUESTIONS_KEY, json.dumps(items + [text], ensure_ascii=False))


def remove_question(session: Session, index: int) -> None:
    items = questions(session)
    if 0 <= index < len(items):
        del items[index]
        app_settings.set_value(session, PREFIX + QUESTIONS_KEY, json.dumps(items, ensure_ascii=False))


def get(session: Session, key: str) -> str:
    raw = app_settings.get_value(session, PREFIX + key, None)
    return FIELDS[key][1] if raw is None else raw


def get_all(session: Session) -> dict[str, str]:
    return {key: get(session, key) for key in FIELDS}


def value(key: str) -> str:
    """Значение настройки без своей сессии БД."""
    with session_scope() as session:
        return get(session, key)


def enabled(key: str) -> bool:
    with session_scope() as session:
        return get(session, key) == "1"


def save(session: Session, form: dict[str, str], keys: list[str]) -> None:
    """Сохраняет перечисленные поля одной формы. Невыбранный переключатель — "0"."""
    for key in keys:
        if key not in FIELDS:
            continue
        if key in TOGGLES:
            value = "1" if form.get(key) in ("1", "on") else "0"
        else:
            value = " ".join((form.get(key) or "").split()) if key not in MULTILINE else (form.get(key) or "").strip()
            value = value[:MAX_LEN.get(key, 200)]
            if key == "organizer_telegram":
                value = value.lstrip("@").removeprefix("https://t.me/")
        app_settings.set_value(session, PREFIX + key, value)


@dataclass
class Organizer:
    name: str
    phone: str
    email: str
    telegram: str
    about: str

    def __bool__(self) -> bool:
        return bool(self.name or self.phone or self.email or self.telegram)

    @property
    def contact(self) -> str:
        return " · ".join(part for part in (self.phone, self.email, f"@{self.telegram}" if self.telegram else "") if part)


def organizer(fallback_name: str = "", fallback_contact: str = "") -> Organizer:
    """Контакты для сайта: из «Настроек», иначе — из .env (ORGANIZER_NAME / ORGANIZER_CONTACT)."""
    with session_scope() as session:
        values = get_all(session)
    org = Organizer(values["organizer_name"], values["organizer_phone"], values["organizer_email"],
                    values["organizer_telegram"], values["organizer_about"])
    if not org:
        org = Organizer(fallback_name, fallback_contact, "", "", values["organizer_about"])
    return org
