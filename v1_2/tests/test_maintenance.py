from contextlib import closing
from datetime import date, time, datetime, timezone
from pathlib import Path
import sqlite3
import stat

import pytest

from v1_2.calendar import coverage, previous_trading_day, sessions
from v1_2.maintenance import copy_database, prune_database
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


def test_prune_archives_and_preserves_pending_and_active_records(tmp_path):
    source = tmp_path / "monitor.sqlite3"
    archive = tmp_path / "before-prune.sqlite3"
    old = "2026-11-01T12:00:00+00:00"
    new = "2026-12-01T12:00:00+00:00"
    with closing(connect(source)) as db, db:
        db.execute("INSERT INTO rounds VALUES ('old-round', ?, '{}')", (old,))
        db.execute("INSERT INTO rounds VALUES ('new-round', ?, '{}')", (new,))
        db.execute("INSERT INTO attempts (round_id,scope,source,at,status,reason,raw) VALUES (?,?,?,?,?,?,?)",
                   ("old-round", "quote", "synthetic", old, "PASS", None, "old-raw"))
        db.execute("INSERT INTO attempts (round_id,scope,source,at,status,reason,raw) VALUES (?,?,?,?,?,?,?)",
                   ("new-round", "quote", "synthetic", new, "PASS", None, "new-raw"))
        db.execute("INSERT INTO evaluations VALUES ('159915', ?, 'cfg-old', '{}')", (old,))
        db.execute("INSERT INTO evaluations VALUES ('159915', ?, 'cfg-new', '{}')", (new,))
        db.execute("INSERT INTO events VALUES ('active', '159915', 'S1-A', 'cfg', ?, 'TRIGGER', NULL, NULL)", (old,))
        db.execute("INSERT INTO events VALUES ('closed', '159915', 'S1-B', 'cfg', ?, 'TRIGGER', ?, 'INVALIDATED')",
                   (old, old))
        queue(db, "pending", "pending", "SIGNAL", old)
        queue(db, "accepted", "accepted", "SIGNAL", old)
        db.execute("UPDATE outbox SET state='ACCEPTED' WHERE id='accepted'")
        db.execute("INSERT INTO delivery_attempts (notification_id,at,state,detail) VALUES ('accepted',?,'ACCEPTED',NULL)", (old,))
        db.execute("INSERT INTO delivery_attempts (notification_id,at,state,detail) VALUES ('pending',?,'FAILED',NULL)", (old,))

    result = prune_database(source, datetime(2026, 12, 1, tzinfo=timezone.utc), archive)
    assert result["status"] == "VERIFIED"
    assert result["archive"] == str(archive)
    assert result["deleted"]["rounds"] == 1
    assert result["deleted"]["attempts"] == 1
    assert result["deleted"]["evaluations"] == 1
    assert result["deleted"]["events"] == 1

    with closing(connect(source)) as db:
        assert db.execute("SELECT id FROM rounds ORDER BY id").fetchall() == [("new-round",)]
        assert db.execute("SELECT id FROM events ORDER BY id").fetchall() == [("active",)]
        assert db.execute("SELECT id,state FROM outbox ORDER BY id").fetchall() == [
            ("accepted", "ACCEPTED"), ("pending", "PENDING")]
        assert db.execute("SELECT notification_id FROM delivery_attempts").fetchone() == ("pending",)
    with closing(sqlite3.connect(archive)) as db:
        assert db.execute("SELECT count(*) FROM rounds").fetchone() == (2,)


def test_prune_archive_is_created_before_deletion_in_same_write_transaction(tmp_path, monkeypatch):
    source = tmp_path / "monitor.sqlite3"
    archive = tmp_path / "before-prune.sqlite3"
    stamp = "2026-11-01T12:00:00+00:00"
    with closing(connect(source)) as db, db:
        db.execute("INSERT INTO rounds VALUES ('old-round', ?, '{}')", (stamp,))

    from v1_2 import maintenance
    observed = {}
    original = maintenance.copy_database

    def checked_copy(src, dst, **kwargs):
        observed["source_rounds"] = sqlite3.connect(src).execute("SELECT count(*) FROM rounds").fetchone()[0]
        return original(src, dst, **kwargs)

    monkeypatch.setattr(maintenance, "copy_database", checked_copy)
    result = maintenance.prune_database(source, "2026-12-01T00:00:00+00:00", archive)
    assert result["deleted"]["rounds"] == 1
    assert observed["source_rounds"] == 1
    with closing(sqlite3.connect(archive)) as db:
        assert db.execute("SELECT count(*) FROM rounds").fetchone() == (1,)
