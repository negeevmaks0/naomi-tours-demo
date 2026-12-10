"""Обработчики Telegram-бота: deep link /start <tour_code> и сбор демо-заявки."""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, F, Router
from sqlalchemy import select
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
)

from app.bot import texts
from app.config import STATIC_DIR, Settings
from app.database import session_scope
from app.models import Application, Tour
from app.models.application import STATUS_APPROVED
from app.services import admin_contacts, app_settings, site_options, telegram_group
from app.services import tours as tour_service
from app.services.applications import (
    ApplicationValidationError,
    create_application,
    find_active_application,
    normalize_comment,
    normalize_name,
    normalize_phone,
)

logger = logging.getLogger(__name__)
router = Router(name="naomi_tours")
# Бот — администратор демо-группы и видит все сообщения в ней: отвечаем только в личных чатах.
router.message.filter(F.chat.type == "private")

APPLY_PREFIX = "apply:"
SKIP_COMMENT = "comment:skip"
CONFIRM = "app:confirm"
CANCEL = "app:cancel"
CAPTION_LIMIT = 1024  # ограничение Telegram на подпись к фото
# Отправка заявки одним человеком — по очереди: двойное нажатие «Отправить» не создаст две заявки.
_user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


PEOPLE_PREFIX = "people:"
CHILDREN_PREFIX = "children:"
ROOMS_PREFIX = "rooms:"
ROOM_TYPE_PREFIX = "rtype:"
SKIP_PHONE_TEXT = "Пропустить"


class ApplicationForm(StatesGroup):
    name = State()
    phone = State()
    people = State()
    children = State()
    rooms = State()
    room_type = State()
    custom = State()
    comment = State()
    confirm = State()


# ---------- клавиатуры ----------

def _site_button(text: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url)


def catalog_keyboard(settings: Settings) -> InlineKeyboardMarkup | None:
    """Кнопка на каталог — только если сайт открывается не только на этом компьютере."""
    if not settings.site_is_public:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[_site_button("🌍 Открыть каталог", settings.catalog_url)]])


def tour_keyboard(tour: Tour, settings: Settings) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📝 Оставить заявку", callback_data=f"{APPLY_PREFIX}{tour.id}")]]
    if settings.site_is_public:
        rows.append([_site_button("🌐 Подробнее на сайте", settings.tour_url(tour.tour_code))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def name_keyboard(user: User | None) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    full_name = (user.full_name or "").strip() if user else ""
    if not full_name:
        return ReplyKeyboardRemove()
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=full_name[:64])]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def phone_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)],
                  [KeyboardButton(text=SKIP_PHONE_TEXT)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def number_keyboard(prefix: str, numbers: range, extra: tuple[str, int] | None = None) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=str(n), callback_data=f"{prefix}{n}") for n in numbers]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    if extra:
        rows.append([InlineKeyboardButton(text=extra[0], callback_data=f"{prefix}{extra[1]}")])
    rows.append([InlineKeyboardButton(text="Отменить", callback_data=CANCEL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def comment_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Пропустить", callback_data=SKIP_COMMENT),
        InlineKeyboardButton(text="Отменить", callback_data=CANCEL),
    ]])


def confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Отправить", callback_data=CONFIRM),
        InlineKeyboardButton(text="❌ Отменить", callback_data=CANCEL),
    ]])


# ---------- вспомогательные функции ----------

def _load_public_tour(tour_id: int) -> tour_service.TourLookup:
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        if tour is None:
            return tour_service.TourLookup(tour_service.LookupStatus.NOT_FOUND)
        if not tour.is_public(tour_service.current_date()):
            return tour_service.TourLookup(tour_service.LookupStatus.UNAVAILABLE, tour)
        return tour_service.TourLookup(tour_service.LookupStatus.OK, tour)


def _lookup_error_text(lookup: tour_service.TourLookup, settings: Settings) -> str:
    if lookup.status is tour_service.LookupStatus.UNAVAILABLE and lookup.tour is not None:
        return texts.tour_unavailable(lookup.tour, settings.site_is_public)
    return texts.tour_not_found(settings.site_is_public)


def tour_photo_path(tour: Tour):
    """Локальное фото тура для карточки в боте; None, если фото нет."""
    if not tour.image:
        return None
    path = STATIC_DIR / tour.image
    return path if path.is_file() else None


