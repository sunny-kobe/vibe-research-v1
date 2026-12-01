"""Local SQLite audit journal with a transactional notification outbox."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess


LOCAL_REVIEW_KIND = "DECISION_REVIEW"


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS rounds (
        id TEXT PRIMARY KEY, at TEXT NOT NULL, report TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY, round_id TEXT, scope TEXT, source TEXT,
        at TEXT, status TEXT, reason TEXT, raw TEXT
    );
    CREATE TABLE IF NOT EXISTS evaluations (
        symbol TEXT, bar_end TEXT, config_id TEXT, result TEXT NOT NULL,
        PRIMARY KEY (symbol, bar_end, config_id)
    );
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY, symbol TEXT, path TEXT, config_id TEXT, at TEXT,
        trigger TEXT NOT NULL, closed_at TEXT, close_reason TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS one_active_event
        ON events(symbol, path, config_id) WHERE closed_at IS NULL;
    CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY, body TEXT NOT NULL, kind TEXT NOT NULL,
        expires_at TEXT, state TEXT NOT NULL DEFAULT 'PENDING',
        tries INT NOT NULL DEFAULT 0, next_at TEXT NOT NULL, receipt TEXT
    );
    CREATE TABLE IF NOT EXISTS delivery_attempts (
        id INTEGER PRIMARY KEY, notification_id TEXT, at TEXT,
        state TEXT, detail TEXT
    );
    """)
    return db


def queue(db, key, body, kind, now, expires=None):
    db.execute("INSERT OR IGNORE INTO outbox (id,body,kind,expires_at,next_at) VALUES (?,?,?,?,?)",
               (key, body, kind, expires, now))


def send(channel, key, body):
    if channel == "macos":
        # Pass text as argv, with no script interpolation.
        command = ["/usr/bin/osascript", "-e", "on run argv",
                   "-e", 'display notification (item 1 of argv) with title "Vibe Research"',
                   "-e", "end run", body]
    elif channel == "lark":
        recipient = os.environ.get("VIBE_LARK_USER_ID")
        if not recipient or not recipient.startswith("ou_"):
            raise ValueError("confirmed recipient VIBE_LARK_USER_ID is required")
        command = ["lark-cli", "im", "+messages-send", "--as", "bot", "--user-id",
                   recipient, "--text", body, "--idempotency-key", key]
    else:
        raise ValueError("notification channel is disabled")
    proc = subprocess.run(command, capture_output=True, text=True, timeout=10)
    if proc.returncode:
        raise RuntimeError(f"{channel} command exit {proc.returncode}")
    if channel == "macos":
        return {"status": "OS_REQUEST_ACCEPTED", "channel": channel}
    output = json.loads(proc.stdout)
    message_id = (output.get("data") or {}).get("message_id")
    if output.get("ok") is not True or not message_id:
        raise ValueError("Lark message receipt missing")
    return {"status": "API_ACCEPTED", "channel": channel, "message_id": message_id}


def drain(db, sender, now=None, shadow=True, *, test_id=None, allow_test=True):
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() != timedelta(0):
        now = now.astimezone(timezone.utc)
    stamp = now.isoformat()
    # Keep delivery serialized with respect to another worker/test process.
    # Lark's request id also covers ambiguous remote success or a process crash.
    db.execute("BEGIN IMMEDIATE")
    try:
        rows = db.execute("""SELECT id,body,kind,expires_at,tries FROM outbox
                             WHERE state='PENDING' AND kind!=? AND next_at<=? AND (? IS NULL OR id=?)
                             AND (? OR kind!='TEST') ORDER BY next_at LIMIT 4""",
                          (LOCAL_REVIEW_KIND, stamp, test_id, test_id, allow_test)).fetchall()
        for key, body, kind, expires_at, tries in rows:
            detail = None
            next_at = stamp
            if (shadow and kind != "TEST") or (expires_at and expires_at <= stamp):
                status = "SUPPRESSED" if shadow and kind != "TEST" else "EXPIRED"
            else:
                tries += 1
                try:
                    detail = encode(sender(key, body))
                    status = "ACCEPTED"
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    detail = encode({"error": str(exc) if type(exc) in (ValueError, RuntimeError)
                                     else type(exc).__name__})
                    status = "FAILED" if tries >= 5 else "PENDING"
                    next_at = (now + timedelta(seconds=min(300, 15 * 2 ** (tries - 1)))).isoformat()
            db.execute("UPDATE outbox SET state=?, tries=?, next_at=?, receipt=? WHERE id=?",
                       (status, tries, next_at, detail, key))
            db.execute("INSERT INTO delivery_attempts (notification_id,at,state,detail) VALUES (?,?,?,?)",
                       (key, stamp, status, detail))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def read_summary(path):
    if not Path(path).is_file():
        return {}
    # Read-only connection for health consumers.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        last = db.execute("SELECT report FROM rounds ORDER BY rowid DESC LIMIT 1").fetchone()
        return json.loads(last[0]) if last else {}
