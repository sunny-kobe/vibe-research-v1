"""Reconstruct HSIDI participation from archived minute snapshots."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json

from pypdf.errors import PyPdfError

from .calendar import HK, previous_trading_day, sessions
from .hk_breadth import REPORTS_URL, parse_constituents, report_url
from .market import read

MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query?code="
STEP = timedelta(minutes=5)
MINUTE = timedelta(minutes=1)


def minute_prices(raw, symbol, day, reference):
    payload = json.loads(raw)
    if payload.get("code") != 0:
        raise ValueError("HK_MINUTE_PROVIDER_ERROR")
    history = payload["data"][symbol]
    identity = history["qt"][symbol]
    if identity[0] != "100" or identity[2] != symbol[2:] or identity[75] != "HKD":
        raise ValueError("HK_MINUTE_IDENTITY")
    session, = [row for row in history["data"] if row["date"] == day.strftime("%Y%m%d")]
    if Decimal(session["prec"]) != reference:
        raise ValueError("HK_MINUTE_REFERENCE_MISMATCH")
    prices = {}
    for raw_row in session["data"]:
        label, price, *_ = raw_row.split()
        if len(label) != 4 or not label.isascii() or not label.isdigit():
            raise ValueError("HK_MINUTE_TIMESTAMP")
        stamp = datetime.combine(day, datetime.strptime(label, "%H%M").time(), HK)
        value = Decimal(price)
        if stamp in prices or not value.is_finite() or value <= 0:
            raise ValueError("HK_MINUTE_DUPLICATE_OR_INVALID")
        prices[stamp] = value
    return prices


def aligned_windows(day):
    for cn_start, cn_end in sessions(day, "CN"):
        for hk_start, hk_end in sessions(day, "HK"):
            left = datetime.combine(day, max(cn_start, hk_start), HK)
            right = datetime.combine(day, min(cn_end, hk_end), HK)
            cursor = left + STEP
            while cursor <= right:
                yield cursor
                cursor += STEP


def participation_windows(day, members, prices):
    windows = {}
    for end in aligned_windows(day):
        observed = end - MINUTE
        matched = [prices[symbol][observed].compare(reference[0])
                   for symbol, reference in members.items() if observed in prices.get(symbol, {})]
        total = len(members)
        row = {"status": "UNKNOWN", "covered": len(matched), "total": total,
               "minute_at": observed.isoformat()}
        if total and len(matched) == total:
            prior = windows.get((end - STEP).isoformat(), {})
            advancing, declining = matched.count(1), matched.count(-1)
            row.update(status="PASS", advancing=advancing, declining=declining,
                       unchanged=total - advancing - declining,
                       improving=advancing > prior["advancing"] if "advancing" in prior else None)
        windows[end.isoformat()] = row
    return windows


def replay_hk_participation(days, out):
    """Use the prior HK session's publication for roster membership and reference prices."""
    sources = out / "hk-participation"
    sources.mkdir(exist_ok=True)
    results, rosters = {}, {}
    try:
        metadata = read(REPORTS_URL)
        (sources / "reports.json").write_bytes(metadata)
    except OSError as exc:
        return {str(day): {"status": "UNKNOWN", "error": str(exc)} for day in days}

    for day in sorted(set(days)):
        try:
            if not sessions(day, "HK") or not sessions(day, "CN"):
                raise ValueError("HK_NO_OVERLAPPING_SESSION")
            prior = previous_trading_day(day, "HK")
            source = report_url(metadata, prior)
            raw = read(source)
            members = parse_constituents(raw, prior)
            (sources / f"{prior}-hsidi.pdf").write_bytes(raw)
            rosters[day] = members
            results[str(day)] = {"roster_date": str(prior), "roster_source": source,
                                 "roster_sha256": sha256(raw).hexdigest()}
        except (OSError, PyPdfError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
            results[str(day)] = {"status": "UNKNOWN", "error": str(exc)}

    def collect(symbol):
        url = MINUTE_URL + symbol
        try:
            return symbol, read(url), None
        except OSError as exc:
            return symbol, None, str(exc)

    all_symbols = sorted({symbol for members in rosters.values() for symbol in members})
    with ThreadPoolExecutor(max_workers=4) as pool:
        minute_history = list(pool.map(collect, all_symbols))
    for symbol, raw, _ in minute_history:
        if raw is not None:
            (sources / f"{symbol}.json").write_bytes(raw)

    for day, members in rosters.items():
        prices, hashes, errors = {}, {}, {}
        for symbol, raw, error in minute_history:
            if symbol not in members:
                continue
            if raw is None:
                errors[symbol] = error
                continue
            hashes[symbol] = sha256(raw).hexdigest()
            try:
                prices[symbol] = minute_prices(raw, symbol, day, members[symbol][0])
            except (ValueError, TypeError, KeyError, IndexError, InvalidOperation) as exc:
                errors[symbol] = str(exc)
        windows = participation_windows(day, members, prices)
        verified = sum(row["status"] == "PASS" for row in windows.values())
        results[str(day)].update(
            status="PASS" if windows and verified == len(windows) else "PARTIAL" if verified else "UNKNOWN",
            source=MINUTE_URL, raw_sha256=hashes, errors=errors,
            verified_windows=verified, expected_windows=len(windows), windows=windows,
        )
    return results
