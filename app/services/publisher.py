"""Автопубликация сайта на GitHub Pages после изменения туров в админке.

Пересобирает статическую копию (отдельным процессом, чтобы не трогать работающий сайт)
в папку docs/ git-клона и отправляет коммит на GitHub. Включается, если задан SITE_REPO_DIR.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

from app.config import PROJECT_ROOT, Settings
from app.database import session_scope
from app.services import app_settings

logger = logging.getLogger(__name__)
_lock = threading.Lock()
COMMAND_TIMEOUT = 180


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=COMMAND_TIMEOUT)


def _record(status: str, detail: str = "") -> None:
    stamp = datetime.now().isoformat(timespec="seconds")  # местное время сервера (TZ=Europe/Berlin)
    with session_scope() as session:
        app_settings.set_value(session, app_settings.PUBLISH_STATUS, f"{stamp}|{status}|{detail[:200]}")


def publish_now(settings: Settings) -> str:
    """Синхронная публикация. Возвращает статус: published / nothing / failed."""
    repo = Path(settings.site_repo_dir)
    detail = ""
    with _lock:
        try:
            pull = _run(["git", "pull", "--rebase", "--quiet"], repo)
            if pull.returncode != 0:
                raise RuntimeError(f"git pull: {pull.stderr.strip()[:200]}")
            export = _run([sys.executable, "-m", "app.export_static", "--out", str(repo / "docs"),
                           "--base-path", settings.site_pages_base_path], PROJECT_ROOT)
            if export.returncode != 0:
                raise RuntimeError(f"export: {export.stderr.strip()[-300:]}")
            _run(["git", "add", "-A", "docs"], repo)
            if _run(["git", "diff", "--cached", "--quiet"], repo).returncode == 0:
                status = "nothing"
            else:
                commit = _run(["git", "commit", "-q", "-m", "Обновление туров из админки"], repo)
                if commit.returncode != 0:
                    raise RuntimeError(f"git commit: {commit.stderr.strip()[:200]}")
                push = _run(["git", "push", "-q"], repo)
                if push.returncode != 0:
                    raise RuntimeError(f"git push: {push.stderr.strip()[:200]}")
                status = "published"
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            logger.error("Site publish failed: %s", exc)
            status, detail = "failed", str(exc)
    _record(status, detail)
    logger.info("Site publish: %s", status)
    return status


def publish_in_background(settings: Settings) -> bool:
    """Запускает публикацию в фоне. False — публикация не настроена (нет SITE_REPO_DIR)."""
    if not settings.site_repo_dir:
        return False
    threading.Thread(target=publish_now, args=(settings,), daemon=True).start()
    return True


def last_status() -> tuple[str, str] | None:
    """(время ISO, статус) последней публикации или None."""
    with session_scope() as session:
        raw = app_settings.get_value(session, app_settings.PUBLISH_STATUS)
    if "|" not in raw:
        return None
    stamp, status = raw.split("|", 2)[:2]
    return stamp, status


# ---------- ежедневная пересборка ----------
# Каталог на Pages — снимок на момент сборки. Раз в сутки сайт пересобирается, чтобы начавшиеся
# туры сами исчезали из каталога, даже если в админке ничего не меняли.
DAILY_PUBLISH_TIME = (3, 20)  # 03:20 по времени сервера (TZ=Europe/Berlin в контейнере)


def seconds_until_daily_run(now: datetime, at: tuple[int, int] = DAILY_PUBLISH_TIME) -> float:
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def daily_publish_loop(settings: Settings) -> None:
    """Работает, пока жив веб-процесс. Ошибка одной публикации не останавливает следующие."""
    while True:
        await asyncio.sleep(seconds_until_daily_run(datetime.now()))
        try:
            await asyncio.to_thread(publish_now, settings)
        except Exception:  # noqa: BLE001 — сбой публикации не должен останавливать расписание
            logger.exception("Daily site publish crashed")
