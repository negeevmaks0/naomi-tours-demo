"""Админ-панель: вход по паролю, заявки (одобрить/отклонить), туры (добавить/изменить), группа."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from app.config import Settings
from app.database import session_scope
from app.models import Application, Customer, Tour
from app.models.application import STATUS_APPROVED, STATUS_NEW, STATUS_REJECTED
from app.routers.pages import get_app_settings, templates
from app.services import admin_contacts, app_settings, group_sync, site_options, health, publisher, telegram_group, tour_admin
from app.services import people as people_service
from app.services import tours as tour_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

COOKIE = "naomi_admin"
SESSION_SECONDS = 12 * 3600
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
_failures: dict[str, deque] = defaultdict(deque)
# Одно действие над заявкой или туром за раз: двойное нажатие не отправит два приглашения.
_action_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

# Короткие сообщения после действий (ключ передаётся в адресе, текст — только отсюда).
NOTICES = {
    "approved": ("ok", "Заявка одобрена — приглашение отправлено."),
    "rejected": ("ok", "Заявка отклонена."),
    "rejected_no_bot": ("ok", "Заявка отклонена. Сообщение человеку не отправлено: бот не настроен."),
    "invite_failed": ("error", "Приглашение не отправлено. Причина — в карточке заявки."),
    "invite_resent": ("ok", "Приглашение отправлено ещё раз."),
    "need_group": ("error", "Сначала подключите группу (вверху страницы)."),
    "no_bot": ("error", "Бот не настроен (нет BOT_TOKEN) — действие в Telegram невозможно."),
    "tour_started_confirm": ("error", "Тур уже начался или завершился. Если всё равно нужно одобрить — нажмите «Одобрить всё равно»."),
    "group_connected": ("ok", "Группа подключена."),
    "group_connected_no_bot": ("error", "Группа подключена, но темы не созданы: бот не настроен (нет BOT_TOKEN)."),
    "group_not_forum": ("error", "В группе не включены «Темы». Включите их в настройках группы и добавьте бота заново."),
    "group_disconnected": ("ok", "Группа отключена."),
    "admin_removed": ("ok", "Уведомления для этого администратора отключены."),
    "settings_saved": ("ok", "Сохранено."),
    "info_requested": ("ok", "Бот попросил человека дополнить заявку."),
    "message_sent": ("ok", "Сообщение отправлено через бота. Если человек ответит боту, бот перешлёт ответ вам в Telegram."),
    "message_empty": ("error", "Напишите текст сообщения."),
    "info_request_failed": ("error", "Бот не смог написать человеку (возможно, он заблокировал бота)."),
    "code_regenerated": ("ok", "Выдан новый код подключения. Старый больше не действует."),
    "tour_saved": ("ok", "Тур сохранён. Сайт обновится примерно через минуту."),
    "tour_saved_local": ("ok", "Тур сохранён."),
    "tour_group_failed": ("error", "Тур сохранён, но в группе не обновлён: проверьте права бота в группе."),
}

# Прокси, которым можно верить в X-Real-IP: общий шлюз (Docker-сети) и сам хост.
_TRUSTED_PROXY_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "172.16.0.0/12", "::1/128")]


# ---------- вход ----------

def _secret(settings: Settings) -> bytes:
    raw = settings.app_secret or f"{settings.admin_password}:{settings.bot_token}"
    return hashlib.sha256(raw.encode()).digest()


def _sign(settings: Settings, expires: int) -> str:
    return hmac.new(_secret(settings), f"admin:{expires}".encode(), hashlib.sha256).hexdigest()


def make_session_cookie(settings: Settings, now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_SECONDS)
    return f"{expires}.{_sign(settings, expires)}"


def is_logged_in(request: Request, settings: Settings) -> bool:
    raw = request.cookies.get(COOKIE, "")
    expires, _, signature = raw.partition(".")
    if not settings.admin_password or not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(signature, _sign(settings, int(expires)))


def _is_trusted_proxy(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "testclient"
    return any(address in net for net in _TRUSTED_PROXY_NETS)


def _client_ip(request: Request) -> str:
    """Адрес для ограничения попыток входа.

    X-Real-IP учитывается, только если запрос пришёл от доверенного прокси (общий шлюз в Docker-сети):
    его выставляет шлюз, и подделать его в обход шлюза нельзя.
    """
    direct = request.client.host if request.client else "?"
    forwarded = request.headers.get("x-real-ip")
    return forwarded if forwarded and _is_trusted_proxy(direct) else direct


def _too_many_failures(ip: str) -> bool:
    attempts = _failures[ip]
    while attempts and attempts[0] < time.time() - LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    return len(attempts) >= LOGIN_MAX_FAILURES


def _url(settings: Settings, path: str) -> str:
    return f"{settings.base_path}/admin{path}"


def _redirect(settings: Settings, path: str, notice: str | None = None) -> RedirectResponse:
    target = _url(settings, path) + (f"?done={notice}" if notice else "")
    return RedirectResponse(target, status_code=303)


class LoginRequired(Exception):
    pass


class ForeignOrigin(Exception):
    pass


def _same_origin(request: Request) -> bool:
    """Защита от подделки запросов: POST принимаем только со своей страницы (в дополнение к SameSite=Strict)."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin or origin == "null":
        return True  # старые браузеры и тестовый клиент заголовок не шлют; cookie всё равно SameSite=Strict
    host = request.headers.get("host", "")
    return urlsplit(origin).netloc == host


