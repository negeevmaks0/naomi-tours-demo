"""Резервные копии базы SQLite.

    python -m app.backup                 # сделать копию сейчас
    python -m app.backup --daily         # копия каждый день в 02:30 (сервис backup в docker-compose)
    python -m app.backup --check FILE    # проверить целостность копии
    python -m app.backup --restore FILE  # восстановить базу из копии (сначала остановить web и bot!)

Копии делаются через SQLite backup API — это согласованный снимок даже во время записи.
Хранятся последние KEEP_DAYS копий, каждая проверяется `PRAGMA integrity_check`.
Готовые копии доступны только для чтения (защита от случайной перезаписи или удаления).
Итог каждой попытки записывается в таблицу app_settings — админка показывает его в блоке «Состояние».
Если сервер был выключен в 02:30, пропущенная копия делается сразу после запуска сервиса.
"""
from __future__ import annotations

import argparse
import logging
import os
import stat
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from app.config import PROJECT_ROOT, load_settings

logger = logging.getLogger("app.backup")
KEEP_DAYS = 14
DAILY_TIME = (2, 30)
PREFIX = "naomi_tours-"


def database_path(database_url: str) -> Path:
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError("Резервное копирование поддерживает только SQLite")
    path = Path(database_url[len(prefix):])
    return path if path.is_absolute() else PROJECT_ROOT / path


def check(path: Path) -> bool:
    # closing: соединение закрывается сразу (иначе в Windows файл остаётся занят).
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def make_backup(db_path: Path, backup_dir: Path, keep: int = KEEP_DAYS, now: datetime | None = None) -> Path:
    """Делает проверенную копию и удаляет копии сверх последних `keep`."""
    if not db_path.is_file():
        raise FileNotFoundError(f"База не найдена: {db_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{PREFIX}{(now or datetime.now()):%Y%m%d-%H%M%S}.sqlite3"
    partial = target.with_suffix(".partial")
    with closing(sqlite3.connect(db_path, timeout=30)) as source, closing(sqlite3.connect(partial)) as dest:
        source.backup(dest)
    if not check(partial):
        partial.unlink(missing_ok=True)
        raise RuntimeError("Копия не прошла проверку целостности")
    partial.replace(target)
    os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # только чтение
    for old in sorted(backup_dir.glob(f"{PREFIX}*.sqlite3"))[:-keep]:
        os.chmod(old, stat.S_IRUSR | stat.S_IWUSR)  # снять защиту только при плановой ротации
        old.unlink()
    logger.info("Backup created: %s", target.name)
    return target


def restore(backup_file: Path, db_path: Path) -> Path:
    """Восстанавливает базу из копии. Текущая база сохраняется рядом с суффиксом .before-restore."""
    if not check(backup_file):
        raise RuntimeError("Копия повреждена — восстановление отменено")
    safety = db_path.with_name(f"{db_path.name}.before-restore-{datetime.now():%Y%m%d-%H%M%S}")
    if db_path.exists():
        shutil.copy2(db_path, safety)
    # copyfile, а не copy2: копия только для чтения, и права нельзя переносить на рабочую базу.
    shutil.copyfile(backup_file, db_path)
    if not check(db_path):
        raise RuntimeError("После восстановления база не прошла проверку")
    return safety


def seconds_until(now: datetime, at: tuple[int, int] = DAILY_TIME) -> float:
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def latest_backup(backup_dir: Path) -> Path | None:
    files = sorted(backup_dir.glob(f"{PREFIX}*.sqlite3"))
    return files[-1] if files else None


def backup_is_due(backup_dir: Path, now: datetime, max_age: timedelta = timedelta(hours=24)) -> bool:
    """Нужна ли копия сейчас: копий нет или последняя старше суток (сервер спал в 02:30)."""
    latest = latest_backup(backup_dir)
    return latest is None or now - datetime.fromtimestamp(latest.stat().st_mtime) > max_age


def record_status(db_path: Path, status: str, detail: str = "", now: datetime | None = None) -> None:
    """Записывает итог в app_settings, чтобы админка увидела успех или сбой."""
    value = f"{(now or datetime.now()).isoformat(timespec='seconds')}|{status}|{detail[:200]}"
    try:
        with closing(sqlite3.connect(db_path, timeout=30)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('backup_status', ?)", (value,))
    except sqlite3.Error as exc:  # статус не главное: сама копия уже сделана или ошибка уже в логе
        logger.error("Could not record backup status: %s", exc)


def run_backup(db_path: Path, backup_dir: Path) -> Path | None:
    """Копия с записью статуса; ошибка не роняет сервис, а видна в логе и в админке."""
    try:
        target = make_backup(db_path, backup_dir)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        logger.error("Backup failed: %s", exc)
        record_status(db_path, "failed", str(exc))
        return None
    record_status(db_path, "ok", target.name)
    return target


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Резервные копии базы Naomi Tours")
    parser.add_argument("--dir", default=str(PROJECT_ROOT / "data" / "backups"), help="папка для копий")
    parser.add_argument("--daily", action="store_true", help="делать копию каждый день")
    parser.add_argument("--check", metavar="FILE", help="проверить копию")
    parser.add_argument("--restore", metavar="FILE", help="восстановить базу из копии")
    args = parser.parse_args()
    db_path = database_path(load_settings().database_url)
    backup_dir = Path(args.dir)

    if args.check:
        ok = check(Path(args.check))
        print("Копия в порядке." if ok else "Копия повреждена!")
        sys.exit(0 if ok else 1)
    if args.restore:
        safety = restore(Path(args.restore), db_path)
        print(f"База восстановлена. Прежняя база сохранена как {safety.name}.")
        return
    if not args.daily:
        print(f"Копия создана: {make_backup(db_path, backup_dir)}")
        return
    logger.info("Daily backups at %02d:%02d into %s, keep %d", *DAILY_TIME, backup_dir, KEEP_DAYS)
    if backup_is_due(backup_dir, datetime.now()):
        logger.info("No backup in the last 24 hours — making one now")
        run_backup(db_path, backup_dir)
    else:  # свежая копия уже есть — отметить её, чтобы админка не показывала ложную тревогу
        latest = latest_backup(backup_dir)
        record_status(db_path, "ok", latest.name, now=datetime.fromtimestamp(latest.stat().st_mtime))
    while True:
        time.sleep(seconds_until(datetime.now()))
        run_backup(db_path, backup_dir)


if __name__ == "__main__":
    main()
