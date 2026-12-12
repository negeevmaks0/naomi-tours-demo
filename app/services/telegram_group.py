"""Действия в демо-группе Telegram: темы туров, анонсы и личные приглашения.

Вызываются из админки (веб-процесс) через Bot API. Бот должен быть администратором группы
с правами «Управление темами» и «Пригласительные ссылки».
"""
from __future__ import annotations

import logging
import re
from html import escape

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import STATIC_DIR, Settings
from app.models import Application, Tour
from app.services.tours import build_start_link, format_date_range

logger = logging.getLogger(__name__)

TOPIC_NAME_LIMIT = 128
CAPTION_LIMIT = 1024


def make_bot(settings: Settings) -> Bot:
    return Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


_TITLE_BREAK = re.compile(r"\s*[:—–(,.!?;]\s*|\s+-\s+")
SHORT_TITLE_MAX = 32


def short_title(title: str) -> str:
    """Основная часть названия: до первого знака препинания («Хорватия: 8 дней…» → «Хорватия»).

    Если первая часть — одно служебное слово («Авиа — Южная Испания»), берётся следующая.
    """
    parts = [part for part in _TITLE_BREAK.split(title.strip()) if part]
    if not parts:
        return title.strip()[:SHORT_TITLE_MAX]
    short = parts[0]
    if len(short) < 6 and len(parts) > 1:
        short = parts[1]
    if len(short) > SHORT_TITLE_MAX:
        short = short[: SHORT_TITLE_MAX - 1].rstrip() + "…"
    return short


def short_dates(start, end) -> str:
    """13.12 · 15–18.01 · 27.06–06.07 — без года: темы и так относятся к ближайшим поездкам."""
    if start == end:
        return f"{start:%d.%m}"
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day:02d}–{end:%d.%m}"
    return f"{start:%d.%m}–{end:%d.%m}"


def topic_name(tour: Tour) -> str:
    name = f"{short_title(tour.title)} · {short_dates(tour.start_date, tour.end_date)}"
    return name if len(name) <= TOPIC_NAME_LIMIT else name[: TOPIC_NAME_LIMIT - 1] + "…"


def topic_link(chat_id: int, topic_id: int | None) -> str | None:
    """Ссылка на тему супергруппы: https://t.me/c/<id без -100>/<тема>."""
    raw = str(chat_id)
    if topic_id is None or not raw.startswith("-100"):
        return None
    return f"https://t.me/c/{raw[4:]}/{topic_id}"


async def create_tour_topic(bot: Bot, chat_id: int, tour: Tour) -> int:
    topic = await bot.create_forum_topic(chat_id, name=topic_name(tour))
    return topic.message_thread_id


def announcement_text(tour: Tour) -> str:
    dates = format_date_range(tour.start_date, tour.end_date)
    if tour.dates_are_demo:
        dates += " (условные даты)"
    lines = ["🆕 <b>Новый тур</b>", "", f"<b>{escape(tour.title)}</b>"]
    if tour.subtitle:
        lines.append(escape(tour.subtitle))
    lines.extend(["", f"📅 {escape(dates)}"])
    if tour.price_label:
        lines.append(f"💶 {escape(tour.price_label)}")
    if tour.summary:
        lines.extend(["", escape(tour.summary)])
    return "\n".join(lines)


async def announce_tour(bot: Bot, chat_id: int, tour: Tour, settings: Settings) -> int:
    """Пост в общую тему группы с фото (если есть) и кнопкой «Оставить заявку»."""
    link = build_start_link(settings.bot_username, tour.tour_code)
    markup = None
    if link:
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📝 Оставить заявку", url=link)]])
    text = announcement_text(tour)
    photo = STATIC_DIR / tour.image if tour.image else None
    if photo is not None and photo.is_file() and len(text) <= CAPTION_LIMIT:
        message = await bot.send_photo(chat_id, FSInputFile(photo), caption=text, reply_markup=markup)
    else:
        message = await bot.send_message(chat_id, text, reply_markup=markup)
    return message.message_id