def require_admin(request: Request, settings: Settings = Depends(get_app_settings)) -> Settings:
    if not is_logged_in(request, settings):
        raise LoginRequired()
    if request.method == "POST" and not _same_origin(request):
        raise ForeignOrigin()
    return settings


async def get_bot(settings: Settings = Depends(get_app_settings)) -> AsyncIterator[Bot | None]:
    """Бот для действий в Telegram или None, если BOT_TOKEN не задан или неверен."""
    if not settings.bot_token:
        yield None
        return
    try:
        bot = telegram_group.make_bot(settings)
    except TokenValidationError:
        logger.error("BOT_TOKEN has invalid format: Telegram actions are disabled")
        yield None
        return
    try:
        yield bot
    finally:
        await bot.session.close()


def _public_admin_url(request: Request, settings: Settings) -> str:
    """Адрес админки, как его видит браузер (за шлюзом и ngrok) — для кнопки в уведомлениях бота."""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    if not host or host == "testserver":
        return ""
    if not host.split(":")[0] in {"localhost", "127.0.0.1"}:
        scheme = "https" if scheme == "http" and host.endswith((".ngrok-free.dev", ".ngrok-free.app", ".ngrok.app")) else scheme
    return f"{scheme}://{host}{_url(settings, '')}"


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    if context.get("active"):
        url = _public_admin_url(request, request.app.state.settings)
        if url:
            with session_scope() as session:
                admin_contacts.remember_admin_url(session, url)
    notice = NOTICES.get(request.query_params.get("done", ""))
    jobs = health.system_state(request.app.state.settings) if context.get("active") else []
    if context.get("active"):
        context.setdefault("site_home_url", request.app.state.settings.site_base_url)
        with session_scope() as session:
            context.setdefault("nav_new", session.scalar(
                select(func.count()).select_from(Application).where(Application.status == STATUS_NEW)))
    return templates.TemplateResponse(request, f"admin/{name}",
                                      {"notice": notice, "jobs": jobs, "job_problems": [j for j in jobs if not j.ok],
                                       **context}, status_code=status_code)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, settings: Settings = Depends(get_app_settings)):
    if not settings.admin_password:
        return _render(request, "login.html", {"disabled": True}, status_code=503)
    return _render(request, "login.html", {})


