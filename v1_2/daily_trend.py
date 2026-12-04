"""Deterministic S2–S4 diagnostics over completed exchange sessions."""

from math import isfinite
from statistics import mean

from .calendar import CN, phase, previous_trading_day, sessions

STAGES = ("S2", "S3", "S4")
VERSION = "daily-trend-1"
SHORT = 20
LONG = 60
RECENT = 5
LONG_SLOPE = 10


def daily_stage(status, price_pass, missing=(), *, checks=None):
    return {"status": status, "price_pass": price_pass, "missing": list(missing),
            "checks": checks or {}, "buy_permission": "WITHHELD"}


def completed_closes(rows, target, limit):
    """Return only the contiguous trailing sessions ending on target."""
    found = {}
    for row in rows:
        if row.end.utcoffset() is None:
            raise ValueError("daily bar requires timezone")
        day = row.end.astimezone(CN).date()
        if day <= target:
            if day in found and found[day] != row:
                raise ValueError("conflicting daily bars")
            found[day] = row
    bars = []
    day = target
    while len(bars) < limit and day in found:
        row = found[day]
        prices = row.open, row.close, row.low, row.high, row.volume
        if not all(map(isfinite, prices)) or not (
            0 < row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high
            and row.volume > 0
        ):
            raise ValueError("invalid daily bar")
        bars.append(row)
        if len(bars) < limit:
            day = previous_trading_day(day)
    return bars[::-1]


def peer_participation(peers, required, day):
    if not required:
        return {}, None
    stats = {}
    for peer in required:
        try:
            bars = completed_closes(peers.get(peer, ()), day, 2 * RECENT + 1)
        except ValueError:
            bars = []
        if len(bars) != 2 * RECENT + 1:
            stats[peer] = None
            continue
        recent_return = bars[-1].close / bars[RECENT].close - 1
        prior_return = bars[RECENT].close / bars[0].close - 1
        stats[peer] = {"recent_return": recent_return, "prior_return": prior_return,
                       "improving": recent_return > max(prior_return, 0)}
    return stats, (all(row["improving"] for row in stats.values())
                   if all(row is not None for row in stats.values()) else None)


def evaluate_daily_trend(rows, peers, required_peers, now, *, closing_verified=False):
    local = now.astimezone(CN)
    target = None
    missing = None
    bars = []
    try:
        market_phase = phase(local)
        today = local.date()
        closes_today = market_phase == "CLOSED" and bool(sessions(today))
        target = today if closes_today else previous_trading_day(today)
        if closes_today and not closing_verified:
            missing = "DAILY_CLOSE_NOT_CONFIRMED"
        else:
            bars = completed_closes(rows, target, LONG + LONG_SLOPE)
    except ValueError:
        missing = "INVALID_DAILY_DATA_OR_CALENDAR"

    report = {
        "version": VERSION, "basis": "UNADJUSTED_DAILY_SHADOW",
        "session_date": target.isoformat() if target else None,
        "latest_completed_close": bars[-1].close if bars else None,
        "contiguous_sessions": len(bars), "metrics": {}, "peer_participation": {}, "stages": {},
    }
    if missing or len(bars) < SHORT + RECENT:
        report["stages"] = {stage: daily_stage("UNKNOWN", None, [missing or "CONTIGUOUS_DAILY_SESSIONS"])
                            for stage in STAGES}
        return report

    close = [bar.close for bar in bars]
    last = close[-1]
    ma20 = mean(close[-SHORT:])
    ma20_previous = mean(close[-(SHORT + RECENT):-RECENT])
    recent = bars[-RECENT:]
    prior = bars[-(RECENT * 2):-RECENT]
    higher_highs = max(bar.high for bar in recent) > max(bar.high for bar in prior)
    higher_lows = min(bar.low for bar in recent) > min(bar.low for bar in prior)
    report["metrics"].update(ma20=ma20, ma20_previous=ma20_previous,
                             higher_highs=higher_highs, higher_lows=higher_lows)
    stats, participating = peer_participation(peers, required_peers, target)
    report["peer_participation"] = stats

    stage = report["stages"]
    s2 = {"close_above_ma20": last >= ma20, "ma20_flat_or_improving": ma20 >= ma20_previous,
          "higher_lows": higher_lows}
    stage["S2"] = participating_stage(s2, participating)
    if len(bars) < LONG:
        stage["S3"] = daily_stage("UNKNOWN", None, ["CONTIGUOUS_DAILY_SESSIONS"])
    else:
        ma60 = mean(close[-LONG:])
        report["metrics"]["ma60"] = ma60
        s3 = {"above_ma60": last >= ma60, "ma20_improving": ma20 > ma20_previous,
              "higher_highs": higher_highs, "higher_lows": higher_lows}
        stage["S3"] = participating_stage(s3, participating)
    if len(bars) < LONG + LONG_SLOPE:
        stage["S4"] = daily_stage("UNKNOWN", None, ["CONTIGUOUS_DAILY_SESSIONS"])
    else:
        ma60_previous = mean(close[-(LONG + LONG_SLOPE):-LONG_SLOPE])
        report["metrics"]["ma60_previous"] = ma60_previous
        s4 = {"above_ma60": last >= ma60, "ma60_flat_or_improving": ma60 >= ma60_previous,
              "higher_highs": higher_highs, "higher_lows": higher_lows,
              "trend_continues": min(close[-RECENT:]) >= ma60 and last > close[-(RECENT + 1)]}
        stage["S4"] = daily_stage("UNKNOWN", all(s4.values()),
                                  ["FUNDAMENTALS_VALUATION_AND_PORTFOLIO_REVIEW"], checks=s4)
    return report


def participating_stage(checks, participating):
    price_pass = all(checks.values())
    checks = checks | {"peer_participation": participating}
    if participating is None:
        return daily_stage("UNKNOWN", price_pass, ["SAME_DAY_PEER_PARTICIPATION"], checks=checks)
    return daily_stage("CANDIDATE" if price_pass and participating else "NO_SIGNAL", price_pass, checks=checks)



def apply_hsidi_close(report, evidence):
    """Attach completed participation to an already evaluated same-day close."""
    if report.get("session_date") != evidence.get("date"):
        return report
    comparison = evidence.get("comparison", {})
    participating = comparison.get("improving") if (
        evidence.get("status") == "PASS" and comparison.get("status") == "PASS"
    ) else None
    stages = dict(report["stages"])
    for name in ("S2", "S3"):
        stage = stages[name]
        if stage["price_pass"] is None:
            continue
        price_checks = {key: value for key, value in stage["checks"].items() if key != "peer_participation"}
        stages[name] = participating_stage(price_checks, participating)
        if participating is None:
            stages[name]["missing"] = ["HSIDI_CLOSE_PARTICIPATION"]
    return report | {"stages": stages, "hsidi_close_participation": evidence}
