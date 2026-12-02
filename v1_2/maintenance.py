"""Verified copies of the local monitoring journal."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
from time import monotonic

from .state import encode

TABLES = ("rounds", "attempts", "evaluations", "events", "outbox", "delivery_attempts")


def verify(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("monitor database failed integrity check")
    existing = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(TABLES) <= existing:
        raise ValueError("monitor schema missing required tables")


def copy_database(source, target, *, restore=False):
    source, target = Path(source).resolve(strict=True), Path(target).absolute()
    if target.exists() or target.is_symlink():
        raise FileExistsError("destination is already in use")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = monotonic() + 30

    def bounded_progress(*_):
        if monotonic() >= deadline:
            raise TimeoutError("SQLite snapshot exceeded 30 seconds")

    fd, filename = tempfile.mkstemp(dir=target.parent, prefix=".vibe-copy-")
    temporary = Path(filename)
    os.close(fd)
    try:
        with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
              closing(sqlite3.connect(temporary)) as copy):
            original.backup(copy, pages=128, progress=bounded_progress, sleep=0.1)
            copy.execute("PRAGMA journal_mode=DELETE")
            verify(copy)
            held = 0
            if restore:
                when = datetime.now(timezone.utc).isoformat()
                with copy:
                    copy.execute("""INSERT INTO delivery_attempts (notification_id, at, state, detail)
                                    SELECT id, ?, 'RESTORED_HELD', ? FROM outbox WHERE state='PENDING'""",
                                 (when, encode({"reason": "restored from an earlier database snapshot"})))
                    held = copy.execute("""UPDATE outbox SET state='RESTORED_HELD'
                                           WHERE state='PENDING'""").rowcount
            counts = {name: copy.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in TABLES}
        # Publish a closed SQLite file atomically. A concurrent copy cannot
        # claim the destination or overwrite another monitoring database.
        os.link(temporary, target)
        return {"status": "VERIFIED", "operation": "restore" if restore else "backup",
                "rows": counts, "pending_held": held}
    finally:
        temporary.unlink(missing_ok=True)


def _cutoff(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("retention cutoff must include timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def prune_database(source, cutoff, archive):
    """Archive a verified journal, then remove only safe historical rows."""
    source = Path(source).resolve(strict=True)
    archive = Path(archive).absolute()
    if source == archive:
        raise ValueError("archive must be different from source")
    cutoff_iso = _cutoff(cutoff)
    deleted = {}
    terminal = ("ACCEPTED", "SUPPRESSED", "EXPIRED", "FAILED", "RESTORED_HELD")
    with closing(sqlite3.connect(source)) as db:
        verify(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            # Hold the writer lock across the snapshot and deletion so no
            # worker round can land between the archived state and the prune.
            copy_database(source, archive)
            old_rounds = "SELECT id FROM rounds WHERE datetime(at) < datetime(?)"
            deleted["attempts"] = db.execute(
                f"DELETE FROM attempts WHERE round_id IN ({old_rounds})", (cutoff_iso,)
            ).rowcount
            deleted["rounds"] = db.execute(
                "DELETE FROM rounds WHERE datetime(at) < datetime(?)", (cutoff_iso,)
            ).rowcount
            deleted["evaluations"] = db.execute(
                "DELETE FROM evaluations WHERE datetime(bar_end) < datetime(?)", (cutoff_iso,)
            ).rowcount
            deleted["events"] = db.execute(
                "DELETE FROM events WHERE closed_at IS NOT NULL AND datetime(closed_at) < datetime(?)",
                (cutoff_iso,),
            ).rowcount
            deleted["delivery_attempts"] = db.execute(
                """DELETE FROM delivery_attempts
                   WHERE datetime(at) < datetime(?)
                     AND notification_id NOT IN (
                         SELECT id FROM outbox WHERE state='PENDING'
                     )""",
                (cutoff_iso,),
            ).rowcount
            db.commit()
        except BaseException:
            db.rollback()
            raise
        verify(db)
    return {"status": "VERIFIED", "operation": "prune", "archive": str(archive),
            "cutoff": cutoff_iso, "deleted": deleted, "outbox_states_protected": [*terminal, "PENDING"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "restore", "prune"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--before", type=str, help="timezone-aware cutoff for prune")
    args = parser.parse_args()
    try:
        if args.operation == "prune":
            if not args.before:
                parser.error("prune requires --before")
            result = prune_database(args.source, args.before, args.destination)
        else:
            result = copy_database(args.source, args.destination, restore=args.operation == "restore")
        print(encode(result))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{args.operation} failed: {exc}\n")


if __name__ == "__main__":
    main()
