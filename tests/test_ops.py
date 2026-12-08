"""Эксплуатация: резервные копии и восстановление, расписание пересборки сайта."""
import sqlite3
from contextlib import closing
from datetime import datetime

from app import backup
from app.services import publisher


def _make_db(path, rows):
    with closing(sqlite3.connect(path)) as conn, conn:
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