@router.post("/login")
def login(request: Request, password: str = Form(""), settings: Settings = Depends(get_app_settings)):
    ip = _client_ip(request)
    if not settings.admin_password:
        return _render(request, "login.html", {"disabled": True}, status_code=503)
    if _too_many_failures(ip):
        return _render(request, "login.html", {"error": "Слишком много попыток. Подождите 15 минут."},
                       status_code=429)
    if not hmac.compare_digest(password.encode(), settings.admin_password.encode()):
        _failures[ip].append(time.time())
        logger.warning("Admin login failed")
        return _render(request, "login.html", {"error": "Неверный пароль."}, status_code=401)
    _failures.pop(ip, None)
    response = _redirect(settings, "/applications")
    response.set_cookie(COOKIE, make_session_cookie(settings), max_age=SESSION_SECONDS, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https",
                        path=_url(settings, "") or "/")
    return response


@router.post("/logout")
def logout(settings: Settings = Depends(get_app_settings)):
    response = _redirect(settings, "/login")
    response.delete_cookie(COOKIE, path=_url(settings, "") or "/")
    return response


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, settings: Settings = Depends(require_admin)):
    today = tour_service.current_date()
    with session_scope() as session:
        rows = session.execute(select(Application, Tour).join(Tour, Application.tour_id == Tour.id)
                               .order_by(Application.id.desc())).all()
        tours = [t for t in session.scalars(select(Tour).order_by(Tour.start_date))
                 if t.is_public(today)]
        per_tour = dict(session.execute(select(Application.tour_id, func.count())
                                        .where(Application.status != STATUS_REJECTED)
                                        .group_by(Application.tour_id)).all())
        people = len(people_service.group(a for a, _ in rows))
    new = [(a, t) for a, t in rows if a.status == STATUS_NEW]
    waiting = [(a, t) for a, t in rows if a.status == STATUS_APPROVED and not a.joined_at]
    week_ago = datetime.now(timezone.utc).timestamp() - 7 * 86400
    week = sum(1 for a, _ in rows if a.created_at and a.created_at.replace(
        tzinfo=a.created_at.tzinfo or timezone.utc).timestamp() >= week_ago)
    stats = {"new": len(new), "waiting": len(waiting), "week": week, "tours": sum(1 for t in tours if t.listed),
             "people": people, "total": len(rows)}
    return _render(request, "dashboard.html", {
        "active": "home", "stats": stats, "new": new[:8], "waiting": waiting[:8],
        "unpaid": sorted([(a, t) for a, t in rows if a.status == STATUS_APPROVED and not a.paid
                          and t.is_public(today)], key=lambda r: r[1].start_date)[:8],
        "tours": [t for t in tours if t.listed][:8], "per_tour": per_tour, "today": today,
        **_group_context()})


# ---------- группа ----------

def _group_context() -> dict:
    with session_scope() as session:
        return {"group": app_settings.connected_group(session),
                "pending_group": app_settings.pending_group(session)}


@router.post("/group/connect")
async def connect_group(settings: Settings = Depends(require_admin), bot: Bot | None = Depends(get_bot)):
    with session_scope() as session:
        pending = app_settings.pending_group(session)
        if pending is not None and not pending.is_forum:
            return _redirect(settings, "/settings", "group_not_forum")
        group = app_settings.connect_pending_group(session)
    if group is not None and bot is None:
        return _redirect(settings, "/settings", "group_connected_no_bot")
    if group is not None:
        await _create_missing_topics(bot, group.chat_id)
    return _redirect(settings, "/settings", "group_connected")


