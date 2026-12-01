"""Upcoming decision reviews and local-only reminder events."""
import argparse
from collections import Counter
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from .calendar import CN
from .decision import ROOT, read_verified_revision
from .portfolio import position_code
from .state import LOCAL_REVIEW_KIND, encode

ARCHIVE_ENTRY = re.compile(r"([0-9a-f]{32})-([0-9]{6})\.json")
DUE_STATES = {"DUE", "OVERDUE"}


def scan_archive(archive, now=None):
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(CN).date()
    summary = {"status": "READY", "as_of_date": today.isoformat(), "upcoming": 0,
               "due": 0, "overdue": 0, "closed": 0, "invalid": 0}
    agenda = {"summary": summary, "items": [], "invalid_revisions": []}
    latest = {}
    try:
        for path in Path(archive).iterdir():
            match = ARCHIVE_ENTRY.fullmatch(path.name)
            if match:
                identifier, revision = match[1], int(match[2])
                if identifier not in latest or revision > latest[identifier][0]:
                    latest[identifier] = revision, path
    except OSError:
        summary["status"] = "UNAVAILABLE"
        return agenda

    for identifier, (revision, path) in sorted(latest.items()):
        try:
            record, digest = read_verified_revision(path)
            note = record["decision"]
            state = note.get("review_state", "OPEN")
            due = None
            if state == "OPEN":
                due = date.fromisoformat(note["next_review_date"])
                state = "DUE" if due == today else "OVERDUE" if due < today else "UPCOMING"
            elif state != "CLOSED":
                raise ValueError("INVALID_DECISION_REVIEW_STATE")
            if record["decision_id"] != identifier or record["revision"] != revision:
                raise ValueError("DECISION_REVISION_SCOPE_MISMATCH")
            agenda["items"].append({
                "decision_id": identifier, "symbol": position_code(record["symbol"]), "revision": revision,
                "revision_sha256": digest, "revision_file": str(path), "state": state,
                "next_review_date": due.isoformat() if due is not None else None,
            })
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            agenda["invalid_revisions"].append({"decision_id": identifier, "revision": revision})
    counts = Counter(item["state"].lower() for item in agenda["items"])
    summary.update(counts)
    summary["invalid"] = len(agenda["invalid_revisions"])
    if summary["invalid"]:
        summary["status"] = "PARTIAL"
    agenda["items"].sort(key=lambda item: (item["next_review_date"] or "9999-12-31", item["decision_id"]))
    return agenda


def sync_local_events(db, agenda, now):
    """Keep local reminders in the durable journal, outside the sender's PENDING states."""
    stamp = now.astimezone(timezone.utc).isoformat()
    decisions = {item["decision_id"]: item for item in agenda["items"]}
    active = set()
    for item in agenda["items"]:
        if item["state"] not in DUE_STATES:
            continue
        ident, due = item["decision_id"], item["next_review_date"]
        key = "review-" + sha256(f"{ident}|{due}".encode()).hexdigest()
        active.add(key)
        receipt = encode({"decision_id": ident, "due": due, "revision": item["revision"],
                          "revision_sha256": item["revision_sha256"]})
        db.execute("""
            INSERT INTO outbox (id, body, kind, state, next_at, receipt)
            VALUES (?, ?, ?, 'LOCAL_ONLY', ?, ?)
            ON CONFLICT(id) DO UPDATE SET state='LOCAL_ONLY', receipt=excluded.receipt
            WHERE outbox.kind=excluded.kind AND (outbox.state!='LOCAL_ONLY' OR outbox.receipt IS NOT excluded.receipt)
        """, (key, f"{item['symbol']} 决策复查 {due}", LOCAL_REVIEW_KIND, stamp, receipt))

    for key, raw in db.execute("""
        SELECT id, receipt FROM outbox WHERE kind=? AND state IN ('LOCAL_ONLY', 'UNVERIFIED')
    """, (LOCAL_REVIEW_KIND,)).fetchall():
        if key in active:
            continue
        try:
            item = decisions.get(json.loads(raw)["decision_id"])
        except (ValueError, TypeError, KeyError):
            item = None
        state = "UNVERIFIED" if item is None else "CLOSED" if item["state"] == "CLOSED" else "SUPERSEDED"
        db.execute("UPDATE outbox SET state=? WHERE id=? AND state!=?", (state, key, state))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ROOT / ".local" / "decisions")
    args = parser.parse_args()
    print(encode(scan_archive(args.archive)))


if __name__ == "__main__":
    main()
