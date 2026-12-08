"""Резервные копии базы SQLite.

    python -m app.backup                 # сделать копию сейчас
    python -m app.backup --daily         # копия каждый день в 02:30 (сервис backup в docker-compose)
    python -m app.backup --check FILE    # проверить целостность копии
    python -m app.backup --restore FILE  # восстановить базу из копии (сначала остановить web и bot!)

Копии делаются через SQLite backup API — это согласованный снимок даже во время записи.
Хранятся последние KEEP_DAYS копий, каждая проверяется `PRAGMA integrity_check`.
"""
from __future__ import annotations

import argparse
import logging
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
    for old in sorted(backup_dir.glob(f"{PREFIX}*.sqlite3"))[:-keep]:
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
    shutil.copy2(backup_file, db_path)
    if not check(db_path):
        raise RuntimeError("После восстановления база не прошла проверку")
    return safety


def seconds_until(now: datetime, at: tuple[int, int] = DAILY_TIME) -> float:
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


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
    while True:
        time.sleep(seconds_until(datetime.now()))
        try:
            make_backup(db_path, backup_dir)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            logger.error("Backup failed: %s", exc)


if __name__ == "__main__":
    main()