def invite_text(tour: Tour, payment_info: str | None = None) -> str:
    """Приглашение после одобрения; текст об оплате — из «Настроек», если организатор его задал."""
    from app.services import site_options
    dates = format_date_range(tour.start_date, tour.end_date)
    payment_info = site_options.value("payment_info") if payment_info is None else payment_info
    text = (
        f"🎉 <b>Ваша заявка одобрена</b>\n\n"
        f"🧳 {escape(tour.title)}\n📅 {escape(dates)}\n\n"
        "Вступайте в группу участников: там общение и новости по поездке. "
        "Ссылка личная — после нажатия бот впустит вас автоматически."
    )
    if payment_info:
        text += f"\n\n💳 <b>Оплата</b>\n{escape(payment_info)}"
    return text


async def create_invite_link(bot: Bot, chat_id: int, application: Application) -> str:
    """Личная ссылка «с одобрением»: бот впустит только человека с одобренной заявкой."""
    invite = await bot.create_chat_invite_link(
        chat_id, name=f"Заявка №{application.id}"[:32], creates_join_request=True,
    )
    return invite.invite_link


async def deliver_invite(bot: Bot, application: Application, tour: Tour, link: str) -> None:
    """Присылает автору заявки уже созданную ссылку. InviteError — понятная причина неудачи."""
    if not application.telegram_user_id:
        raise InviteError("У заявки нет Telegram ID — некому отправить приглашение.")
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👥 Вступить в группу",
                                                                         url=link)]])
    try:
        await bot.send_message(application.telegram_user_id, invite_text(tour), reply_markup=markup)
    except TelegramForbiddenError as exc:
        raise InviteError("Человек заблокировал бота — приглашение не доставлено.", link) from exc


async def send_invite(bot: Bot, chat_id: int, application: Application, tour: Tour) -> str:
    """Создаёт ссылку и присылает её автору заявки. Возвращает ссылку."""
    if not application.telegram_user_id:
        raise InviteError("У заявки нет Telegram ID — некому отправить приглашение.")
    link = await create_invite_link(bot, chat_id, application)
    await deliver_invite(bot, application, tour, link)
    return link


_MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}


async def is_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    """Состоит ли человек в группе сейчас (в том числе вступивший без запроса — например, владелец)."""
    member = await bot.get_chat_member(chat_id, user_id)
    return str(getattr(member.status, "value", member.status)) in _MEMBER_STATUSES and getattr(member, "is_member", True)


FILL_PREFIX = "fill:"
_FIELD_NAMES = {"phone": "телефон", "people": "сколько человек", "rooms": "сколько номеров",
                "room_type": "какой номер нужен"}


def missing_fields(application: Application) -> list[str]:
    """Чего не хватает в заявке (phone, people, rooms, room_type) — для кнопки «Запросить недостающее»."""
    return [name for name in ("phone", "people", "rooms", "room_type") if not getattr(application, name)]


async def request_missing_info(bot: Bot, application: Application, tour: Tour) -> None:
    missing = ", ".join(_FIELD_NAMES[name] for name in missing_fields(application))
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="✏️ Дополнить заявку", callback_data=f"{FILL_PREFIX}{application.id}")]])
    await bot.send_message(
        application.telegram_user_id,
        f"Организатор просит дополнить вашу заявку №{application.id} на тур «{escape(tour.title)}»: {missing}.",
        reply_markup=markup)


async def rename_tour_topic(bot: Bot, chat_id: int, tour: Tour) -> None:
    """После смены названия или дат тура тема в группе получает новое название."""
    await bot.edit_forum_topic(chat_id, tour.forum_topic_id, name=topic_name(tour))


async def send_rejection(bot: Bot, application: Application, tour: Tour) -> None:
    if not application.telegram_user_id:
        return
    text = (f"Организатор не смог подтвердить вашу заявку на тур «{escape(tour.title)}». "
            "Посмотрите другие поездки в каталоге.")
    try:
        await bot.send_message(application.telegram_user_id, text)
    except TelegramAPIError as exc:
        logger.warning("Rejection message for application %s failed: %s", application.id,
                       exc.__class__.__name__)


class InviteError(Exception):
    """Понятная владельцу причина, по которой приглашение не отправлено.

    link — ссылка, если её успели создать (чтобы отправить повторно, а не плодить новые).
    """

    def __init__(self, message: str, link: str | None = None):
        super().__init__(message)
        self.link = link
