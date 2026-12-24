# Naomi Tours

Website für Gruppenreisen ab Frankfurt und Mainz mit Telegram-Bot und Verwaltung (Demo, Oberfläche auf Russisch).

**Ansehen: https://negeevmaks0.github.io/naomi-tours-demo/**

| Startseite | Alle Reisen |
|---|---|
| ![Startseite](bilder/startseite.jpg) | ![Alle Reisen](bilder/katalog.jpg) |

| Reiseseite | Am Handy |
|---|---|
| ![Reiseseite](bilder/tour.jpg) | <img src="bilder/handy.jpg" alt="Startseite am Handy" width="240"> |

## Was die Anwendung macht

- **Katalog** mit Filter nach Art, Land und Monat, vergangene Reisen verschwinden von selbst
- **Anfrage über Telegram:** Der Bot kennt die gewählte Reise und speichert die Anfrage
- **Verwaltung** für Reisen, Fotos und Anfragen
- **Automatisch veröffentlicht:** Nach einer Änderung in der Verwaltung baut der Server die Seiten neu

## Technik

Python, FastAPI, SQLAlchemy, SQLite, Jinja2, aiogram, Docker Compose, Pytest

## Hinweise

Das ist ein kommerzielles Projekt. Der Quellcode ist deshalb nicht öffentlich, im Gespräch zeige ich ihn gern.
Im Ordner `docs` liegen nur die fertigen Seiten. Eine Anfrage ist keine Buchung.

---

**In English:** website for group trips with a Telegram bot and a back office (FastAPI, SQLAlchemy, aiogram, Docker).
This is a commercial project, so the source code is not public. The `docs` folder only contains the generated pages.

© Maksym Neheiev. Alle Rechte vorbehalten.