@router.post("/group/disconnect")
def disconnect_group(settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        group = app_settings.connected_group(session)
        if group is not None:
            app_settings.forget_group(session, group.chat_id)
    return _redirect(settings, "/settings", "group_disconnected")


async def _create_missing_topics(bot: Bot, chat_id: int) -> None:
    """После подключения группы у каждого актуального тура из каталога появляется своя тема."""
    today = tour_service.current_date()
    with session_scope() as session:
        tours = [t for t in session.scalars(select(Tour))
                 if t.is_public(today) and t.listed and t.forum_topic_id is None]
    for tour in tours:
        try:
            topic_id = await telegram_group.create_tour_topic(bot, chat_id, tour)
        except TelegramAPIError as exc:
            logger.warning("Topic for %s not created: %s", tour.tour_code, exc.__class__.__name__)
            return
        with session_scope() as session:
            session.get(Tour, tour.id).forum_topic_id = topic_id


# ---------- настройки ----------

SETTINGS_FORMS = {
    "contacts": ["organizer_name", "organizer_phone", "organizer_email", "organizer_telegram", "organizer_about"],
    "form": ["ask_phone", "ask_party", "ask_rooms", "ask_room_type"],
    "payment": ["payment_info"],
    "notify": ["notify_applications"],
    "group": ["auto_group_publish"],
}


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        code = admin_contacts.link_code(session)
        admins = admin_contacts.recipients(session)
        values = site_options.get_all(session)
        questions = site_options.questions(session)
    link = (f"https://t.me/{settings.bot_username}?start={admin_contacts.DEEP_LINK_PREFIX}{code}"
            if settings.bot_username else "")
    return _render(request, "settings.html", {
        "active": "settings", "questions": questions, "code": code, "bot_link": link, "admins": admins, "values": values,
        "labels": {k: v[0] for k, v in site_options.FIELDS.items()},
        "env_admin_chat": settings.admin_chat_id, "bot_username": settings.bot_username, **_group_context()})


@router.post("/settings/{section}")
async def save_settings(section: str, request: Request, settings: Settings = Depends(require_admin)):
    keys = SETTINGS_FORMS.get(section)
    if keys is None:
        return _redirect(settings, "/settings")
    form = await request.form()
    with session_scope() as session:
        site_options.save(session, {k: str(v) for k, v in form.items()}, keys)
    if section == "contacts":
        publisher.publish_in_background(settings)  # контакты видны на сайте
    return _redirect(settings, "/settings", "settings_saved" if section in ("contacts", "payment") else None)


@router.post("/settings-questions")
def add_question(question: str = Form(""), settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        site_options.add_question(session, question)
    return _redirect(settings, "/settings")


@router.post("/settings-questions/{index}/delete")
def delete_question(index: int, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        site_options.remove_question(session, index)
    return _redirect(settings, "/settings")


@router.post("/settings-admins/{user_id}/remove")
def remove_admin(user_id: int, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        admin_contacts.unlink(session, user_id)
    return _redirect(settings, "/settings", "admin_removed")


@router.post("/settings-code")
def new_link_code(settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        admin_contacts.regenerate_code(session)
    return _redirect(settings, "/settings", "code_regenerated")


# ---------- заявки ----------

@router.get("/applications", response_class=HTMLResponse)
async def applications_page(request: Request, tour: int | None = None,
                            settings: Settings = Depends(require_admin), bot: Bot | None = Depends(get_bot)):
    if bot is not None:
        await group_sync.refresh_joined(bot)  # статус «вступил» — свежий при каждом открытии
    today = tour_service.current_date()
    with session_scope() as session:
        rows = session.execute(
            select(Application, Tour).join(Tour, Application.tour_id == Tour.id).order_by(Application.id.desc())
        ).all()
        tour_filter = session.get(Tour, tour) if tour else None
    if tour_filter is not None:
        rows = [(a, t) for a, t in rows if t.id == tour_filter.id]
    new = [(a, t) for a, t in rows if a.status == STATUS_NEW]
    done = [(a, t) for a, t in rows if a.status != STATUS_NEW][:100]
    return _render(request, "applications.html",
                   {"new": new, "done": done, "today": today, "active": "applications", "tour_filter": tour_filter,
                    **_group_context()})


def _approval_error(exc: Exception) -> str:
    if isinstance(exc, telegram_group.InviteError):
        return str(exc)
    return "Telegram не создал приглашение: проверьте, что бот — администратор группы с правом приглашать."


@router.get("/applications/{application_id}", response_class=HTMLResponse)
async def application_page(application_id: int, request: Request, settings: Settings = Depends(require_admin),
                           bot: Bot | None = Depends(get_bot)):
    if bot is not None:
        await group_sync.refresh_joined(bot)
    with session_scope() as session:
        application = session.get(Application, application_id)
        if application is None:
            return _redirect(settings, "/applications")
        tour = session.get(Tour, application.tour_id)
        others = []
        if application.telegram_user_id:
            others = session.execute(select(Application, Tour).join(Tour, Application.tour_id == Tour.id).where(
                Application.telegram_user_id == application.telegram_user_id, Application.id != application.id)
                .order_by(Application.id.desc())).all()
    return _render(request, "application.html", {
        "active": "applications", "app": application, "tour": tour, "others": others,
        "today": tour_service.current_date(), "person_key": people_service.key_of(application),
        "missing": telegram_group.missing_fields(application),
        **_group_context()})


# ---------- люди ----------

@router.get("/people", response_class=HTMLResponse)
def people_page(request: Request, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        rows = session.execute(select(Application, Tour).join(Tour, Application.tour_id == Tour.id)
                               .order_by(Application.id.desc())).all()
        cards = {c.key: c for c in session.scalars(select(Customer))}
        people = people_service.summarize(rows, cards)
    return _render(request, "people.html", {"active": "people", "people": people})


@router.get("/people/{key}", response_class=HTMLResponse)
def person_page(key: str, request: Request, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        rows = session.execute(select(Application, Tour).join(Tour, Application.tour_id == Tour.id)
                               .order_by(Application.id.desc())).all()
        cards = {c.key: c for c in session.scalars(select(Customer))}
        person = next((p for p in people_service.summarize(rows, cards) if p.key == key), None)
    if person is None:
        return _redirect(settings, "/people")
    return _render(request, "person.html", {"active": "people", "person": person})


def _clean(value: str, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


@router.post("/people/{key}")
def save_person(key: str, name: str = Form(""), phone: str = Form(""), email: str = Form(""),
                city: str = Form(""), notes: str = Form(""), settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        card = session.get(Customer, key[:80]) or Customer(key=key[:80])
        card.name, card.phone, card.email = _clean(name, 100), _clean(phone, 32), _clean(email, 120)
        card.city, card.notes = _clean(city, 80), (notes or "").strip()[:3000]
        session.add(card)
    return _redirect(settings, f"/people/{key}", "settings_saved")


PAYMENT_STATES = {"none": (False, False), "deposit": (True, False), "full": (True, True)}


@router.post("/applications/{application_id}/paid")
def set_payment(application_id: int, back: str = Form(""), payment: str = Form(""),
                settings: Settings = Depends(require_admin)):
    """payment: none / deposit / full. Без значения — переключает «оплачено полностью»."""
    with session_scope() as session:
        application = session.get(Application, application_id)
        if application is not None and application.status == STATUS_APPROVED:  # отклонённую нельзя оплатить
            if payment in PAYMENT_STATES:
                application.deposit_paid, application.paid = PAYMENT_STATES[payment]
            else:
                application.paid = not application.paid
                application.deposit_paid = application.deposit_paid or application.paid
    return _redirect(settings, back if back.startswith("/people/") else f"/applications/{application_id}")


@router.post("/applications/{application_id}/note")
def save_note(application_id: int, admin_note: str = Form(""), settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        application = session.get(Application, application_id)
        if application is not None:
            application.admin_note = (admin_note or "").strip()[:3000]
    return _redirect(settings, f"/applications/{application_id}", "settings_saved")


@router.post("/applications/{application_id}/request-info")
async def request_info(application_id: int, settings: Settings = Depends(require_admin),
                       bot: Bot | None = Depends(get_bot)):
    """Бот просит человека дополнить заявку: спросит только то, чего в ней нет."""
    if bot is None:
        return _redirect(settings, f"/applications/{application_id}", "no_bot")
    with session_scope() as session:
        application = session.get(Application, application_id)
        if application is None or not application.telegram_user_id:
            return _redirect(settings, "/applications")
        tour = session.get(Tour, application.tour_id)
    if not telegram_group.missing_fields(application):
        return _redirect(settings, f"/applications/{application_id}")
    try:
        await telegram_group.request_missing_info(bot, application, tour)
    except TelegramAPIError as exc:
        logger.warning("Info request for application %s failed: %s", application_id, exc.__class__.__name__)
        return _redirect(settings, f"/applications/{application_id}", "info_request_failed")
    return _redirect(settings, f"/applications/{application_id}", "info_requested")


MESSAGE_MAX = 1500


@router.post("/applications/{application_id}/message")
async def message_person(application_id: int, text: str = Form(""), settings: Settings = Depends(require_admin),
                         bot: Bot | None = Depends(get_bot)):
    """Сообщение человеку от организатора через бота — когда у него нет @username."""
    text = text.strip()[:MESSAGE_MAX]
    if not text:
        return _redirect(settings, f"/applications/{application_id}", "message_empty")
    if bot is None:
        return _redirect(settings, f"/applications/{application_id}", "no_bot")
    with session_scope() as session:
        application = session.get(Application, application_id)
        if application is None or not application.telegram_user_id:
            return _redirect(settings, "/applications")
        user_id = application.telegram_user_id
    try:
        await bot.send_message(user_id, f"✉️ Сообщение от организатора:\n\n{text}", parse_mode=None)
    except TelegramAPIError as exc:
        logger.warning("Message for application %s failed: %s", application_id, exc.__class__.__name__)
        return _redirect(settings, f"/applications/{application_id}", "info_request_failed")
    return _redirect(settings, f"/applications/{application_id}", "message_sent")


@router.post("/applications/{application_id}/approve")
async def approve(application_id: int, confirm: str | None = Form(None),
                  settings: Settings = Depends(require_admin), bot: Bot | None = Depends(get_bot)):
    async with _action_locks[f"application:{application_id}"]:
        with session_scope() as session:
            application = session.get(Application, application_id)
            if application is None or application.status != STATUS_NEW:
                return _redirect(settings, "/applications")
            tour = session.get(Tour, application.tour_id)
            group = app_settings.connected_group(session)
        if not tour.is_public(tour_service.current_date()) and confirm != "1":
            return _redirect(settings, "/applications", "tour_started_confirm")
        if bot is None:
            return _redirect(settings, "/applications", "no_bot")
        if group is None:
            return _redirect(settings, "/applications", "need_group")
        link, error = application.invite_link, None
        try:
            if not link:
                link = await telegram_group.create_invite_link(bot, group.chat_id, application)
            await telegram_group.deliver_invite(bot, application, tour, link)
        except (telegram_group.InviteError, TelegramAPIError) as exc:
            logger.warning("Invite for application %s failed: %s", application_id, exc.__class__.__name__)
            error = _approval_error(exc)
        with session_scope() as session:
            stored = session.get(Application, application_id)
            # Созданную ссылку сохраняем и при неудачной доставке: повтор пришлёт её же, а не новую.
            stored.invite_link = link or stored.invite_link
            if error:
                stored.invite_error = error
            else:
                stored.status, stored.invite_error = STATUS_APPROVED, None
                stored.decided_at = datetime.now(timezone.utc)
        if not error:
            await group_sync.refresh_joined(bot)  # человек мог уже состоять в группе
    return _redirect(settings, "/applications", "invite_failed" if error else "approved")


@router.post("/applications/{application_id}/resend")
async def resend_invite(application_id: int, settings: Settings = Depends(require_admin),
                        bot: Bot | None = Depends(get_bot)):
    """Одобренному, но ещё не вступившему человеку — то же приглашение ещё раз."""
    if bot is None:
        return _redirect(settings, "/applications", "no_bot")
    async with _action_locks[f"application:{application_id}"]:
        with session_scope() as session:
            application = session.get(Application, application_id)
            if application is None or application.status != STATUS_APPROVED or application.joined_at:
                return _redirect(settings, "/applications")
            tour = session.get(Tour, application.tour_id)
            group = app_settings.connected_group(session)
        if group is None:
            return _redirect(settings, "/applications", "need_group")
        error = None
        link = application.invite_link
        try:
            if not link:
                link = await telegram_group.create_invite_link(bot, group.chat_id, application)
            await telegram_group.deliver_invite(bot, application, tour, link)
        except (telegram_group.InviteError, TelegramAPIError) as exc:
            logger.warning("Invite resend for application %s failed: %s", application_id, exc.__class__.__name__)
            error = _approval_error(exc)
        with session_scope() as session:
            stored = session.get(Application, application_id)
            stored.invite_link, stored.invite_error = link or stored.invite_link, error
    return _redirect(settings, "/applications", "invite_failed" if error else "invite_resent")


@router.post("/applications/{application_id}/reject")
async def reject(application_id: int, settings: Settings = Depends(require_admin),
                 bot: Bot | None = Depends(get_bot)):
    async with _action_locks[f"application:{application_id}"]:
        with session_scope() as session:
            application = session.get(Application, application_id)
            if application is None or application.status != STATUS_NEW:
                return _redirect(settings, "/applications")
            application.status = STATUS_REJECTED
            application.decided_at = datetime.now(timezone.utc)
            tour = session.get(Tour, application.tour_id)
    if bot is None:
        return _redirect(settings, "/applications", "rejected_no_bot")
    await telegram_group.send_rejection(bot, application, tour)
    return _redirect(settings, "/applications", "rejected")


# ---------- туры ----------

@router.get("/tours", response_class=HTMLResponse)
def tours_page(request: Request, settings: Settings = Depends(require_admin)):
    today = tour_service.current_date()
    with session_scope() as session:
        tours = list(session.scalars(select(Tour).order_by(Tour.start_date)))
        counts: dict[int, dict] = {}
        for tour_id, status, paid, deposit, people in session.execute(
                select(Application.tour_id, Application.status, Application.paid, Application.deposit_paid,
                       Application.people)):
            c = counts.setdefault(tour_id, {"total": 0, "new": 0, "approved": 0, "paid": 0, "deposit": 0,
                                            "people": 0})
            c["total"] += 1
            c["new"] += status == STATUS_NEW
            if status == STATUS_APPROVED:
                c["approved"] += 1
                c["people"] += people or 1
            c["paid"] += bool(paid)
            c["deposit"] += bool(deposit) and not paid
    upcoming = [t for t in tours if t.is_public(today)]
    running = [t for t in tours if not t.is_public(today) and not t.is_finished(today)]
    finished = [t for t in reversed(tours) if t.is_finished(today)]
    return _render(request, "tours.html", {"upcoming": upcoming, "running": running, "finished": finished,
                                           "active": "tours", "counts": counts,
                                           **_group_context()})


@router.post("/tours/{tour_id}/listed")
async def toggle_listed(tour_id: int, settings: Settings = Depends(require_admin), bot: Bot | None = Depends(get_bot)):
    """Быстро скрыть тур с сайта или вернуть его (без открытия формы)."""
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        if tour is None:
            return _redirect(settings, "/tours")
        tour.listed = not tour.listed
        tour.source = "admin"  # ручное решение не перезаписывается из seed
        listed = tour.listed
    publisher.publish_in_background(settings)
    if listed and bot is not None:
        await group_sync.publish_tour(bot, tour_id, settings)
    return _redirect(settings, "/tours")


@router.get("/tours/new", response_class=HTMLResponse)
def new_tour_page(request: Request, settings: Settings = Depends(require_admin)):
    return _render(request, "tour_form.html", {"form": tour_admin.TourForm(), "tour": None,
                                               "transports": tour_admin.TRANSPORTS, "active": "tours"})


@router.get("/tours/{tour_id}/edit", response_class=HTMLResponse)
def edit_tour_page(tour_id: int, request: Request, settings: Settings = Depends(require_admin)):
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
    if tour is None:
        return _redirect(settings, "/tours")
    return _render(request, "tour_form.html", {"form": tour_admin.TourForm.from_tour(tour), "tour": tour,
                                               "transports": tour_admin.TRANSPORTS, "active": "tours"})


def _form(title: str, destination: str, start_date: str, end_date: str, dates_are_demo: str | None,
          transport: str, duration: str, price_label: str, subtitle: str, summary: str, program: str,
          included: str, extras: str, listed: str | None) -> tour_admin.TourForm:
    return tour_admin.TourForm(
        title=title, destination=destination, start_date=start_date, end_date=end_date,
        dates_are_demo=dates_are_demo is not None, transport=transport, duration=duration,
        price_label=price_label, subtitle=subtitle, summary=summary, program=program,
        included=included, extras=extras, listed=listed is not None,
    )


@router.post("/tours/new")
@router.post("/tours/{tour_id}/edit")
async def save_tour(
    request: Request,
    tour_id: int | None = None,
    title: str = Form(""), destination: str = Form(""), start_date: str = Form(""), end_date: str = Form(""),
    dates_are_demo: str | None = Form(None), transport: str = Form("Автобус"), duration: str = Form(""),
    price_label: str = Form(""), subtitle: str = Form(""), summary: str = Form(""), program: str = Form(""),
    included: str = Form(""), extras: str = Form(""), listed: str | None = Form(None),
    photos: list[UploadFile] = File(default_factory=list),
    remove_photo: list[str] = Form(default_factory=list), cover: str | None = Form(None),
    settings: Settings = Depends(require_admin),
    bot: Bot | None = Depends(get_bot),
):
    form = _form(title, destination, start_date, end_date, dates_are_demo, transport, duration, price_label,
                 subtitle, summary, program, included, extras, listed)
    uploads = [data for data in [await p.read() for p in photos if p is not None and p.filename] if data]
    try:
        with session_scope() as session:
            existing = session.get(Tour, tour_id) if tour_id else None
            current_transport = existing.transport if existing else None
            current_start = existing.start_date if existing else None
            old_topic_name = telegram_group.topic_name(existing) if existing else None
        fields = tour_admin.validate(form, current_transport, current_start)
        with session_scope() as session:
            tour = session.get(Tour, tour_id) if tour_id else None
            is_new = tour is None
            if tour_id and is_new:
                return _redirect(settings, "/tours")
            if is_new:
                tour = Tour(tour_code=tour_admin.make_tour_code(session, fields["destination"],
                                                                fields["start_date"]), image=None)
                session.add(tour)
            for key, value in fields.items():
                setattr(tour, key, value)
            tour.source = "admin"
            if uploads or remove_photo or (cover and cover != tour.image):
                tour_admin.update_photos(tour, uploads, remove_photo, cover)
            session.flush()
            saved_id = tour.id
    except tour_admin.TourFormError as exc:
        with session_scope() as session:
            tour = session.get(Tour, tour_id) if tour_id else None
        return _render(request, "tour_form.html", {"form": form, "tour": tour, "error": str(exc),
                                                   "transports": tour_admin.TRANSPORTS, "active": "tours"},
                       status_code=400)

    notice = "tour_saved" if publisher.publish_in_background(settings) else "tour_saved_local"
    if bot is not None and not await _sync_group(bot, saved_id, settings, old_topic_name):
        notice = "tour_group_failed"
    return _redirect(settings, "/tours", notice)


async def _sync_group(bot: Bot, tour_id: int, settings: Settings, old_topic_name: str | None) -> bool:
    """Приводит группу в соответствие туру. True — успешно или делать нечего.

    - Тур виден на сайте, а темы или анонса в группе ещё нет: они создаются (анонс — один раз за
      всю жизнь тура; повторное сохранение его не дублирует). То же правило бот проверяет сам
      каждую минуту — для туров, появившихся на сайте не через админку.
    - Тема уже есть, а название или даты изменились: тема переименовывается.
    """
    with session_scope() as session:
        group = app_settings.connected_group(session)
        tour = session.get(Tour, tour_id)
    if group is None:
        return True
    try:
        if tour.forum_topic_id and old_topic_name and old_topic_name != telegram_group.topic_name(tour):
            await telegram_group.rename_tour_topic(bot, group.chat_id, tour)
        # Тур на сайте → тема и анонс в группе (общее правило, см. group_sync; бот проверяет и сам).
        return await group_sync.publish_tour(bot, tour_id, settings)
    except TelegramAPIError as exc:
        logger.warning("Group sync for %s failed: %s", tour.tour_code, exc.__class__.__name__)
        return False
