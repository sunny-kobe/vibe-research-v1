from argparse import Namespace
from contextlib import closing
from datetime import datetime, timezone

from v1_2.state import connect, encode
from v1_2.supervisor import child_args, heartbeat_failure


def test_child_args_reuses_monitor_runtime_configuration(tmp_path):
    args = Namespace(
        config="config.json", db=str(tmp_path / "monitor.sqlite3"), report=str(tmp_path / "report.json"),
        ledger=str(tmp_path / "ledger.json"), holdings_view="holdings.json", accounts_snapshot="accounts.json",
        decision_archive="decisions", channel="off",
    )
    command = child_args(args)
    assert command[:4] == [command[0], "-m", "v1_2.monitor", "run"]
    assert "--db" in command
    assert command[command.index("--db") + 1] == str(tmp_path / "monitor.sqlite3")
    assert command[command.index("--channel") + 1] == "off"


def test_supervisor_detects_missing_heartbeat_after_startup_deadline(tmp_path):
    db_path = tmp_path / "monitor.sqlite3"
    assert heartbeat_failure(db_path, 179, 30, 180) is None
    assert heartbeat_failure(db_path, 180, 30, 180) == "missing heartbeat"
    assert heartbeat_failure(db_path, 180, 240, 180) is None
    db_path.touch()
    assert heartbeat_failure(db_path, 180, 30, 180) == "unreadable heartbeat"

    with closing(connect(db_path)) as db, db:
        assert heartbeat_failure(db_path, 180, 30, 180) == "missing heartbeat"
        db.execute("INSERT INTO rounds VALUES (?,?,?)", ("old", "2026-01-02T00:00:00+00:00",
                   encode({"at": "2026-01-02T00:00:00+00:00", "status": "CLOSED"})))
    assert heartbeat_failure(db_path, 179, 30, 180) is None
    assert heartbeat_failure(db_path, 180, 30, 180) == "stale heartbeat"

    now = datetime.now(timezone.utc).isoformat()
    with closing(connect(db_path)) as db, db:
        db.execute("INSERT INTO rounds VALUES (?,?,?)", ("current", now,
                   encode({"at": now, "status": "CALENDAR_NOT_VERIFIED"})))
    assert heartbeat_failure(db_path, 180, 30, 180) is None
