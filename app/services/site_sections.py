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


def destinations(tours: list[Tour]) -> list[tuple[str, int]]:
    counts = Counter(t.destination for t in tours if t.destination)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _is_sea(tour: Tour) -> bool:
    return "море" in f"{tour.title} {tour.subtitle}".lower()


def formats(tours: list[Tour]) -> list[Format]:
    air = sum(1 for t in tours if "авиа" in (t.transport or "").lower())
    bus = sum(1 for t in tours if "автобус" in (t.transport or "").lower() and not _is_sea(t))
    sea = sum(1 for t in tours if _is_sea(t))
    return [Format("plane", "Авиатуры", "Перелёт и экскурсии на месте.", air),
            Format("bus", "Автобусные туры", "Поездки выходного дня и длинные маршруты.", bus),
            Format("wave", "Отдых на море", "Отель у моря и экскурсии по желанию.", sea)]


def stats(tours: list[Tour]) -> dict[str, int]:
    return {"tours": len(tours), "countries": len({t.destination for t in tours if t.destination}),
            "months": len({(t.start_date.year, t.start_date.month) for t in tours})}
