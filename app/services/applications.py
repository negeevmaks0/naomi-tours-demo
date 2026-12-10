"""Валидация и сохранение демонстрационных заявок."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Application, Tour
from app.models.application import STATUS_APPROVED, STATUS_NEW

NAME_MIN_LEN = 2
NAME_MAX_LEN = 100
COMMENT_MAX_LEN = 500


class ApplicationValidationError(ValueError):
    pass


def normalize_name(raw: str | None) -> str:
    name = " ".join((raw or "").split())
    if len(name) < NAME_MIN_LEN:
        raise ApplicationValidationError(f"Имя должно содержать минимум {NAME_MIN_LEN} символа.")
    if len(name) > NAME_MAX_LEN:
        raise ApplicationValidationError(f"Имя слишком длинное (максимум {NAME_MAX_LEN} символов).")
    if not any(ch.isalpha() for ch in name):
        raise ApplicationValidationError("Имя должно содержать буквы.")
    return name


def normalize_comment(raw: str | None) -> str:
    comment = (raw or "").strip()
    if len(comment) > COMMENT_MAX_LEN:
        raise ApplicationValidationError(
            f"Комментарий слишком длинный (максимум {COMMENT_MAX_LEN} символов)."
        )
    return comment


PHONE_MIN_DIGITS = 6
PHONE_MAX_DIGITS = 15


def normalize_phone(raw: str | None) -> str:
    """Телефон для связи: +, цифры, пробелы, скобки и дефисы; 6–15 цифр. Пустая строка — не указан."""
    phone = " ".join((raw or "").split())
    if not phone:
        return ""
    digits = sum(ch.isdigit() for ch in phone)
    if any(not (ch.isdigit() or ch in "+ ()-") for ch in phone) or not PHONE_MIN_DIGITS <= digits <= PHONE_MAX_DIGITS:
        raise ApplicationValidationError("Не похоже на номер телефона. Пример: +49 151 2345678.")
    return phone


def create_application(
    session: Session,
    tour: Tour,
    name: str,
    comment: str = "",
    telegram_user_id: int | None = None,
    telegram_username: str | None = None,
    phone: str = "",
    people: int | None = None,
    children: int | None = None,
    rooms: int | None = None,
    room_type: str = "",
) -> Application:
    application = Application(
        tour_id=tour.id,
        name=normalize_name(name),
        comment=normalize_comment(comment),
        telegram_user_id=telegram_user_id,
        telegram_username=telegram_username or None,
        phone=normalize_phone(phone) or None,
        people=people,
        children=children,
        rooms=rooms,
        room_type=room_type or "",
    )
    session.add(application)
    session.flush()
    return application


def find_active_application(session: Session, telegram_user_id: int | None, tour_id: int) -> Application | None:
    """Заявка этого человека на этот тур, которая ждёт решения или уже одобрена (защита от дублей)."""
    if telegram_user_id is None:
        return None
    return session.scalar(
        select(Application)
        .where(Application.telegram_user_id == telegram_user_id, Application.tour_id == tour_id,
               Application.status.in_((STATUS_NEW, STATUS_APPROVED)))
        .order_by(Application.id)
    )