async def _drop_buttons(message: Message) -> None:
    """Убирает кнопки с уже отвеченного сообщения, чтобы их нельзя было нажать повторно."""
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError as exc:
        logger.debug("Could not remove buttons: %s", exc.__class__.__name__)


def notification_targets(settings: Settings) -> tuple[list[int], str]:
    """Кому сообщать о заявке: ADMIN_CHAT_ID из .env и администраторы, привязанные в «Настройках»."""
    with session_scope() as session:
        targets = [item["id"] for item in admin_contacts.recipients(session)]
        url = admin_contacts.admin_url(session)
    if settings.admin_chat_id is not None and settings.admin_chat_id not in targets:
        targets.insert(0, settings.admin_chat_id)
    return targets, url


async def notify_admin(bot: Bot, settings: Settings, application: Application, tour: Tour) -> bool:
    """Сообщает администраторам о новой заявке. True — хотя бы одно уведомление доставлено."""
    if not site_options.enabled("notify_applications"):
        return False
    targets, admin_url = notification_targets(settings)
    markup = None
    if admin_url:
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Открыть заявку", url=f"{admin_url}/applications/{application.id}")]])
    delivered = False
    for chat_id in targets:
        try:
            await bot.send_message(chat_id, texts.admin_notification(application, tour), reply_markup=markup)
            delivered = True
        except TelegramAPIError as exc:
            logger.warning("Admin notification for application %s failed: %s",
                           application.id, exc.__class__.__name__)
    return delivered


# ---------- привязка администратора для уведомлений ----------

def _link_admin(code: str, user: User | None) -> bool:
    if user is None:
        return False
    with session_scope() as session:
        return admin_contacts.link(session, code, user.id, user.full_name or "Администратор", user.username)


