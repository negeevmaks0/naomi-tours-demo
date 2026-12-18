"""Публичные страницы: главная, каталог, страница тура, «Как записаться», «О нас»."""
from __future__ import annotations

import zlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import STATIC_DIR, Settings
from app.database import SessionLocal
from app.services import site_sections
from app.services import tours as tour_service

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Оттенок фона-заглушки для направлений без фото. Известным странам — подобранный цвет,
# остальным — стабильный оттенок из названия, чтобы у каждой страны был свой фон.
DESTINATION_HUES = {"Испания": 18, "Грузия": 345, "Португалия": 195, "Франция": 275}


def destination_hue(destination: str) -> int:
    if destination in DESTINATION_HUES:
        return DESTINATION_HUES[destination]
    return zlib.crc32(destination.encode("utf-8")) % 360


templates.env.globals["format_date_range"] = tour_service.format_date_range
templates.env.globals["destination_hue"] = destination_hue
templates.env.globals["tour_kinds"] = site_sections.kinds


def route_in_subtitle(tour) -> bool:
    """Маршрут уже перечислен в подзаголовке — бейджи маршрута были бы повтором."""
    subtitle = (tour.subtitle or "").lower()
    return bool(subtitle) and all(point.lower() in subtitle for point in tour.route)


templates.env.globals["route_in_subtitle"] = route_in_subtitle

router = APIRouter()

HOME_TOURS_LIMIT = 6
HOME_HERO = "images/hero/mainz-bridge.jpg"
SORT_OPTIONS = {"nearest": "Сначала ближайшие", "latest": "Сначала поздние"}


def configure_templates(settings: Settings) -> None:
    """Пути сайта зависят от префикса (GitHub Pages) и режима статической сборки."""
    base = settings.base_path

    def static_url(path: str) -> str:
        url = f"{base}/static/{path}"
        if path.endswith((".css", ".js")):  # новая версия стилей подхватывается без очистки кэша
            try:
                url += f"?v={int((STATIC_DIR / path).stat().st_mtime)}"
            except OSError:
                pass
        return url

    def sort_url(sort: str) -> str:
        if settings.static_site:
            return f"{base}/tours/latest/" if sort == "latest" else f"{base}/tours/"
        return f"{base}/tours?sort=latest" if sort == "latest" else f"{base}/tours"

    def public_static_url(path: str) -> str | None:
        """Абсолютная ссылка на файл для превью в мессенджерах; None, если сайт открыт только локально."""
        if not settings.site_is_public:
            return None
        return f"{settings.site_base_url.rstrip('/')}/static/{path}"

    def canonical_url(path: str) -> str | None:
        """Полный адрес страницы на публичном сайте (со схемой и доменом), без параметров и с «/» в конце."""
        if not settings.site_is_public:
            return None
        if settings.base_path and path.startswith(settings.base_path):
            path = path[len(settings.base_path):]
        path = path.strip("/")
        return f"{settings.site_base_url.rstrip('/')}/{path + '/' if path else ''}"

    templates.env.globals.update(
        base=base, static_url=static_url, sort_url=sort_url, organizer=_organizer(settings),
        canonical_url=canonical_url,
        public_static_url=public_static_url, footer_destinations=_footer_destinations,
        footer_bot_link=f"https://t.me/{settings.bot_username}" if settings.bot_username else None,
    )


def _footer_destinations() -> list:
    """Направления для подвала — из актуальных туров (страна, число, ближайший тур)."""
    with SessionLocal() as session:
        return site_sections.destinations(tour_service.list_public_tours(session, tour_service.current_date()))[:6]


class _LiveOrganizer:
    """Контакты организатора для шаблонов: читаются при каждой отрисовке (меняются в «Настройках»)."""

    def __init__(self, settings: Settings):
        self._settings = settings

    def _current(self):
        from app.services import site_options
        return site_options.organizer(self._settings.organizer_name, self._settings.organizer_contact)

    def __bool__(self) -> bool:
        return bool(self._current())

    def __getattr__(self, name: str):
        return getattr(self._current(), name)


