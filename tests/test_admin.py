"""Админ-панель и демо-группа: вход, заявки, туры, подключение группы, вступление в группу."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.bot import handlers
from app.database import session_scope
from app.main import create_app
from app.models import Application, Tour
from app.routers import admin
from app.services import app_settings, publisher

PASSWORD = "test-admin-password"
GROUP_ID = -1001234567890


class FakeBot:
    """Записывает вызовы Bot API вместо обращения к Telegram."""

    def __init__(self):
        self.calls = []

    async def create_chat_invite_link(self, chat_id, **kwargs):
        self.calls.append(("invite", chat_id, kwargs))
        return SimpleNamespace(invite_link="https://t.me/+testInvite")

    async def send_message(self, chat_id, text, **kwargs):
        self.calls.append(("message", chat_id, text))
        return SimpleNamespace(message_id=101)

    async def send_photo(self, chat_id, photo, **kwargs):
        self.calls.append(("photo", chat_id, kwargs.get("caption")))
        return SimpleNamespace(message_id=102)

    async def edit_forum_topic(self, chat_id, message_thread_id, name):
        self.calls.append(("rename", chat_id, name))
        return True

    async def create_forum_topic(self, chat_id, name):
        self.calls.append(("topic", chat_id, name))
        return SimpleNamespace(message_thread_id=77)

    members: set = set()

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append(("member", chat_id, user_id))
        return SimpleNamespace(status="member" if user_id in self.members else "left")

    def kinds(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def admin_settings(settings):
    return replace(settings, admin_password=PASSWORD, app_secret="secret")


@pytest.fixture
def fake_bot():
    return FakeBot()


@pytest.fixture
def admin_client(admin_settings, fake_bot, monkeypatch):
    monkeypatch.setattr(publisher, "publish_in_background", lambda settings: False)
    app = create_app(admin_settings)

    async def bot_override():
        yield fake_bot

    app.dependency_overrides[admin.get_bot] = bot_override
    with TestClient(app) as client:
        yield client


def login(client):
    return client.post("/admin/login", data={"password": PASSWORD}, follow_redirects=False)


def connect_group(is_forum=True):
    with session_scope() as session:
        app_settings.remember_pending_group(session, GROUP_ID, "Naomi Tours — демо", is_forum)
        app_settings.connect_pending_group(session)


def add_application(tour_code="georgia_2027_03", user_id=555, status="new"):
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.tour_code == tour_code))
        app = Application(tour_id=tour.id, name="Анна", comment="Нас двое", telegram_user_id=user_id,
                          telegram_username="anna", status=status)
        session.add(app)
        session.flush()
        return app.id


# ---------- вход ----------

def test_admin_requires_login(admin_client):
    response = admin_client.get("/admin/applications", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


def test_wrong_password_rejected(admin_client):
    response = admin_client.post("/admin/login", data={"password": "nope"})
    assert response.status_code == 401
    assert "Неверный пароль" in response.text


def test_login_and_logout(admin_client):
    assert login(admin_client).status_code == 303
    assert admin_client.get("/admin/applications").status_code == 200
    admin_client.post("/admin/logout")
    assert admin_client.get("/admin/applications", follow_redirects=False).status_code == 303


def test_login_rate_limited(admin_client):
    admin._failures.clear()
    for _ in range(admin.LOGIN_MAX_FAILURES):
        admin_client.post("/admin/login", data={"password": "nope"})
    assert admin_client.post("/admin/login", data={"password": PASSWORD}).status_code == 429
    admin._failures.clear()


def test_admin_disabled_without_password(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/admin/login").status_code == 503


def test_forged_cookie_rejected(admin_client):
    admin_client.cookies.set(admin.COOKIE, "9999999999.forged", path="/admin")
    assert admin_client.get("/admin/applications", follow_redirects=False).status_code == 303


# ---------- группа ----------

def test_group_connect_flow(admin_client, fake_bot):
    login(admin_client)
    assert "Не подключена" in admin_client.get("/admin/settings").text
    with session_scope() as session:
        app_settings.remember_pending_group(session, GROUP_ID, "Naomi Tours — демо", True)
    assert "Подключить" in admin_client.get("/admin/settings").text
    page = admin_client.post("/admin/group/connect")
    assert "Группа подключена" in page.text
    # У каждого актуального тура появилась тема.
    assert fake_bot.kinds().count("topic") >= 4
    with session_scope() as session:
        assert session.scalar(select(Tour).where(Tour.tour_code == "georgia_2027_03")).forum_topic_id == 77


def test_group_without_topics_not_connected(admin_client):
    login(admin_client)
    with session_scope() as session:
        app_settings.remember_pending_group(session, GROUP_ID, "Без тем", False)
    page = admin_client.post("/admin/group/connect")
    assert "не включены «Темы»" in page.text
    with session_scope() as session:
        assert app_settings.connected_group(session) is None


# ---------- заявки ----------

def test_approve_sends_join_request_invite(admin_client, fake_bot):
    login(admin_client)
    connect_group()
    app_id = add_application()
    page = admin_client.post(f"/admin/applications/{app_id}/approve")
    assert "приглашение отправлено" in page.text
    invite = next(call for call in fake_bot.calls if call[0] == "invite")
    assert invite[1] == GROUP_ID and invite[2]["creates_join_request"] is True
    message = next(call for call in fake_bot.calls if call[0] == "message")
    assert message[1] == 555 and "одобрена" in message[2]
    with session_scope() as session:
        stored = session.get(Application, app_id)
        assert stored.status == "approved" and stored.invite_link == "https://t.me/+testInvite"


def test_approve_without_group_asks_to_connect(admin_client, fake_bot):
    login(admin_client)
    app_id = add_application()
    page = admin_client.post(f"/admin/applications/{app_id}/approve")
    assert "подключите группу" in page.text
    assert fake_bot.calls == []
    with session_scope() as session:
        assert session.get(Application, app_id).status == "new"


def test_reject(admin_client, fake_bot):
    login(admin_client)
    app_id = add_application()
    page = admin_client.post(f"/admin/applications/{app_id}/reject")
    assert "Заявка отклонена" in page.text
    with session_scope() as session:
        assert session.get(Application, app_id).status == "rejected"


# ---------- туры ----------

TOUR_FORM = {
    "title": "Рождественский Кольмар", "destination": "Франция", "start_date": "2027-12-18",
    "end_date": "2027-12-19", "transport": "Автобус", "price_label": "199 €", "duration": "2 дня",
    "summary": "Ярмарка и старый город.", "program": "День 1: Выезд и ярмарка\nДень 2: Старый город",
    "included": "Проезд\nОтель", "extras": "Ужин", "listed": "on",
}


def test_add_tour_creates_topic_and_announcement(admin_client, fake_bot):
    login(admin_client)
    connect_group()
    fake_bot.calls.clear()
    page = admin_client.post("/admin/tours/new", data=TOUR_FORM)
    assert "Тур сохранён" in page.text
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.title == "Рождественский Кольмар"))
        assert tour.tour_code == "frantsiya_2027_12" and tour.source == "admin"
        assert tour.program[0] == {"title": "День 1", "text": "Выезд и ярмарка"}
        assert tour.forum_topic_id == 77 and tour.announcement_message_id == 101
    assert "topic" in fake_bot.kinds() and "message" in fake_bot.kinds()
    announcement = next(call for call in fake_bot.calls if call[0] == "message")
    assert announcement[1] == GROUP_ID and "Рождественский Кольмар" in announcement[2]
    # Тур сразу виден на сайте и доступен в боте по коду.
    assert "Рождественский Кольмар" in admin_client.get("/tours").text


def test_add_tour_validation(admin_client):
    login(admin_client)
    bad = {**TOUR_FORM, "end_date": "2027-12-01", "price_label": ""}
    page = admin_client.post("/admin/tours/new", data=bad)
    assert page.status_code == 400
    assert "Укажите цену" in page.text and "раньше даты начала" in page.text


def test_edit_tour_keeps_code_and_is_not_overwritten_by_seed(admin_client, admin_settings):
    login(admin_client)
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.tour_code == "georgia_2027_03"))
        tour_id = tour.id
    form = {**TOUR_FORM, "title": "Грузия — новое название", "destination": "Грузия",
            "start_date": "2027-03-20", "end_date": "2027-03-27"}
    admin_client.post(f"/admin/tours/{tour_id}/edit", data=form)
    # Перезапуск приложения (повторная загрузка seed) не возвращает старое название.
    with TestClient(create_app(admin_settings)):
        pass
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        assert tour.title == "Грузия — новое название" and tour.tour_code == "georgia_2027_03"


def test_photo_upload(admin_client, tmp_path, monkeypatch):
    from PIL import Image
    from app.services import tour_admin
    monkeypatch.setattr(tour_admin, "UPLOADS_DIR", tmp_path)
    login(admin_client)
    image_path = tmp_path / "p.png"
    Image.new("RGB", (2400, 1200), "orange").save(image_path)
    with open(image_path, "rb") as fh:
        admin_client.post("/admin/tours/new", data=TOUR_FORM, files=[("photos", ("p.png", fh, "image/png"))])
    saved = Image.open(tmp_path / "frantsiya_2027_12.jpg")
    assert max(saved.size) == tour_admin.PHOTO_MAX_SIDE
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.tour_code == "frantsiya_2027_12"))
        tour_id, cover = tour.id, tour.image
    small = tmp_path / "s.png"
    Image.new("RGB", (300, 200), "blue").save(small)
    with open(small, "rb") as a, open(small, "rb") as b:
        admin_client.post(f"/admin/tours/{tour_id}/edit", data=TOUR_FORM,
                          files=[("photos", ("a.png", a, "image/png")), ("photos", ("b.png", b, "image/png"))])
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        assert tour.image == cover and len(tour.gallery) == 2
        second = tour.gallery[0]
    admin_client.post(f"/admin/tours/{tour_id}/edit", data={**TOUR_FORM, "remove_photo": cover, "cover": second})
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        assert tour.image == second and cover not in tour.photos and len(tour.photos) == 2


# ---------- бот и группа ----------

def run(coro):
    return asyncio.run(coro)


def membership_event(status, is_forum=True):
    return SimpleNamespace(chat=SimpleNamespace(id=GROUP_ID, type="supergroup", title="Демо", is_forum=is_forum),
                           new_chat_member=SimpleNamespace(status=status))


def test_bot_added_to_group_becomes_pending(db):
    run(handlers.bot_membership_changed(membership_event("administrator")))
    with session_scope() as session:
        assert app_settings.pending_group(session).chat_id == GROUP_ID
        assert app_settings.connected_group(session) is None
    run(handlers.bot_membership_changed(membership_event("left")))
    with session_scope() as session:
        assert app_settings.pending_group(session) is None


def join_request_event(user_id):
    return SimpleNamespace(chat=SimpleNamespace(id=GROUP_ID), from_user=SimpleNamespace(id=user_id),
                           approve=AsyncMock(), decline=AsyncMock())


def test_join_request_only_for_approved(db):
    connect_group()
    add_application(user_id=555, status="approved")
    add_application(user_id=777, status="new")
    bot = SimpleNamespace(send_message=AsyncMock())

    approved = join_request_event(555)
    run(handlers.join_request(approved, bot))
    approved.approve.assert_awaited_once()
    bot.send_message.assert_awaited_once()

    stranger = join_request_event(777)
    run(handlers.join_request(stranger, bot))
    stranger.decline.assert_awaited_once()
    stranger.approve.assert_not_called()


def test_topic_link():
    from app.services.telegram_group import topic_link
    assert topic_link(GROUP_ID, 77) == "https://t.me/c/1234567890/77"
    assert topic_link(GROUP_ID, None) is None


# ---------- автопубликация сайта ----------

def test_publish_pushes_rebuilt_site(tmp_path, settings, db, monkeypatch):
    import subprocess

    def git(*args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    for key, value in [("user.name", "test"), ("user.email", "test@example.com")]:
        git("config", key, value, cwd=work)
    (work / "README.md").write_text("x", encoding="utf-8")
    git("add", "-A", cwd=work)
    git("commit", "-qm", "init", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    git("branch", "--set-upstream-to=origin/main", cwd=work)

    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("BOT_USERNAME", settings.bot_username)
    site_settings = replace(settings, site_repo_dir=str(work), site_pages_base_path="/naomi-tours-demo")
    assert publisher.publish_now(site_settings) == "published"
    log = subprocess.run(["git", "log", "--oneline", "origin/main"], cwd=work, capture_output=True, text=True, encoding="utf-8")
    assert "Обновление туров" in log.stdout
    assert (work / "docs" / "tours" / "georgia_2027_03" / "index.html").exists()
    assert publisher.publish_now(site_settings) == "nothing"
    assert publisher.last_status()[1] == "nothing"


@pytest.mark.parametrize(("code", "transport"), [
    ("georgia_2027_03", "Авиа (Wizz Air)"),
    ("andalusia_2027_03", "Авиа (Ryanair)"),
])
def test_edit_keeps_original_transport(admin_client, code, transport):
    """C1: правка цены не должна сбрасывать транспорт «Авиа (…)» на «Автобус»."""
    login(admin_client)
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.tour_code == code))
        tour_id, start, end = tour.id, tour.start_date.isoformat(), tour.end_date.isoformat()
        assert tour.transport == transport
    page = admin_client.get(f"/admin/tours/{tour_id}/edit").text
    assert f"<option selected>{transport}</option>" in page
    assert "<option selected>Автобус</option>" not in page
    form = {**TOUR_FORM, "title": "Тур", "destination": "Страна", "start_date": start, "end_date": end,
            "transport": transport, "price_label": "999 €"}
    assert "Тур сохранён" in admin_client.post(f"/admin/tours/{tour_id}/edit", data=form).text
    with session_scope() as session:
        saved = session.get(Tour, tour_id)
        assert saved.transport == transport and saved.price_label == "999 €"


def test_unknown_transport_rejected_for_new_tour(admin_client):
    login(admin_client)
    page = admin_client.post("/admin/tours/new", data={**TOUR_FORM, "transport": "Корабль"})
    assert page.status_code == 400 and "Выберите транспорт" in page.text


# ---------- эксплуатационная готовность ----------

def _tour_id(code):
    with session_scope() as session:
        return session.scalar(select(Tour.id).where(Tour.tour_code == code))


def test_admin_without_bot_token_gives_clear_messages(admin_settings, monkeypatch):
    """W4: без BOT_TOKEN — понятные сообщения вместо 500, данные сохраняются."""
    monkeypatch.setattr(publisher, "publish_in_background", lambda settings: False)
    no_token = replace(admin_settings, bot_token="")
    with TestClient(create_app(no_token)) as client:
        login(client)
        connect_group()
        app_id = add_application()
        page = client.post(f"/admin/applications/{app_id}/approve")
        assert page.status_code == 200 and "Бот не настроен" in page.text
        with session_scope() as session:
            assert session.get(Application, app_id).status == "new"
        assert "Тур сохранён" in client.post("/admin/tours/new", data=TOUR_FORM).text
        rejected = client.post(f"/admin/applications/{app_id}/reject")
        assert "Заявка отклонена" in rejected.text and "бот не настроен" in rejected.text


def test_foreign_origin_post_rejected(admin_client):
    login(admin_client)
    app_id = add_application()
    response = admin_client.post(f"/admin/applications/{app_id}/reject",
                                 headers={"origin": "https://evil.example"})
    assert response.status_code == 403
    with session_scope() as session:
        assert session.get(Application, app_id).status == "new"


def test_x_real_ip_trusted_only_from_gateway():
    def request(client_host, real_ip):
        return SimpleNamespace(client=SimpleNamespace(host=client_host), headers={"x-real-ip": real_ip})
    assert admin._client_ip(request("172.18.0.5", "203.0.113.9")) == "203.0.113.9"  # общий шлюз
    assert admin._client_ip(request("198.51.100.7", "1.2.3.4")) == "198.51.100.7"  # подделка в обход


def test_approve_started_tour_needs_explicit_confirm(admin_client, fake_bot, monkeypatch):
    from datetime import date
    from app.services import tours as tour_service
    login(admin_client)
    connect_group()
    app_id = add_application()
    monkeypatch.setattr(tour_service, "current_date", lambda: date(2027, 3, 21))  # Грузия идёт
    page = admin_client.get("/admin/applications").text
    assert "Тур уже начался" in page and "Одобрить всё равно" in page
    first = admin_client.post(f"/admin/applications/{app_id}/approve")
    assert "Одобрить всё равно" in first.text and fake_bot.calls == []
    admin_client.post(f"/admin/applications/{app_id}/approve", data={"confirm": "1"})
    with session_scope() as session:
        assert session.get(Application, app_id).status == "approved"


class BlockedUserBot(FakeBot):
    async def send_message(self, chat_id, text, **kwargs):
        from aiogram.exceptions import TelegramForbiddenError
        raise TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user")


def test_failed_delivery_keeps_status_and_reuses_link(admin_settings, monkeypatch):
    monkeypatch.setattr(publisher, "publish_in_background", lambda settings: False)
    app = create_app(admin_settings)
    bots = [BlockedUserBot(), FakeBot()]

    async def bot_override():
        yield bots[0]

    app.dependency_overrides[admin.get_bot] = bot_override
    with TestClient(app) as client:
        login(client)
        connect_group()
        app_id = add_application()
        page = client.post(f"/admin/applications/{app_id}/approve")
        assert "заблокировал бота" in page.text
        with session_scope() as session:
            stored = session.get(Application, app_id)
            assert stored.status == "new" and stored.invite_link == "https://t.me/+testInvite"
        bots[0] = bots[1]
        client.post(f"/admin/applications/{app_id}/approve")
    assert "invite" not in bots[1].kinds()  # вторая попытка — та же ссылка, новая не создаётся
    with session_scope() as session:
        assert session.get(Application, app_id).status == "approved"


def test_resend_invite_until_joined(admin_client, fake_bot):
    login(admin_client)
    connect_group()
    app_id = add_application(status="approved")
    with session_scope() as session:
        session.get(Application, app_id).invite_link = "https://t.me/+old"
    page = admin_client.get("/admin/applications").text
    assert "ещё не вступил" in page and "Отправить приглашение ещё раз" in page
    assert "Приглашение отправлено ещё раз" in admin_client.post(f"/admin/applications/{app_id}/resend").text
    assert [k for k in fake_bot.kinds() if k != "member"] == ["message"]
    asyncio.run(handlers.join_request(join_request_event(555), SimpleNamespace(send_message=AsyncMock())))
    page = admin_client.get("/admin/applications").text
    assert "В группе" in page and "Отправить приглашение ещё раз" not in page


def test_edit_keeps_fields_not_in_form(admin_client):
    login(admin_client)
    tour_id = _tour_id("andalusia_2027_03")
    with session_scope() as session:
        before = session.get(Tour, tour_id)
        kept = (before.prices, before.logistics, before.route, before.notes, before.image)
    form = {**TOUR_FORM, "title": before.title, "destination": "Испания", "start_date": "2027-03-04",
            "end_date": "2027-03-07", "transport": "Авиа (Ryanair)"}
    admin_client.post(f"/admin/tours/{tour_id}/edit", data=form)
    with session_scope() as session:
        after = session.get(Tour, tour_id)
        assert (after.prices, after.logistics, after.route, after.notes, after.image) == kept


def test_topic_renamed_when_dates_change(admin_client, fake_bot):
    login(admin_client)
    connect_group()
    tour_id = _tour_id("lloret_2027_06")
    with session_scope() as session:
        session.get(Tour, tour_id).forum_topic_id = 55
    fake_bot.calls.clear()
    base_form = {**TOUR_FORM, "title": "Испания на море", "destination": "Испания", "transport": "Автобус",
                 "start_date": "2027-06-28", "end_date": "2027-07-08"}
    admin_client.post(f"/admin/tours/{tour_id}/edit", data=base_form)
    fake_bot.calls.clear()
    admin_client.post(f"/admin/tours/{tour_id}/edit", data=base_form)  # без изменений — без запросов
    assert fake_bot.calls == []
    admin_client.post(f"/admin/tours/{tour_id}/edit", data={**base_form, "end_date": "2027-07-09"})
    assert [c[0] for c in fake_bot.calls] == ["rename"] and fake_bot.calls[0][2] == "Испания на море · 28.06–09.07"


def test_announce_when_hidden_tour_is_published_not_on_regular_edit(admin_client, fake_bot):
    login(admin_client)
    connect_group()
    fake_bot.calls.clear()
    hidden = {**TOUR_FORM}
    hidden.pop("listed")
    admin_client.post("/admin/tours/new", data=hidden)  # скрытый — ни темы, ни анонса
    assert fake_bot.calls == []
    tour_id = _tour_id("frantsiya_2027_12")
    admin_client.post(f"/admin/tours/{tour_id}/edit", data=TOUR_FORM)  # открыли — тема и анонс
    assert sorted(fake_bot.kinds()) == ["message", "topic"]
    fake_bot.calls.clear()
    admin_client.post(f"/admin/tours/{tour_id}/edit", data={**TOUR_FORM, "price_label": "209 €"})
    assert fake_bot.calls == []  # правка видимого тура анонс не повторяет


def test_tours_page_separates_running_and_finished(admin_client, monkeypatch):
    from datetime import date
    from app.services import tours as tour_service
    login(admin_client)
    monkeypatch.setattr(tour_service, "current_date", lambda: date(2027, 3, 22))
    page = admin_client.get("/admin/tours").text
    running = page.split("Идут сейчас")[1].split("Завершённые")[0]
    assert "Грузия — авиатур" in running
    finished = page.split("Завершённые")[1]
    assert "Южная Испания" in finished


# ---------- бот: дубли ----------

def test_bot_does_not_create_duplicate_application(db, settings):
    from tests.test_bot import make_callback, make_message, make_state, last_text, run as run_bot
    add_application(tour_code="georgia_2027_03", user_id=555, status="new")
    callback = make_callback(f"apply:{_tour_id('georgia_2027_03')}")
    state = make_state()
    run_bot(handlers.apply_start(callback, state, settings))
    assert "уже оставили заявку" in last_text(callback.message)
    assert run_bot(state.get_state()) is None


def test_double_confirm_creates_single_application(db, settings):
    from tests.test_bot import make_callback, make_message, make_state
    state = make_state()

    async def flow():
        await handlers.apply_start(make_callback(f"apply:{_tour_id('lloret_2027_06')}"), state, settings)
        await handlers.process_name(make_message("Анна"), state)
        await handlers.skip_comment(make_callback(handlers.SKIP_COMMENT), state, settings)
        bot = SimpleNamespace(send_message=AsyncMock())
        await asyncio.gather(handlers.confirm_application(make_callback(handlers.CONFIRM), state, bot, settings),
                             handlers.confirm_application(make_callback(handlers.CONFIRM), state, bot, settings))

    asyncio.run(flow())
    with session_scope() as session:
        assert len(list(session.scalars(select(Application)))) == 1


def test_tour_date_in_past_is_rejected_but_old_tour_stays_editable(admin_client):
    login(admin_client)
    page = admin_client.post("/admin/tours/new", data={**TOUR_FORM, "start_date": "2020-05-01",
                                                       "end_date": "2020-05-02"})
    assert "Дата начала уже наступила" in page.text
    with session_scope() as session:
        assert session.scalar(select(Tour).where(Tour.title == TOUR_FORM["title"])) is None
        finished = session.scalar(select(Tour).where(Tour.tour_code == "burgundy_2026_11"))
        finished_id, start, end = finished.id, finished.start_date, finished.end_date
    # Прошедший тур можно поправить, не меняя дату.
    page = admin_client.post(f"/admin/tours/{finished_id}/edit", data={
        **TOUR_FORM, "title": "Бургундия (архив)", "start_date": start.isoformat(), "end_date": end.isoformat()})
    assert "Тур сохранён" in page.text


def test_job_failures_are_shown_to_admin(admin_client):
    login(admin_client)
    with session_scope() as session:
        app_settings.set_value(session, app_settings.BACKUP_STATUS, "2026-12-09T02:30:00|failed|disk full")
    html = admin_client.get("/admin/applications").text
    assert "Копия данных: ошибка 09.12.2026 02:30: disk full" in html


def test_topic_names_are_short():
    from datetime import date
    from app.services.telegram_group import topic_name
    tour = Tour(title="Хорватия: 8 дней на Истрии", start_date=date(2027, 6, 27), end_date=date(2027, 7, 6))
    assert topic_name(tour) == "Хорватия · 27.06–06.07"
    tour = Tour(title="Авиа — Южная Испания (Андалусия)", start_date=date(2027, 3, 4), end_date=date(2027, 3, 7))
    assert topic_name(tour) == "Южная Испания · 04–07.03"
    tour = Tour(title="Рождественский Эрфурт", start_date=date(2026, 12, 13), end_date=date(2026, 12, 13))
    assert topic_name(tour) == "Рождественский Эрфурт · 13.12"


# ---------- тур на сайте → тур в группе (group_sync) ----------

def test_group_sync_publishes_every_visible_tour_once(admin_client, admin_settings, fake_bot, monkeypatch):
    from app.services import group_sync
    from app.services import tours as tour_service
    monkeypatch.setattr(group_sync, "PAUSE_BETWEEN_TOURS", 0)
    connect_group()
    today = tour_service.current_date()
    published = asyncio.run(group_sync.sync_all(fake_bot, admin_settings))
    with session_scope() as session:
        tours = list(session.scalars(select(Tour)))
        visible = {t.tour_code for t in tours if t.listed and t.is_public(today)}
        assert set(published) == visible and "bamberg_2026_12" not in published  # скрытый — нет
        assert all(t.forum_topic_id and t.announcement_message_id for t in tours if t.tour_code in visible)
    assert fake_bot.kinds().count("topic") == len(visible)
    assert asyncio.run(group_sync.sync_all(fake_bot, admin_settings)) == []  # повторно ничего не публикуется


def test_group_sync_needs_connected_group(admin_client, admin_settings, fake_bot):
    from app.services import group_sync
    assert asyncio.run(group_sync.sync_all(fake_bot, admin_settings)) == []
    assert fake_bot.calls == []


def test_group_sync_claim_prevents_duplicates(admin_client):
    from datetime import datetime, timedelta
    from app.services import group_sync
    now = datetime(2026, 12, 9, 12, 0)
    assert group_sync.claim(1, now) is True
    assert group_sync.claim(1, now + timedelta(seconds=30)) is False  # другой процесс уже публикует
    assert group_sync.claim(1, now + timedelta(minutes=5)) is True  # зависшая метка устарела
    group_sync.release(1)
    assert group_sync.claim(1, now) is True


def test_group_sync_retries_only_failed_announcement(admin_client, admin_settings, fake_bot, monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    from app.services import group_sync
    connect_group()
    with session_scope() as session:
        tour_id = session.scalar(select(Tour.id).where(Tour.tour_code == "georgia_2027_03"))

    async def broken_send(*args, **kwargs):
        raise TelegramNetworkError(method=None, message="Telegram недоступен")

    monkeypatch.setattr(fake_bot, "send_message", broken_send)
    assert asyncio.run(group_sync.publish_tour(fake_bot, tour_id, admin_settings)) is False
    with session_scope() as session:
        tour = session.get(Tour, tour_id)
        assert tour.forum_topic_id == 77 and tour.announcement_message_id is None  # тема сохранена
    monkeypatch.undo()
    fake_bot.calls.clear()
    assert asyncio.run(group_sync.publish_tour(fake_bot, tour_id, admin_settings)) is True
    assert fake_bot.kinds() == ["message"]  # вторая тема не создаётся


def test_member_already_in_group_is_marked_joined(admin_client, fake_bot):
    """Владелец уже в группе и запрос на вступление не присылает — статус всё равно обновляется."""
    connect_group()
    application_id = add_application(user_id=555, status="approved")
    other_id = add_application(tour_code="lisbon_2027_01", user_id=777, status="approved")
    fake_bot.members = {555}
    login(admin_client)
    page = admin_client.get("/admin/applications")
    assert page.status_code == 200
    with session_scope() as session:
        assert session.get(Application, application_id).joined_at is not None
        assert session.get(Application, other_id).joined_at is None


# ---------- настройки: уведомления администратору ----------

def test_admin_links_telegram_by_one_time_code(admin_client, admin_settings):
    from app.services import admin_contacts
    login(admin_client)
    page = admin_client.get("/admin/settings")
    assert page.status_code == 200 and "/admin " in page.text
    with session_scope() as session:
        code = admin_contacts.link_code(session)
        assert admin_contacts.link(session, "wrong", 1, "X", None) is False
        assert admin_contacts.link(session, code, 4242, "Ирина", "irina") is True
        assert admin_contacts.link(session, code, 5555, "Чужой", None) is False  # код одноразовый
        assert [r["id"] for r in admin_contacts.recipients(session)] == [4242]
    assert "Ирина" in admin_client.get("/admin/settings").text
    admin_client.post("/admin/settings-admins/4242/remove")
    with session_scope() as session:
        assert admin_contacts.recipients(session) == []


def test_new_application_notifies_linked_admins(admin_client, admin_settings, fake_bot):
    from app.services import admin_contacts
    with session_scope() as session:
        admin_contacts.link(session, admin_contacts.link_code(session), 4242, "Ирина", None)
        tour = session.scalar(select(Tour).where(Tour.tour_code == "georgia_2027_03"))
        application = Application(tour_id=tour.id, name="Анна", comment="", telegram_user_id=1)
        session.add(application)
        session.flush()
        session.expunge_all()
    assert asyncio.run(handlers.notify_admin(fake_bot, admin_settings, application, tour)) is True
    assert [c[1] for c in fake_bot.calls if c[0] == "message"] == [4242]


def test_dashboard_application_page_and_people(admin_client):
    login(admin_client)
    app_id = add_application()
    with session_scope() as session:
        stored = session.get(Application, app_id)
        stored.phone, stored.people, stored.children, stored.rooms = "+49 151 2345678", 3, 1, 2
    home = admin_client.get("/admin/")
    assert home.status_code == 200 and "Новые заявки" in home.text and f"/admin/applications/{app_id}" in home.text
    detail = admin_client.get(f"/admin/applications/{app_id}").text
    assert "+49 151 2345678" in detail and "3 чел., из них детей: 1" in detail and "Нас двое" in detail
    people = admin_client.get("/admin/people").text
    assert "Анна" in people and "/admin/people/tg555" in people
    assert "Грузия" in admin_client.get("/admin/people/tg555").text


def test_settings_save_contacts_and_toggles(admin_client, settings, db):
    from app.services import site_options
    login(admin_client)
    assert admin_client.get("/admin/settings").status_code == 200
    admin_client.post("/admin/settings/contacts", data={"organizer_name": "Ирина", "organizer_phone": "+49 1",
                                                       "organizer_email": "a@b.de", "organizer_telegram": "@irina",
                                                       "organizer_about": ""})
    admin_client.post("/admin/settings/form", data={"ask_phone": "1"})  # остальные выключены
    with session_scope() as session:
        values = site_options.get_all(session)
    assert values["organizer_telegram"] == "irina" and values["ask_rooms"] == "0" and values["ask_phone"] == "1"
    assert "Ирина" in admin_client.get("/about").text


def test_person_card_paid_note_and_info_request(admin_client, fake_bot):
    login(admin_client)
    rejected_id = add_application(user_id=556, status="rejected")
    admin_client.post(f"/admin/applications/{rejected_id}/paid")
    with session_scope() as session:
        assert session.get(Application, rejected_id).paid is False  # отклонённую оплатить нельзя
    app_id = add_application(status="approved")
    admin_client.post("/admin/people/tg555", data={"name": "Анна П.", "phone": "+49 1", "email": "",
                                                    "city": "Майнц", "notes": "Любит первые ряды"})
    page = admin_client.get("/admin/people/tg555").text
    assert "Анна П." in page and "Любит первые ряды" in page and "ID 555" not in page
    admin_client.post(f"/admin/applications/{app_id}/paid")
    admin_client.post(f"/admin/applications/{app_id}/note", data={"admin_note": "Оплата наличными"})
    with session_scope() as session:
        stored = session.get(Application, app_id)
        assert stored.paid is True and stored.admin_note == "Оплата наличными"
    detail = admin_client.get(f"/admin/applications/{app_id}").text
    assert "Запросить недостающее" in detail
    admin_client.post(f"/admin/applications/{app_id}/request-info")
    sent = [c for c in fake_bot.calls if c[0] == "message"]
    assert sent and "телефон" in sent[-1][2] and "сколько номеров" in sent[-1][2]


def test_tours_page_counts_and_quick_hide(admin_client):
    login(admin_client)
    add_application()
    page = admin_client.get("/admin/tours").text
    assert "Заявок" in page and "/admin/applications?tour=" in page
    with session_scope() as session:
        tour_id = session.scalar(select(Tour.id).where(Tour.tour_code == "georgia_2027_03"))
    admin_client.post(f"/admin/tours/{tour_id}/listed")
    with session_scope() as session:
        assert session.get(Tour, tour_id).listed is False
    filtered = admin_client.get(f"/admin/applications?tour={tour_id}").text
    assert "Грузия" in filtered and "все туры" in filtered


def test_message_person_via_bot(admin_client, fake_bot):
    login(admin_client)
    app_id = add_application()
    page = admin_client.get(f"/admin/applications/{app_id}").text
    assert "Написать через бота" in page and "https://t.me/anna" in page
    admin_client.post(f"/admin/applications/{app_id}/message", data={"text": "Есть одноместный номер"})
    sent = [c for c in fake_bot.calls if c[0] == "message"]
    assert sent and sent[-1][1] == 555 and "Есть одноместный номер" in sent[-1][2]


def test_payment_states_and_payment_text_in_invite(admin_client, fake_bot):
    login(admin_client)
    app_id = add_application(status="approved")
    admin_client.post(f"/admin/applications/{app_id}/paid", data={"payment": "deposit"})
    with session_scope() as session:
        stored = session.get(Application, app_id)
        assert stored.payment == "deposit" and stored.paid is False
    admin_client.post(f"/admin/applications/{app_id}/paid", data={"payment": "full"})
    with session_scope() as session:
        assert session.get(Application, app_id).payment == "full"
    admin_client.post(f"/admin/applications/{app_id}/paid", data={"payment": "none"})
    with session_scope() as session:
        assert session.get(Application, app_id).payment == "none"

    from app.services import telegram_group
    admin_client.post("/admin/settings/payment", data={"payment_info": "Предоплату обсудим лично"})
    with session_scope() as session:
        tour = session.scalar(select(Tour).where(Tour.tour_code == "georgia_2027_03"))
        text = telegram_group.invite_text(tour)
    assert "Оплата" in text and "Предоплату обсудим лично" in text
    admin_client.post("/admin/settings/payment", data={"payment_info": ""})
    with session_scope() as session:
        assert "Оплата" not in telegram_group.invite_text(session.scalar(select(Tour)))