@router.message(CommandStart(deep_link=True, magic=F.args.startswith(admin_contacts.DEEP_LINK_PREFIX)))
async def start_admin_link(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    code = command.args.removeprefix(admin_contacts.DEEP_LINK_PREFIX)
    await message.answer(texts.ADMIN_LINKED if _link_admin(code, message.from_user) else texts.ADMIN_LINK_FAILED)


@router.message(Command("admin"))
async def admin_command(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    await message.answer(texts.ADMIN_LINKED if _link_admin(command.args or "", message.from_user)
                         else texts.ADMIN_LINK_FAILED)


async def _show_summary(message: Message, state: FSMContext, username: str | None,
                        settings: Settings) -> None:
    data = await state.get_data()
    lookup = _load_public_tour(data["tour_id"])
    if lookup.status is not tour_service.LookupStatus.OK:
        await state.clear()
        await message.answer(texts.session_expired(settings.site_is_public),
                             reply_markup=catalog_keyboard(settings))
        return
    await state.set_state(ApplicationForm.confirm)
    await message.answer(
        texts.summary(lookup.tour, data["name"], data.get("comment", ""), username, data.get("phone", ""),
                      data.get("people"), data.get("children"), data.get("rooms"), data.get("answers"),
                      data.get("room_type", "")),
        reply_markup=confirm_keyboard(),
    )


# ---------- /start ----------

@router.message(CommandStart(deep_link=True))
async def start_with_code(message: Message, command: CommandObject, state: FSMContext,
                          settings: Settings) -> None:
    await state.clear()
    with session_scope() as session:
        lookup = tour_service.find_public_tour(session, command.args or "", tour_service.current_date())
    if lookup.status is not tour_service.LookupStatus.OK:
        await message.answer(_lookup_error_text(lookup, settings), reply_markup=catalog_keyboard(settings))
        return
    tour = lookup.tour
    card = texts.tour_card(tour)
    keyboard = tour_keyboard(tour, settings)
    photo = tour_photo_path(tour)
    if photo is not None and len(card) <= CAPTION_LIMIT:
        await message.answer_photo(FSInputFile(photo), caption=card, reply_markup=keyboard)
    else:
        await message.answer(card, reply_markup=keyboard)


@router.message(CommandStart())
async def start_plain(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    await message.answer(texts.welcome(settings.site_is_public),
                         reply_markup=catalog_keyboard(settings) or ReplyKeyboardRemove())


# ---------- отмена ----------

@router.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext) -> None:
    had_state = await state.get_state() is not None
    await state.clear()
    await message.answer(texts.CANCELLED if had_state else texts.NOTHING_TO_CANCEL,
                         reply_markup=ReplyKeyboardRemove())


@router.callback_query(F.data == CANCEL)
async def cancel_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await _drop_buttons(callback.message)
    await callback.message.answer(texts.CANCELLED, reply_markup=ReplyKeyboardRemove())


# ---------- сбор заявки ----------

@router.callback_query(F.data.startswith(APPLY_PREFIX))
async def apply_start(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await callback.answer()
    raw_id = callback.data.removeprefix(APPLY_PREFIX)
    if not raw_id.isdigit():
        await callback.message.answer(texts.tour_not_found(settings.site_is_public),
                                      reply_markup=catalog_keyboard(settings))
        return
    lookup = _load_public_tour(int(raw_id))
    if lookup.status is not tour_service.LookupStatus.OK:
        await state.clear()
        await callback.message.answer(_lookup_error_text(lookup, settings),
                                      reply_markup=catalog_keyboard(settings))
        return
    await state.clear()
    user_id = callback.from_user.id if callback.from_user else None
    with session_scope() as session:
        existing = find_active_application(session, user_id, lookup.tour.id)
    if existing is not None:
        await callback.message.answer(texts.already_applied(existing, lookup.tour),
                                      reply_markup=catalog_keyboard(settings))
        return
    await state.update_data(tour_id=lookup.tour.id)
    await state.set_state(ApplicationForm.name)
    await callback.message.answer(texts.ask_name(), reply_markup=name_keyboard(callback.from_user))


@router.message(ApplicationForm.name, F.text)
async def process_name(message: Message, state: FSMContext) -> None:
    try:
        name = normalize_name(message.text)
    except ApplicationValidationError as exc:
        await message.answer(f"{exc} Попробуйте ещё раз или /cancel.")
        return
    await state.update_data(name=name)
    await message.answer(texts.name_accepted(name))
    await _ask_next(message, state, after="name")


# Шаги анкеты после имени; какие из них спрашивать — переключатели в админке («Настройки»).
_STEPS = (("phone", "ask_phone"), ("people", "ask_party"), ("rooms", "ask_rooms"),
          ("room_type", "ask_room_type"), ("custom", None),
          ("comment", None))
SKIP_QUESTION = "q:skip"


async def _ask_next(message: Message, state: FSMContext, after: str) -> None:
    names = [name for name, _ in _STEPS]
    start = names.index(after) + 1 if after in names else 0
    data = await state.get_data()
    fill_steps = data.get("fill_steps")  # дополнение заявки по просьбе организатора
    for name, option in _STEPS[start:]:
        if fill_steps is not None:
            if name not in fill_steps:
                continue
        elif option and not site_options.enabled(option):
            continue
        if name == "custom":
            questions = site_options.questions()
            if not questions:
                continue
            await state.update_data(questions=questions, answers=[])
            await state.set_state(ApplicationForm.custom)
            await _ask_question(message, questions[0])
            return
        await state.set_state(getattr(ApplicationForm, name))
        if name == "phone":
            await message.answer(texts.ask_phone(), reply_markup=phone_keyboard())
        elif name == "people":
            await message.answer(texts.ask_people(), reply_markup=number_keyboard(PEOPLE_PREFIX, range(1, 11)))
        elif name == "rooms":
            await message.answer(texts.ask_rooms(),
                                 reply_markup=number_keyboard(ROOMS_PREFIX, range(1, 6), ("Не знаю / решим позже", 0)))
        elif name == "room_type":
            await message.answer(texts.ask_room_type(), reply_markup=room_type_keyboard())
        else:
            await message.answer(texts.ask_comment(), reply_markup=comment_keyboard())
        return
    if fill_steps is not None:
        await _finish_fill(message, state)


def question_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Пропустить", callback_data=SKIP_QUESTION),
        InlineKeyboardButton(text="Отменить", callback_data=CANCEL),
    ]])


async def _ask_question(message: Message, question: str) -> None:
    await message.answer(escape(question), reply_markup=question_keyboard())


async def _store_answer(message: Message, state: FSMContext, answer: str) -> None:
    data = await state.get_data()
    questions, answers = data.get("questions", []), list(data.get("answers", []))
    if len(answers) < len(questions):
        answers.append({"q": questions[len(answers)], "a": answer[:500]})
    await state.update_data(answers=answers)
    if len(answers) < len(questions):
        await _ask_question(message, questions[len(answers)])
    else:
        await _ask_next(message, state, after="custom")


