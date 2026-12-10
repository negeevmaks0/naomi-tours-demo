"""Данные для разделов сайта, собранные из туров (ничего не выдумывается — только то, что есть в каталоге)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from app.models import Tour

_MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь",
           "Октябрь", "Ноябрь", "Декабрь")


@dataclass
class Format:
    key: str
    title: str
    text: str
    count: int


def calendar(tours: list[Tour]) -> list[tuple[str, list[Tour]]]:
    """Туры по месяцам выезда: [("Декабрь 2026", [...]), ...]."""
    months: dict[tuple[int, int], list[Tour]] = {}
    for tour in tours:
        months.setdefault((tour.start_date.year, tour.start_date.month), []).append(tour)
    return [(f"{_MONTHS[m - 1]} {y}", items) for (y, m), items in sorted(months.items())]


def month_options(tours: list[Tour]) -> list[tuple[str, str]]:
    """[("2027-03", "Март 2027"), ...] — месяцы, в которые есть выезды."""
    keys = sorted({(t.start_date.year, t.start_date.month) for t in tours})
    return [(f"{y}-{m:02d}", f"{_MONTHS[m - 1]} {y}") for y, m in keys]


def destinations(tours: list[Tour]) -> list[tuple[str, int, Tour]]:
    """(страна, число туров, ближайший тур) — если тур один, ссылка ведёт прямо на него."""
    counts = Counter(t.destination for t in tours if t.destination)
    first = {}
    for tour in sorted(tours, key=lambda t: t.start_date):
        first.setdefault(tour.destination, tour)
    return sorted(((c, n, first[c]) for c, n in counts.items()), key=lambda item: (-item[1], item[0]))


def _is_sea(tour: Tour) -> bool:
    return "море" in f"{tour.title} {tour.subtitle}".lower()


def kinds(tour: Tour) -> list[str]:
    """Форматы тура для фильтра каталога: plane / bus / wave (морской тур может быть и автобусным)."""
    transport = (tour.transport or "").lower()
    result = []
    if "авиа" in transport:
        result.append("plane")
    if "автобус" in transport:
        result.append("bus")
    if _is_sea(tour):
        result.append("wave")
    return result


def formats(tours: list[Tour]) -> list[Format]:
    def count(key: str) -> int:
        return sum(1 for t in tours if key in kinds(t))
    return [Format("plane", "Авиатуры", "Перелёт и экскурсии на месте.", count("plane")),
            Format("bus", "Автобусные туры", "Поездки выходного дня и длинные маршруты.", count("bus")),
            Format("wave", "Отдых на море", "Отель у моря и экскурсии по желанию.", count("wave"))]


def stats(tours: list[Tour]) -> dict[str, int]:
    return {"tours": len(tours), "countries": len({t.destination for t in tours if t.destination}),
            "months": len({(t.start_date.year, t.start_date.month) for t in tours})}
