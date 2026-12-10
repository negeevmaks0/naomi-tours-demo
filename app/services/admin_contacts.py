"""Кому бот пишет о новых заявках: администраторы, привязавшие свой Telegram в «Настройках».

Привязка: в админке показан код; администратор открывает бота по кнопке (или пишет /admin КОД),
бот запоминает его Telegram ID. Код одноразовый — после привязки выдаётся новый, поэтому
пересланная кем-то старая ссылка не подключит постороннего.
"""
from __future__ import annotations

import hmac
import json
import secrets

from sqlalchemy.orm import Session

from app.services import app_settings

LINK_CODE = "admin_link_code"
RECIPIENTS = "admin_notify_recipients"
ADMIN_URL = "admin_public_url"
DEEP_LINK_PREFIX = "admin-"


def link_code(session: Session) -> str:
    code = app_settings.get_value(session, LINK_CODE)
    if not code:
        code = regenerate_code(session)
    return code


def regenerate_code(session: Session) -> str:
    code = secrets.token_hex(5)
    app_settings.set_value(session, LINK_CODE, code)
    return code


def recipients(session: Session) -> list[dict]:
    raw = app_settings.get_value(session, RECIPIENTS)
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), int)]


def _save(session: Session, items: list[dict]) -> None:
    app_settings.set_value(session, RECIPIENTS, json.dumps(items, ensure_ascii=False))


def link(session: Session, code: str, user_id: int, name: str, username: str | None) -> bool:
    """Привязывает администратора по коду. False — код неверный или устарел."""
    expected = app_settings.get_value(session, LINK_CODE)
    if not expected or not hmac.compare_digest(code.strip().lower(), expected):
        return False
    items = [item for item in recipients(session) if item["id"] != user_id]
    items.append({"id": user_id, "name": name[:64], "username": (username or "")[:64]})
    _save(session, items)
    regenerate_code(session)
    return True


def unlink(session: Session, user_id: int) -> None:
    _save(session, [item for item in recipients(session) if item["id"] != user_id])


def remember_admin_url(session: Session, url: str) -> None:
    if url and url != app_settings.get_value(session, ADMIN_URL):
        app_settings.set_value(session, ADMIN_URL, url)


def admin_url(session: Session) -> str:
    return app_settings.get_value(session, ADMIN_URL)
