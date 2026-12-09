"""Эксплуатация: резервные копии и восстановление, расписание пересборки сайта."""
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from app import backup
from app.services import publisher


def _make_db(path, rows):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE applications (id INTEGER PRIMARY KEY, name TEXT)")
        conn.executemany("INSERT INTO applications (name) VALUES (?)", [(r,) for r in rows])


def test_backup_rotation_check_and_restore(tmp_path):
    db = tmp_path / "naomi_tours.db"
    _make_db(db, ["Анна", "Борис"])
    backups = tmp_path / "backups"
    made = [backup.make_backup(db, backups, keep=3, now=datetime(2026, 12, day, 2, 30)) for day in range(1, 6)]
    kept = sorted(p.name for p in backups.glob("*.sqlite3"))
    assert kept == [p.name for p in made[-3:]]  # хранятся только последние
    assert backup.check(made[-1])

    with closing(sqlite3.connect(db)) as conn, conn:  # «авария»: данные потеряны
        conn.execute("DELETE FROM applications")
    safety = backup.restore(made[-1], db)
    with closing(sqlite3.connect(db)) as conn, conn:
        assert [r[0] for r in conn.execute("SELECT name FROM applications ORDER BY id")] == ["Анна", "Борис"]
    with closing(sqlite3.connect(db)) as conn, conn:  # восстановленная база доступна для записи
        conn.execute("INSERT INTO applications (name) VALUES ('Вера')")
    assert not os.access(made[-1], os.W_OK)  # копия защищена от записи
    with closing(sqlite3.connect(safety)) as conn:  # база до восстановления сохранена рядом
        assert conn.execute("SELECT count(*) FROM applications").fetchone()[0] == 0


def test_corrupted_backup_is_not_restored(tmp_path):
    db = tmp_path / "naomi_tours.db"
    _make_db(db, ["Анна"])
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
    try:
        backup.restore(broken, db)
    except (RuntimeError, sqlite3.DatabaseError):
        pass
    else:
        raise AssertionError("повреждённая копия не должна восстанавливаться")
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM applications").fetchone()[0] == 1


def test_daily_schedules():
    assert backup.seconds_until(datetime(2026, 12, 8, 2, 0)) == 30 * 60
    assert publisher.seconds_until_daily_run(datetime(2026, 12, 8, 3, 20)) == 24 * 3600


def _status(db):
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'backup_status'").fetchone()
    return row[0] if row else ""


def test_backup_records_status_and_failure(tmp_path):
    db = tmp_path / "naomi_tours.db"
    _make_db(db, ["Анна"])
    made = backup.run_backup(db, tmp_path / "backups")
    assert made is not None and _status(db).split("|")[1:] == ["ok", made.name]
    assert backup.run_backup(tmp_path / "missing.db", tmp_path / "backups") is None  # сбой не роняет сервис


def test_failed_backup_status_is_visible(tmp_path):
    db = tmp_path / "naomi_tours.db"
    _make_db(db, ["Анна"])
    backup.record_status(db, "failed", "диск заполнен")
    assert _status(db).split("|")[1:] == ["failed", "диск заполнен"]


def test_catch_up_backup_when_server_slept(tmp_path):
    backups = tmp_path / "backups"
    assert backup.backup_is_due(backups, datetime.now())  # копий ещё нет
    db = tmp_path / "naomi_tours.db"
    _make_db(db, ["Анна"])
    made = backup.make_backup(db, backups)
    assert not backup.backup_is_due(backups, datetime.now())
    assert backup.backup_is_due(backups, datetime.now() + timedelta(hours=25))
    assert backup.latest_backup(backups) == made


def test_health_states():
    from app.services.health import job_state
    now = datetime(2026, 12, 9, 12, 0)
    assert job_state("Копия", "", ("ok",), now).ok is False
    assert job_state("Копия", "2026-12-09T02:30:00|ok|f.sqlite3", ("ok",), now).ok is True
    stale = job_state("Копия", "2026-12-07T02:30:00|ok|f.sqlite3", ("ok",), now)
    assert stale.ok is False and "больше суток" in stale.text
    failed = job_state("Сайт", "2026-12-09T03:20:00|failed|git push: denied", ("published", "nothing"), now)
    assert failed.ok is False and "git push" in failed.text
    old_format = job_state("Сайт", "2026-12-09T02:20:00+00:00|nothing", ("published", "nothing"), now)
    assert old_format.ok is True
