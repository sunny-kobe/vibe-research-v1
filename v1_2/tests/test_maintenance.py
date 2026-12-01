from contextlib import closing
from datetime import date, time, datetime, timezone
from pathlib import Path
import sqlite3
import stat

import pytest

from v1_2.calendar import coverage, previous_trading_day, sessions
from v1_2.maintenance import copy_database
from v1_2.state import connect, drain, queue


def test_market_calendar_at_year_boundary():
    assert previous_trading_day(date(2026, 1, 5)) == date(2025, 12, 31)
    assert sessions(date(2025, 10, 8)) == ()
    assert sessions(date(2027, 2, 5), "HK") == ((time(9, 30), time(12)),)
    assert sessions(date(2027, 2, 8), "HK") == ()
    assert len(sessions(date(2027, 2, 10), "HK")) == 2
    with pytest.raises(ValueError, match="NOT_VERIFIED"):
        sessions(date(2027, 1, 4), "CN")
    assert coverage(date(2026, 12, 1), "CN")["status"] == "RENEWAL_DUE"
    assert coverage(date(2027, 1, 4), "CN")["status"] == "NOT_VERIFIED"
    assert coverage(date(2026, 12, 1), "HK")["status"] == "VERIFIED"


def test_backup_includes_committed_wal_and_restore_holds_pending(tmp_path):
    source = tmp_path / "monitor.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    restored = tmp_path / "restored.sqlite3"
    stamp = "2026-12-01T12:00:00+00:00"
    with closing(connect(source)) as writer, writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("INSERT INTO rounds VALUES ('demo', ?, '{}')", (stamp,))
            queue(writer, "pending", "synthetic message", "SIGNAL", stamp)
            queue(writer, "sent", "synthetic message", "SIGNAL", stamp)
            writer.execute("UPDATE outbox SET state='ACCEPTED' WHERE id='sent'")
        writer.execute("BEGIN")
        writer.execute("INSERT INTO rounds VALUES ('uncommitted', ?, '{}')", (stamp,))
        assert Path(str(source) + "-wal").stat().st_size > 0
        assert copy_database(source, backup)["pending_held"] == 0
        receipt = copy_database(backup, restored, restore=True)
        assert receipt["pending_held"] == 1
        assert receipt["rows"]["rounds"] == 1
        assert writer.execute("SELECT state FROM outbox WHERE id='pending'").fetchone() == ("PENDING",)
        writer.rollback()
    for path in (backup, restored):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with closing(connect(restored)) as db:
        assert db.execute("SELECT id,state FROM outbox ORDER BY id").fetchall() == [
            ("pending", "RESTORED_HELD"), ("sent", "ACCEPTED")]
        assert db.execute("SELECT state FROM delivery_attempts").fetchone() == ("RESTORED_HELD",)
        drain(db, lambda *_: pytest.fail("restored notification must stay held"),
              now=datetime(2026, 12, 1, 13, tzinfo=timezone.utc), shadow=False)
    with pytest.raises(FileExistsError):
        copy_database(source, backup)
    with pytest.raises(FileExistsError):
        copy_database(source, source)


def test_backup_rejects_other_database_without_creating_destination(tmp_path):
    source = tmp_path / "other.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE unrelated (value)")
    with pytest.raises(ValueError, match="monitor schema"):
        copy_database(source, tmp_path / "backup.sqlite3")
    assert not (tmp_path / "backup.sqlite3").exists()
