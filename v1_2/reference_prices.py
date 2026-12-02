"""Recover a session reference from recorded Tencent quotes."""

import argparse
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .calendar import CN, phase
from .market import SYMBOL, Quote, parse_tencent_quotes, quote_quality
from .state import encode


def validate_reference(record):
    symbol = record["symbol"]
    if record.get("provider") != "tencent" or type(record.get("version")) is not int or record["version"] != 1 or (
            not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)):
        raise ValueError("INVALID_REFERENCE_ARCHIVE")
    session = date.fromisoformat(record["session_date"])
    captures = record["captures"]
    if not isinstance(captures, list) or not captures:
        raise ValueError("REFERENCE_OBSERVATIONS_REQUIRED")
    keys, static, observations = set(), set(), []
    for sample in captures:
        key, raw = sample["round_id"], sample["raw"]
        if not isinstance(key, str) or not key or key in keys:
            raise ValueError("INVALID_REFERENCE_ROUND")
        keys.add(key)
        if sha256(raw.encode()).hexdigest() != sample["sha256"]:
            raise ValueError("REFERENCE_RAW_HASH_MISMATCH")
        observed = datetime.fromisoformat(sample["observed_at"])
        if observed.utcoffset() is None or observed.astimezone(CN).date() != session:
            raise ValueError("REFERENCE_DATE_MISMATCH")
        quote = parse_tencent_quotes(raw, [symbol]).get(symbol)
        mode = "close" if phase(observed) == "CLOSED" else "live"
        max_age = sample["max_age_seconds"]
        if (not isinstance(quote, Quote) or quote.at.date() != session or type(max_age) is not int
                or not 1 <= max_age <= 300 or quote.at.isoformat() != sample["quote_time"]
                or quote_quality(quote, symbol, observed, max_age, mode)["status"] != "PASS"):
            raise ValueError("REFERENCE_QUOTE_EVIDENCE_INVALID")
        static.add((quote.reference, quote.upper, quote.lower))
        observations.append({"quote_time": quote.at.isoformat(), "price": quote.price, "mode": mode})
    if len(static) != 1:
        raise ValueError("REFERENCE_OBSERVATIONS_DISAGREE")
    reference, upper, lower = static.pop()
    return {"reference_price": reference, "limit_up": upper, "limit_down": lower,
            "observations": observations}


def collect_reference(journal, symbol, session):
    if not SYMBOL.fullmatch(symbol):
        raise ValueError("INVALID_REFERENCE_SYMBOL")
    captures = []
    uri = journal.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute("""
            SELECT rounds.id, rounds.at, rounds.report, attempts.raw FROM attempts
              JOIN rounds ON rounds.id = attempts.round_id
            WHERE attempts.scope='quote:batch' AND attempts.status='PASS'
              AND attempts.source='tencent' AND attempts.raw IS NOT NULL
              AND substr(rounds.at,1,10)=? ORDER BY rounds.at, rounds.id
        """, (session.isoformat(),))
        for key, at, payload, raw in rows:
            report = json.loads(payload)
            item = report.get("results", {}).get(symbol[2:], {})
            if report.get("report_version") != "1.2" or item.get("status") != "PASS" or item.get("source") != "tencent":
                continue
            captures.append({"round_id": key, "observed_at": at, "quote_time": item["quote_time"],
                             "max_age_seconds": report["config"]["engineering_assumptions"]["quote_max_age_seconds"],
                             "raw": raw, "sha256": sha256(raw.encode()).hexdigest()})
    record = {"version": 1, "symbol": symbol, "session_date": session.isoformat(), "provider": "tencent",
              "captures": captures}
    validate_reference(record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("symbol")
    parser.add_argument("session", type=date.fromisoformat)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    try:
        record = collect_reference(args.journal, args.symbol, args.session)
        args.archive.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = args.archive / f"{args.symbol}-{args.session}.json"
        with NamedTemporaryFile(dir=args.archive, prefix=".reference-", delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write((encode(record) + "\n").encode())
                file.close()
                os.link(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError) as exc:
        detail = str(exc)
        reason = detail if detail.isascii() and detail.replace("_", "").isupper() else type(exc).__name__
        parser.exit(1, f"reference export failed: {reason}\n")
    print(encode({"archive": str(target), "observations": len(record["captures"]),
                  "symbol": args.symbol, "session_date": args.session}))


if __name__ == "__main__":
    main()
