from contextlib import closing
from datetime import datetime
import json

from v1_2.decision import record_decision
from v1_2.review_agenda import scan_archive, sync_local_events
from v1_2.state import connect, drain


CREATED = datetime.fromisoformat("2026-12-01T08:00:00+08:00")
NOW = datetime.fromisoformat("2026-12-02T00:15:00+08:00")


def make_decision(root, due, *, previous=None, closed=False):
    preview = root / "preview.json"
    preview.write_text(json.dumps({"execution": "HYPOTHETICAL", "status": "REVIEW_READY", "version": 1,
                                   "symbol": "600519", "track": "strategic"}))
    note = {"action": "WAIT", "reason": "local private reason", "thesis": "private thesis",
            "valuation_condition": "sample", "expected_return_basis": "sample",
            "opportunity_cost_vs_voo_qqqm": "sample", "assumptions": ["sample"],
            "counterevidence": ["sample"], "kill_criteria": ["sample"], "source_refs": ["sample"]}
    if closed:
        note["review_state"] = "CLOSED"
    else:
        note["next_review_date"] = due
    return record_decision(preview, note, root / "archive", previous=previous, now=CREATED)


def test_scan_uses_shanghai_day_latest_revision_and_explicit_close(tmp_path):
    old = make_decision(tmp_path, "2026-12-01")
    amended = make_decision(tmp_path, "2026-12-03", previous=old)
    make_decision(tmp_path, "2026-12-01")
    due = make_decision(tmp_path, "2026-12-02")
    make_decision(tmp_path, None, previous=due, closed=True)

    agenda = scan_archive(tmp_path / "archive", NOW)
    assert agenda["summary"] == {"status": "READY", "as_of_date": "2026-12-02",
                                  "upcoming": 1, "due": 0, "overdue": 1, "closed": 1, "invalid": 0}
    row = next(row for row in agenda["items"] if row["state"] == "UPCOMING")
    assert row["revision"] == 2 and row["revision_file"] == str(amended)
    assert all("private thesis" not in str(item) for item in agenda["items"])


def test_local_events_are_persistent_deduped_and_never_delivered(tmp_path):
    old = make_decision(tmp_path, "2026-12-01")
    archive = tmp_path / "archive"
    journal = tmp_path / "journal.db"
    for _ in range(2):
        with closing(connect(journal)) as db, db:
            sync_local_events(db, scan_archive(archive, NOW), NOW)
    with closing(connect(journal)) as db:
        assert db.execute("SELECT kind,state FROM outbox").fetchall() == [("DECISION_REVIEW", "LOCAL_ONLY")]
        delivered = []
        drain(db, lambda *args: delivered.append(args), now=NOW, shadow=False)
        assert delivered == []
        moved = make_decision(tmp_path, "2026-12-03", previous=old)
        with db:
            sync_local_events(db, scan_archive(archive, NOW), NOW)
        assert db.execute("SELECT state FROM outbox").fetchall() == [("SUPERSEDED",)]
        with db:
            sync_local_events(db, scan_archive(archive, NOW.replace(day=3)), NOW.replace(day=3))
        assert sorted(row[0] for row in db.execute("SELECT state FROM outbox")) == ["LOCAL_ONLY", "SUPERSEDED"]
        make_decision(tmp_path, None, previous=moved, closed=True)
        with db:
            sync_local_events(db, scan_archive(archive, NOW.replace(day=3)), NOW.replace(day=3))
        assert sorted(row[0] for row in db.execute("SELECT state FROM outbox")) == ["CLOSED", "SUPERSEDED"]


def test_invalid_latest_stays_unknown_instead_of_using_old_revision(tmp_path):
    old = make_decision(tmp_path, "2026-12-01")
    archive = tmp_path / "archive"
    with closing(connect(tmp_path / "journal.db")) as db, db:
        sync_local_events(db, scan_archive(archive, NOW), NOW)
        latest = make_decision(tmp_path, "2026-12-02", previous=old)
        latest.write_text("{}")
        agenda = scan_archive(archive, NOW)
        assert agenda["summary"]["invalid"] == 1
        assert agenda["summary"]["status"] == "PARTIAL"
        assert agenda["items"] == []
        sync_local_events(db, agenda, NOW)
        assert db.execute("SELECT state FROM outbox").fetchall() == [("UNVERIFIED",)]


def test_worker_publishes_only_counts_after_market_close(tmp_path, monkeypatch):
    from v1_2.monitor import Monitor
    from v1_2.strategy import load_config

    class Frozen(datetime):
        @classmethod
        def now(cls, zone=None):
            return NOW.astimezone(zone)

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.phase", lambda _: "CLOSED")
    monkeypatch.setattr("v1_2.monitor.sessions", lambda _: ())
    archive = tmp_path / "archive"
    record = make_decision(tmp_path, "2026-12-01")
    report = tmp_path / "latest.json"
    for _ in range(2):
        monitor = Monitor(load_config(), tmp_path / "journal.db", tmp_path / "unused-ledger.json",
                          report, decision_archive=archive)
        monitor.acquire(False)
    summary = json.loads(report.read_text())["decision_reviews"]
    assert summary["overdue"] == 1
    assert summary["as_of_date"] == "2026-12-02"
    for private in ("600519", "local private reason", "private thesis", str(record), record.stem):
        assert private not in report.read_text()
    with closing(connect(tmp_path / "journal.db")) as db:
        assert db.execute("SELECT count(*) FROM outbox WHERE kind='DECISION_REVIEW'").fetchone() == (1,)


def test_outbound_sender_excludes_local_review_even_if_a_row_is_pending(tmp_path):
    with closing(connect(tmp_path / "journal.db")) as db:
        with db:
            db.execute("INSERT INTO outbox (id,body,kind,next_at) VALUES ('fixture','private','DECISION_REVIEW',?)",
                       (CREATED.isoformat(),))
        reports = []
        drain(db, lambda *args: reports.append(args), now=NOW, shadow=False)
        assert reports == []
        assert db.execute("SELECT tries FROM outbox").fetchone() == (0,)



def test_new_revision_with_same_review_date_does_not_duplicate_event(tmp_path):
    first = make_decision(tmp_path, "2026-12-02")
    archive = tmp_path / "archive"
    with closing(connect(tmp_path / "journal.db")) as db:
        with db:
            sync_local_events(db, scan_archive(archive, NOW), NOW)
        original_id = db.execute("SELECT id FROM outbox").fetchone()[0]
        make_decision(tmp_path, "2026-12-02", previous=first)
        with db:
            sync_local_events(db, scan_archive(archive, NOW), NOW)
        rows = db.execute("SELECT id,receipt FROM outbox").fetchall()
        assert len(rows) == 1 and rows[0][0] == original_id
        assert json.loads(rows[0][1])["revision"] == 2


def test_latest_revision_that_links_outside_archive_is_invalid(tmp_path):
    record = make_decision(tmp_path, "2026-12-01")
    detached = tmp_path / "other.json"
    record.rename(detached)
    record.symlink_to(detached)
    agenda = scan_archive(tmp_path / "archive", NOW)
    assert agenda["summary"]["invalid"] == 1
    assert agenda["items"] == []
