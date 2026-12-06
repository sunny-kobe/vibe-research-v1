"""Local SQLite audit journal with a transactional notification outbox."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import urllib.parse
import urllib.request


LOCAL_REVIEW_KIND = "DECISION_REVIEW"


class NotificationConfigurationError(ValueError):
    """Delivery cannot start with the current local configuration."""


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
    CREATE TABLE IF NOT EXISTS disclosures (
        symbol TEXT NOT NULL, id TEXT NOT NULL, published TEXT NOT NULL, record TEXT NOT NULL,
        PRIMARY KEY (symbol, id)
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


def lark_payload(raw):
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def post_json(url, key, payload):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise NotificationConfigurationError("WEBHOOK_HTTPS_URL_REQUIRED")
    request = urllib.request.Request(
        url,
        data=encode(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Vibe-Notification-Id": key,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        status = getattr(response, "status", None) or response.getcode()
        raw = response.read(16_384)
    if status < 200 or status >= 300:
        raise RuntimeError(f"webhook HTTP status {status}")
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("WEBHOOK_RECEIPT_INVALID") from exc
    if not isinstance(value, dict):
        raise ValueError("WEBHOOK_RECEIPT_INVALID")
    return value


def send(channel, key, body):
    if channel == "macos":
        # Pass text as argv, with no script interpolation.
        command = ["/usr/bin/osascript", "-e", "on run argv",
                   "-e", 'display notification (item 1 of argv) with title "Vibe Research"',
                   "-e", "end run", body]
    elif channel == "lark":
        recipient = os.environ.get("VIBE_LARK_USER_ID")
        if not recipient or not recipient.startswith("ou_"):
            raise NotificationConfigurationError("LARK_RECIPIENT_NOT_CONFIGURED")
        command = ["lark-cli", "im", "+messages-send", "--as", "bot", "--user-id",
                   recipient, "--text", body, "--idempotency-key", key]
    elif channel == "lark-webhook":
        url = os.environ.get("VIBE_LARK_WEBHOOK_URL")
        if not url:
            raise NotificationConfigurationError("LARK_WEBHOOK_NOT_CONFIGURED")
        output = post_json(url, key, {"msg_type": "text", "content": {"text": body}})
        if output.get("code") != 0:
            raise RuntimeError("LARK_WEBHOOK_REJECTED")
        return {"status": "API_ACCEPTED", "channel": channel, "code": output["code"]}
    elif channel == "telegram":
        token = os.environ.get("VIBE_TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("VIBE_TELEGRAM_CHAT_ID")
        if not token:
            raise NotificationConfigurationError("TELEGRAM_BOT_NOT_CONFIGURED")
        if not chat_id:
            raise NotificationConfigurationError("TELEGRAM_CHAT_NOT_CONFIGURED")
        url = "https://api.telegram.org/bot" + urllib.parse.quote(token, safe=":") + "/sendMessage"
        output = post_json(url, key, {"chat_id": chat_id, "text": body,
                                      "disable_web_page_preview": True})
        result = output.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if output.get("ok") is not True or not isinstance(message_id, int):
            raise RuntimeError("TELEGRAM_API_REJECTED")
        return {"status": "API_ACCEPTED", "channel": channel, "message_id": message_id}
    else:
        raise ValueError("notification channel is disabled")
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except FileNotFoundError as exc:
        raise NotificationConfigurationError(f"{channel.upper()}_COMMAND_NOT_FOUND") from exc
    if proc.returncode:
        if channel == "lark":
            error = lark_payload(proc.stderr).get("error")
            if isinstance(error, dict) and "keychain not initialized" in str(error.get("message")).lower():
                raise NotificationConfigurationError("LARK_KEYCHAIN_NOT_INITIALIZED")
        raise RuntimeError(f"{channel} command exit {proc.returncode}")
    if channel == "macos":
        return {"status": "OS_REQUEST_ACCEPTED", "channel": channel}
    output = lark_payload(proc.stdout)
    data = output.get("data")
    message_id = data.get("message_id") if isinstance(data, dict) else None
    if output.get("ok") is not True or not isinstance(message_id, str) or not message_id.strip():
        raise ValueError("LARK_RECEIPT_INVALID")
    return {"status": "API_ACCEPTED", "channel": channel, "message_id": message_id}


def drain(db, sender, now=None, shadow=True, *, test_id=None, allow_test=True):
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() != timedelta(0):
        now = now.astimezone(timezone.utc)
    stamp = now.isoformat()
    # Keep delivery serialized with respect to another worker/test process.
    # The CLI Lark channel carries the same request id across retries.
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
                    configuration_error = isinstance(exc, NotificationConfigurationError)
                    detail = encode({"error": str(exc) if configuration_error or type(exc) in (ValueError, RuntimeError)
                                     else type(exc).__name__})
                    terminal = tries >= 5 or (kind == "TEST" and configuration_error)
                    status = "FAILED" if terminal else "PENDING"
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
