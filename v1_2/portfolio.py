"""Reconcile confirmed securities quantities against an upstream holdings snapshot."""
import argparse
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from math import isfinite
import os
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .calendar import CN
from .state import encode


TICKER = re.compile(r"(?:\d{6}|\d{5}\.HK|[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?)")
EPSILON = Decimal("0.00000001")


def quantity(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid quantity") from exc
    if not number.is_finite() or not isfinite(float(number)) or number < 0:
        raise ValueError("invalid quantity")
    return number


def position_code(raw):
    if not isinstance(raw, str) or not TICKER.fullmatch(raw) or re.fullmatch(r"(?:900|200)\d{3}", raw):
        raise ValueError("unsupported position symbol")
    return raw


def reconcile(view_path, positions, day):
    """Only compare quantities. Holdings cannot prove cash, NAV or coverage."""
    try:
        raw = Path(view_path).read_bytes()
        view = json.loads(raw)
        observed_day = date.fromisoformat(view["today"])
        if view["method"] not in {"average", "fifo"}:
            raise ValueError("unknown upstream replay method")
        if not all(isinstance(view[key], list) for key in ("holdings", "issues", "legacy", "trades")):
            raise ValueError("invalid holdings view")
        reported = {}
        for row in view["holdings"]:
            code = position_code(row["symbol"])
            value = quantity(row["shares"])
            if code in reported or value <= 0:
                raise ValueError("invalid upstream holdings")
            reported[code] = value
        confirmed = {position_code(code): quantity(value) for code, value in positions.items()}
        has_future = any(date.fromisoformat(trade["date"]) > observed_day for trade in view["trades"])
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return {"status": "UNKNOWN", "reasons": ["HOLDINGS_VIEW_INVALID_OR_UNAVAILABLE"]}

    reasons = []
    if observed_day != day:
        reasons.append("HOLDINGS_VIEW_DATE_MISMATCH")
    if has_future:
        reasons.append("FUTURE_TRADE_IN_HOLDINGS")
    if view["issues"] or view["legacy"]:
        reasons.append("UPSTREAM_HOLDINGS_UNRESOLVED")
    mismatches = sum(abs(reported.get(code, 0) - confirmed.get(code, 0)) > EPSILON
                     for code in reported.keys() | confirmed.keys())
    if mismatches:
        reasons.append("HOLDINGS_QUANTITIES_MISMATCH")
    return {"status": "MATCHED" if not reasons else "UNRECONCILED", "reasons": reasons,
            "as_of_date": observed_day.isoformat(), "holdings_sha256": sha256(raw).hexdigest(),
            "replay_method": view["method"], "mismatch_count": mismatches}


def export_holdings(token_file, destination, port, method):
    """An explicit read of the existing local workbench, without broker access."""
    token = token_file.read_text(encoding="utf-8").strip()
    http = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        http.request("GET", f"/view/holdings?method={method}", headers={"Authorization": f"Bearer {token}"})
        response = http.getresponse()
        if response.status != 200:
            raise ValueError(f"holdings endpoint returned HTTP {response.status}")
        limit = 16 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("holdings view exceeds export size limit")
    finally:
        http.close()
    view = json.loads(raw)
    if not isinstance(view, dict) or not isinstance(view.get("today"), str):
        raise ValueError("unexpected holdings endpoint response")
    if view.get("method") != method or not all(isinstance(view.get(key), list) for key in (
        "holdings", "issues", "legacy", "trades",
    )):
        raise ValueError("unexpected holdings endpoint response")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(dir=destination.parent, prefix=".holdings-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(raw)
            file.close()
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return {"status": "EXPORTED", "holdings_sha256": sha256(raw).hexdigest(),
            "positions_count": len(view["holdings"]), "as_of_date": view["today"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("export", help="read holdings from the authenticated local workbench")
    read.add_argument("--token-file", required=True, type=Path)
    read.add_argument("--port", type=int, default=8765)
    read.add_argument("--method", choices=("average", "fifo"), default="average")
    read.add_argument("destination", type=Path)
    compare = commands.add_parser("reconcile", help="compare an export with a manually confirmed local ledger")
    compare.add_argument("holdings_view", type=Path)
    compare.add_argument("ledger", type=Path)
    args = parser.parse_args()
    if args.command == "export":
        try:
            print(encode(export_holdings(args.token_file, args.destination, args.port, args.method)))
        except (OSError, KeyError, ValueError, AttributeError, HTTPException) as exc:
            detail = str(exc) if type(exc) is ValueError else type(exc).__name__
            parser.exit(1, f"export failed: {detail}\n")
        return
    try:
        ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
        confirmed = datetime.fromisoformat(ledger["confirmed_at"])
        if ledger["confirmed"] is not True or confirmed.tzinfo is None:
            raise ValueError("a dated, confirmed local ledger is required")
        result = reconcile(args.holdings_view, ledger["positions"], confirmed.astimezone(CN).date())
    except (OSError, KeyError, TypeError, ValueError):
        result = {"status": "UNKNOWN", "reasons": ["CONFIRMED_LEDGER_REQUIRED"]}
    print(encode(result))
    if result["status"] != "MATCHED":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
