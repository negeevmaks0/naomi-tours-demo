"""Состояние фоновых задач для админки: резервные копии и публикация сайта.

Обе задачи записывают итог в таблицу app_settings («время ISO|статус|подробности»).
Админка показывает проблему, если последняя попытка завершилась ошибкой
или успешного запуска не было дольше суток с запасом.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.config import Settings
from app.database import session_scope
from app.services import app_settings

STALE_AFTER = timedelta(hours=27)  # ежедневная задача + запас на перезагрузку сервера


@dataclass(frozen=True)
class JobState:
    name: str
    ok: bool
    text: str


def parse(raw: str) -> tuple[datetime, str, str] | None:
    parts = raw.split("|", 2)
    if len(parts) < 2:
        return None
    try:
        stamp = datetime.fromisoformat(parts[0])
    except ValueError:
        return None
    if stamp.tzinfo is not None:  # старый формат записи — UTC
        stamp = stamp.astimezone().replace(tzinfo=None)
    return stamp, parts[1], parts[2] if len(parts) > 2 else ""


def _when(stamp: datetime) -> str:
    return stamp.strftime("%d.%m.%Y %H:%M")


def job_state(name: str, raw: str, ok_statuses: tuple[str, ...], now: datetime) -> JobState:
    parsed = parse(raw)
    if parsed is None:
        return JobState(name, False, "ещё не запускалась")
    stamp, status, detail = parsed
    if status not in ok_statuses:
        reason = f": {detail}" if detail else ""
        return JobState(name, False, f"ошибка {_when(stamp)}{reason}")
    if now - stamp > STALE_AFTER:
        return JobState(name, False, f"последний успешный запуск {_when(stamp)} — больше суток назад")
    return JobState(name, True, f"в порядке, {_when(stamp)}")


def system_state(settings: Settings, now: datetime | None = None) -> list[JobState]:
    """Состояние задач, которые настроены в этой установке (на сервере — обе)."""
    now = now or datetime.now()
    with session_scope() as session:
        backup_raw = app_settings.get_value(session, app_settings.BACKUP_STATUS)
        publish_raw = app_settings.get_value(session, app_settings.PUBLISH_STATUS)
    states = []
    if backup_raw or settings.site_repo_dir:  # копии делает отдельный сервис только на сервере
        states.append(job_state("Резервная копия базы", backup_raw, ("ok",), now))
    if settings.site_repo_dir:
        states.append(job_state("Обновление сайта на GitHub Pages", publish_raw, ("published", "nothing"), now))
    return states