def _organizer(settings: Settings) -> _LiveOrganizer:
    return _LiveOrganizer(settings)


def render_not_found(request: Request, kind: str = "page"):
    """kind: page — неизвестный адрес, tour — неизвестный тур, started — тур идёт, finished — завершился."""
    return templates.TemplateResponse(request, "not_found.html", {"kind": kind}, status_code=404)


def get_session() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def get_today() -> date:
    return tour_service.current_date()


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    session: Session = Depends(get_session),
    today: date = Depends(get_today),
):
    tours = tour_service.list_public_tours(session, today)
    return templates.TemplateResponse(
        request,
        "index.html",
        {"tours": tours[:HOME_TOURS_LIMIT], "total": len(tours), "active": "home",
         "calendar": site_sections.calendar(tours), "destinations": site_sections.destinations(tours),
         "formats": site_sections.formats(tours), "stats": site_sections.stats(tours),
         "bot_link": _bot_link(request),
         "hero_image": HOME_HERO,
         # «Ближайший выезд» — ближайший тур с фото: карточка без фото в первом экране выглядит пустой.
         "next_tour": next((t for t in tours if t.image), tours[0] if tours else None)},
    )


@router.get("/tours", response_class=HTMLResponse)
def catalog(
    request: Request,
    sort: str = "nearest",
    session: Session = Depends(get_session),
    today: date = Depends(get_today),
):
    if sort not in SORT_OPTIONS:
        sort = "nearest"
    tours = tour_service.list_public_tours(session, today)
    if sort == "latest":
        tours.reverse()
    return templates.TemplateResponse(
        request,
        "catalog.html",
        {"tours": tours, "sort": sort, "sort_options": SORT_OPTIONS, "active": "tours",
         "formats": [f for f in site_sections.formats(tours) if f.count],
         "countries": site_sections.destinations(tours), "months": site_sections.month_options(tours)},
    )


@router.get("/tours/{tour_code}", response_class=HTMLResponse)
def tour_detail(
    tour_code: str,
    request: Request,
    session: Session = Depends(get_session),
    today: date = Depends(get_today),
    settings: Settings = Depends(get_app_settings),
):
    lookup = tour_service.find_public_tour(session, tour_code, today)
    if lookup.status is not tour_service.LookupStatus.OK:
        if lookup.status is tour_service.LookupStatus.UNAVAILABLE:
            kind = "finished" if lookup.tour.is_finished(today) else "started"
            return render_not_found(request, kind)
        return render_not_found(request, "tour")
    tour = lookup.tour
    start_link = tour_service.build_start_link(settings.bot_username, tour.tour_code)
    return templates.TemplateResponse(
        request, "tour.html", {"tour": tour, "start_link": start_link, "active": "tours"}
    )


@router.get("/how", response_class=HTMLResponse)
def how_to_apply(request: Request, settings: Settings = Depends(get_app_settings)):
    return templates.TemplateResponse(request, "how.html", {"bot_link": _bot_link(request), "active": "how"})


def _bot_link(request: Request) -> str | None:
    settings = request.app.state.settings
    return f"https://t.me/{settings.bot_username}" if settings.bot_username else None


@router.get("/about", response_class=HTMLResponse)
def about(request: Request, session: Session = Depends(get_session), today: date = Depends(get_today)):
    tours = tour_service.list_public_tours(session, today)
    by_country: dict[str, list] = {}
    for tour in tours:
        by_country.setdefault(tour.destination or "Другое", []).append(tour)
    return templates.TemplateResponse(request, "about.html", {
        "active": "about", "stats": site_sections.stats(tours), "formats": site_sections.formats(tours),
        "by_country": sorted(by_country.items(), key=lambda item: -len(item[1])), "bot_link": _bot_link(request)})


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