@router.message(ApplicationForm.custom, F.text)
async def process_custom_answer(message: Message, state: FSMContext) -> None:
    await _store_answer(message, state, message.text.strip())


@router.callback_query(ApplicationForm.custom, F.data == SKIP_QUESTION)
async def skip_custom_answer(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _drop_buttons(callback.message)
    await _store_answer(callback.message, state, "")


@router.callback_query(F.data.startswith(telegram_group.FILL_PREFIX))
async def fill_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка «Дополнить заявку» из сообщения бота: спрашиваем только недостающее."""
    await callback.answer()
    raw = callback.data.removeprefix(telegram_group.FILL_PREFIX)
    with session_scope() as session:
        application = session.get(Application, int(raw)) if raw.isdigit() else None
        missing = telegram_group.missing_fields(application) if application else []
        owner = application.telegram_user_id if application else None
    if application is None or owner != (callback.from_user.id if callback.from_user else None) or not missing:
        await callback.message.answer("Заявка уже дополнена — спасибо!")
        return
    await _drop_buttons(callback.message)
    await state.clear()
    await state.update_data(fill_id=application.id, fill_steps=missing)
    await _ask_next(callback.message, state, after="name")


async def _finish_fill(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    with session_scope() as session:
        application = session.get(Application, data["fill_id"])
        if application is not None:
            application.phone = data.get("phone") or application.phone
            application.people = data.get("people") or application.people
            if data.get("people"):
                application.children = data.get("children")
            application.rooms = data.get("rooms") or application.rooms
            application.room_type = data.get("room_type") or application.room_type
    await message.answer("✅ Спасибо! Заявка дополнена, организатор увидит изменения.",
                         reply_markup=ReplyKeyboardRemove())


async def _phone_accepted(message: Message, state: FSMContext, phone: str) -> None:
    await state.update_data(phone=phone)
    await message.answer("Записал." if phone else "Хорошо, без телефона.", reply_markup=ReplyKeyboardRemove())
    await _ask_next(message, state, after="phone")


@router.message(ApplicationForm.phone, F.contact)
async def process_phone_contact(message: Message, state: FSMContext) -> None:
    contact = message.contact
    if message.from_user and contact.user_id and contact.user_id != message.from_user.id:
        await message.answer("Это чужой контакт. Отправьте свой номер кнопкой или напишите его.")
        return
    await _phone_accepted(message, state, normalize_phone(contact.phone_number))


@router.message(ApplicationForm.phone, F.text)
async def process_phone_text(message: Message, state: FSMContext) -> None:
    if message.text.strip() == SKIP_PHONE_TEXT:
        await _phone_accepted(message, state, "")
        return
    try:
        phone = normalize_phone(message.text)
    except ApplicationValidationError as exc:
        await message.answer(f"{exc} Или нажмите «{SKIP_PHONE_TEXT}».")
        return
    await _phone_accepted(message, state, phone)


def _number(callback: CallbackQuery, prefix: str) -> int | None:
    raw = callback.data.removeprefix(prefix)
    return int(raw) if raw.isdigit() else None


@router.callback_query(ApplicationForm.people, F.data.startswith(PEOPLE_PREFIX))
async def choose_people(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    people = _number(callback, PEOPLE_PREFIX)
    if not people:
        return
    await _drop_buttons(callback.message)
    await state.update_data(people=people)
    await state.set_state(ApplicationForm.children)
    await callback.message.answer(f"Человек: {people}. " + texts.ask_children(),
                                  reply_markup=number_keyboard(CHILDREN_PREFIX, range(0, people)))


@router.callback_query(ApplicationForm.children, F.data.startswith(CHILDREN_PREFIX))
async def choose_children(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    children = _number(callback, CHILDREN_PREFIX)
    if children is None:
        return
    await _drop_buttons(callback.message)
    await state.update_data(children=children)
    await _ask_next(callback.message, state, after="people")


@router.callback_query(ApplicationForm.rooms, F.data.startswith(ROOMS_PREFIX))
async def choose_rooms(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    rooms = _number(callback, ROOMS_PREFIX)
    if rooms is None:
        return
    await _drop_buttons(callback.message)
    await state.update_data(rooms=rooms or None)
    await _ask_next(callback.message, state, after="rooms")


def room_type_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"{ROOM_TYPE_PREFIX}{i}")]
            for i, label in enumerate(texts.ROOM_TYPES)]
    rows.append([InlineKeyboardButton(text="Не знаю / решим позже", callback_data=f"{ROOM_TYPE_PREFIX}-")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(ApplicationForm.room_type, F.data.startswith(ROOM_TYPE_PREFIX))
async def choose_room_type(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    raw = callback.data.removeprefix(ROOM_TYPE_PREFIX)
    if raw != "-" and not (raw.isdigit() and int(raw) < len(texts.ROOM_TYPES)):
        return
    await _drop_buttons(callback.message)
    await state.update_data(room_type="" if raw == "-" else texts.ROOM_TYPES[int(raw)])
    await _ask_next(callback.message, state, after="room_type")


@router.message(ApplicationForm.comment, F.text)
async def process_comment(message: Message, state: FSMContext, settings: Settings) -> None:
    try:
        comment = normalize_comment(message.text)
    except ApplicationValidationError as exc:
        await message.answer(f"{exc} Сократите текст или нажмите «Пропустить».")
        return
    await state.update_data(comment=comment)
    username = message.from_user.username if message.from_user else None
    await _show_summary(message, state, username, settings)


@router.callback_query(ApplicationForm.comment, F.data == SKIP_COMMENT)
async def skip_comment(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await callback.answer()
    await _drop_buttons(callback.message)
    await state.update_data(comment="")
    await _show_summary(callback.message, state, callback.from_user.username, settings)


@router.callback_query(ApplicationForm.confirm, F.data == CONFIRM)
async def confirm_application(callback: CallbackQuery, state: FSMContext, bot: Bot,
                              settings: Settings) -> None:
    await callback.answer()
    await _drop_buttons(callback.message)
    user = callback.from_user
    async with _user_locks[user.id if user else 0]:
        data = await state.get_data()
        with session_scope() as session:
            tour = session.get(Tour, data.get("tour_id", 0))
            if tour is None or "name" not in data or not tour.is_public(tour_service.current_date()):
                await state.clear()
                await callback.message.answer(texts.session_expired(settings.site_is_public),
                                              reply_markup=catalog_keyboard(settings))
                return
            existing = find_active_application(session, user.id if user else None, tour.id)
            if existing is not None:
                await state.clear()
                await callback.message.answer(texts.already_applied(existing, tour),
                                              reply_markup=catalog_keyboard(settings))
                return
            application = create_application(
                session,
                tour,
                name=data["name"],
                comment=data.get("comment", ""),
                telegram_user_id=user.id if user else None,
                telegram_username=user.username if user else None,
                phone=data.get("phone", ""),
                people=data.get("people"),
                children=data.get("children"),
                rooms=data.get("rooms"),
                room_type=data.get("room_type", ""),
            )
            application.answers = [a for a in data.get("answers", []) if a.get("a")] or None
        await state.clear()
    logger.info("Demo application %s saved for tour %s", application.id, tour.tour_code)
    notified = await notify_admin(bot, settings, application, tour)
    await callback.message.answer(
        texts.application_saved(application, tour, organizer_notified=notified),
        reply_markup=catalog_keyboard(settings),
    )


@router.callback_query(F.data.in_({CONFIRM, SKIP_COMMENT}))
async def stale_button(callback: CallbackQuery, settings: Settings) -> None:
    await callback.answer()
    await _drop_buttons(callback.message)
    await callback.message.answer(texts.session_expired(settings.site_is_public),
                                  reply_markup=catalog_keyboard(settings))


# ---------- демо-группа ----------

GROUP_TYPES = {"group", "supergroup"}
ACTIVE_STATUSES = {"administrator", "member"}


@router.my_chat_member()
async def bot_membership_changed(event: ChatMemberUpdated) -> None:
    """Бота добавили в группу — она появится в админке для подтверждения; удалили — забываем её."""
    if event.chat.type not in GROUP_TYPES:
        return
    with session_scope() as session:
        if event.new_chat_member.status in ACTIVE_STATUSES:
            connected = app_settings.connected_group(session)
            if connected is None or connected.chat_id != event.chat.id:
                app_settings.remember_pending_group(session, event.chat.id, event.chat.title or "Группа",
                                                    bool(event.chat.is_forum))
                logger.info("Bot added to group %s, waiting for admin confirmation", event.chat.id)
        else:
            app_settings.forget_group(session, event.chat.id)
            logger.info("Bot removed from group %s", event.chat.id)


def _mark_joined(user_id: int) -> None:
    """Отмечает в одобренных заявках человека, что он вступил в группу (видно в админке)."""
    with session_scope() as session:
        for application in session.scalars(select(Application).where(
                Application.telegram_user_id == user_id, Application.status == STATUS_APPROVED,
                Application.joined_at.is_(None))):
            application.joined_at = datetime.now(timezone.utc)
    logger.info("Join request approved")


def approved_tours_for(user_id: int) -> list[Tour]:
    with session_scope() as session:
        return list(session.scalars(
            select(Tour).join(Application, Application.tour_id == Tour.id)
            .where(Application.telegram_user_id == user_id, Application.status == STATUS_APPROVED)
        ))


@router.chat_member()
async def member_joined(event: ChatMemberUpdated) -> None:
    """Человек вошёл в группу не через запрос (например, его добавили) — тоже отмечаем."""
    with session_scope() as session:
        group = app_settings.connected_group(session)
    if group is None or event.chat.id != group.chat_id:
        return
    was = str(getattr(event.old_chat_member.status, "value", event.old_chat_member.status))
    now = str(getattr(event.new_chat_member.status, "value", event.new_chat_member.status))
    if was in {"left", "kicked"} and now in ACTIVE_STATUSES | {"creator", "restricted"}:
        _mark_joined(event.new_chat_member.user.id)


@router.chat_join_request()
async def join_request(request: ChatJoinRequest, bot: Bot) -> None:
    """В группу впускаем только людей с одобренной заявкой."""
    with session_scope() as session:
        group = app_settings.connected_group(session)
    if group is None or request.chat.id != group.chat_id:
        return
    tours = approved_tours_for(request.from_user.id)
    if not tours:
        await request.decline()
        logger.info("Join request declined: no approved application")
        return
    await request.approve()
    _mark_joined(request.from_user.id)
    lines = ["👋 Добро пожаловать в группу участников!"]
    for tour in tours:
        link = telegram_group.topic_link(group.chat_id, tour.forum_topic_id)
        if link:
            lines.append(f"Тема вашего тура «{escape(tour.title)}»: {link}")
    try:
        await bot.send_message(request.from_user.id, "\n".join(lines))
    except TelegramAPIError as exc:
        logger.warning("Welcome message failed: %s", exc.__class__.__name__)


@router.message(StateFilter(ApplicationForm.name, ApplicationForm.phone, ApplicationForm.custom, ApplicationForm.comment))
async def non_text_in_form(message: Message) -> None:
    await message.answer(texts.TEXT_EXPECTED)


@router.message(StateFilter(ApplicationForm.people, ApplicationForm.children, ApplicationForm.rooms,
                            ApplicationForm.room_type, ApplicationForm.confirm))
async def text_on_confirm(message: Message) -> None:
    await message.answer(texts.USE_BUTTONS)


def _latest_application(user_id: int) -> Application | None:
    with session_scope() as session:
        return session.scalar(select(Application).where(Application.telegram_user_id == user_id)
                              .order_by(Application.id.desc()).limit(1))


async def forward_to_organizer(bot: Bot, settings: Settings, application: Application, text: str) -> bool:
    """Пересылает организатору текст от человека с заявкой (например, ответ на его сообщение)."""
    targets, admin_url = notification_targets(settings)
    markup = None
    if admin_url:
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Открыть заявку", url=f"{admin_url}/applications/{application.id}")]])
    delivered = False
    for chat_id in targets:
        try:
            await bot.send_message(chat_id, texts.forwarded_message(application, text), reply_markup=markup)
            delivered = True
        except TelegramAPIError as exc:
            logger.warning("Forward for application %s failed: %s", application.id, exc.__class__.__name__)
    return delivered


@router.message()
async def fallback(message: Message, settings: Settings) -> None:
    user = message.from_user
    application = _latest_application(user.id) if user and message.text else None
    if application is not None and not message.text.startswith("/"):
        if await forward_to_organizer(message.bot, settings, application, message.text[:1500]):
            await message.answer(texts.FORWARDED)
            return
    await message.answer(texts.welcome(settings.site_is_public), reply_markup=catalog_keyboard(settings))
