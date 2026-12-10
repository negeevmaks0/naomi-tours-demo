"""Правило: тур, который виден на сайте, есть и в демо-группе — со своей темой и анонсом.

Сработает при любом способе появления тура на сайте: сохранение в админке (сразу), загрузка из
seed при обновлении, открытие скрытого тура. Бот проверяет это раз в SYNC_INTERVAL секунд;
заодно отмечает, кто из одобренных уже вступил в группу.

Чтобы тур не получил две темы, когда админка (процесс web) и бот (процесс bot) берутся за него
одновременно, перед публикацией в app_settings ставится метка-захват: первичный ключ гарантирует,
что её поставит только один процесс. Метка снимается после публикации; зависшая (процесс упал)
считается устаревшей через CLAIM_TTL.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.database import session_scope
from app.models import AppSetting, Application, Tour
from app.models.application import STATUS_APPROVED
from app.services import app_settings, site_options, telegram_group
from app.services import tours as tour_service

logger = logging.getLogger(__name__)

SYNC_INTERVAL = 60  # секунд между проверками
FIRST_SYNC_DELAY = 20  # после запуска бота
PAUSE_BETWEEN_TOURS = 3  # не упираться в лимит сообщений Telegram на группу
CLAIM_TTL = timedelta(minutes=2)


def _claim_key(tour_id: int) -> str:
    return f"group_sync_claim:{tour_id}"


def claim(tour_id: int, now: datetime | None = None) -> bool:
    """Захватывает тур для публикации. False — им уже занимается другой процесс."""
    now = now or datetime.now()
    key = _claim_key(tour_id)
    try:
        with session_scope() as session:
            session.add(AppSetting(key=key, value=now.isoformat()))
        return True
    except IntegrityError:
        pass
    with session_scope() as session:  # метка есть: устарела ли она?
        item = session.get(AppSetting, key)
        if item is None:
            return False
        try:
            stale = now - datetime.fromisoformat(item.value) > CLAIM_TTL
        except ValueError:
            stale = True
        if stale:
            item.value = now.isoformat()
        return stale


def release(tour_id: int) -> None:
    with session_scope() as session:
        session.execute(delete(AppSetting).where(AppSetting.key == _claim_key(tour_id)))


def needs_publishing(tour: Tour, today) -> bool:
    return tour.listed and tour.is_public(today) and (tour.forum_topic_id is None
                                                       or tour.announcement_message_id is None)


async def publish_tour(bot: Bot, tour_id: int, settings: Settings) -> bool:
    """Создаёт недостающие тему и анонс для видимого тура. True — опубликовано или делать нечего.

    Частичный успех сохраняется: если тема создана, а анонс не ушёл, при следующей проверке
    будет повторён только анонс.
    """
    if not site_options.enabled("auto_group_publish"):
        return True  # выключено в «Настройках»
    if not claim(tour_id):
        return True  # публикует другой процесс
    with session_scope() as session:  # читаем после захвата: другой процесс мог только что закончить
        group = app_settings.connected_group(session)
        tour = session.get(Tour, tour_id)
    if group is None or tour is None or not needs_publishing(tour, tour_service.current_date()):
        release(tour_id)
        return True
    topic_id, message_id = tour.forum_topic_id, tour.announcement_message_id
    try:
        if topic_id is None and group.is_forum:
            topic_id = await telegram_group.create_tour_topic(bot, group.chat_id, tour)
        if message_id is None:
            message_id = await telegram_group.announce_tour(bot, group.chat_id, tour, settings)
        return True
    except TelegramRetryAfter:
        raise  # лимит Telegram: прервать текущий проход целиком
    except TelegramAPIError as exc:
        logger.warning("Group publishing for %s failed: %s", tour.tour_code, exc.__class__.__name__)
        return False
    finally:
        with session_scope() as session:
            stored = session.get(Tour, tour_id)
            stored.forum_topic_id, stored.announcement_message_id = topic_id, message_id
        release(tour_id)


async def sync_all(bot: Bot, settings: Settings) -> list[str]:
    """Публикует все видимые туры, которых ещё нет в группе. Возвращает их коды."""
    today = tour_service.current_date()
    with session_scope() as session:
        if app_settings.connected_group(session) is None:
            return []
        pending = [(t.id, t.tour_code) for t in session.scalars(select(Tour).order_by(Tour.start_date))
                   if needs_publishing(t, today)]
    published = []
    for index, (tour_id, code) in enumerate(pending):
        if index:
            await asyncio.sleep(PAUSE_BETWEEN_TOURS)
        try:
            if await publish_tour(bot, tour_id, settings):
                published.append(code)
        except TelegramRetryAfter as exc:
            logger.warning("Telegram rate limit, retry in %s s; group sync paused", exc.retry_after)
            break
    if published:
        logger.info("Published to the group: %s", ", ".join(published))
    return published


async def refresh_joined(bot: Bot, limit: int = 30) -> int:
    """Отмечает «вступил» у одобренных заявок, чьи авторы уже в группе. Возвращает число отмеченных.

    Нужна, потому что бот узнаёт о вступлении только из запроса по ссылке; человек, который уже
    был в группе или вошёл иначе, запроса не присылает.
    """
    with session_scope() as session:
        group = app_settings.connected_group(session)
        waiting = [(a.id, a.telegram_user_id) for a in session.scalars(
            select(Application).where(Application.status == STATUS_APPROVED, Application.joined_at.is_(None),
                                      Application.telegram_user_id.is_not(None)).limit(limit))]
    if group is None or not waiting:
        return 0
    joined = []
    for application_id, user_id in waiting:
        try:
            if await telegram_group.is_member(bot, group.chat_id, user_id):
                joined.append(application_id)
        except TelegramAPIError as exc:
            logger.warning("Membership check failed: %s", exc.__class__.__name__)
            break
    if joined:
        with session_scope() as session:
            for application in session.scalars(select(Application).where(Application.id.in_(joined))):
                application.joined_at = datetime.now(timezone.utc)
    return len(joined)


async def sync_loop(bot: Bot, settings: Settings) -> None:
    """Фоновая задача бота: сайт и группа не расходятся, даже если тур появился не через админку."""
    await asyncio.sleep(FIRST_SYNC_DELAY)
    while True:
        try:
            await sync_all(bot, settings)
            await refresh_joined(bot)
        except Exception:  # noqa: BLE001 — сбой одной проверки не должен останавливать бота
            logger.exception("Group sync crashed")
        await asyncio.sleep(SYNC_INTERVAL)
