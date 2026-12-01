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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        print(encode(copy_database(args.source, args.destination, restore=args.operation == "restore")))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{args.operation} failed: {exc}\n")


if __name__ == "__main__":
    main()
