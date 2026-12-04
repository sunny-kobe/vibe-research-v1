"""Exchange sessions anchored to published annual exchange notices."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
HK = ZoneInfo("Asia/Hong_Kong")
CN_CLOSURES = {
    2025: (("01-01", "01-01"), ("01-28", "02-04"), ("04-04", "04-06"),
           ("05-01", "05-05"), ("05-31", "06-02"), ("10-01", "10-08")),
    2026: (("01-01", "01-03"), ("02-15", "02-23"), ("04-04", "04-06"),
           ("05-01", "05-05"), ("06-19", "06-21"), ("09-25", "09-27"), ("10-01", "10-07")),
}
HK_CLOSURES = {
    2026: ("01-01 02-17 02-18 02-19 04-03 04-06 04-07 05-01 05-25 06-19 07-01 10-01 10-19 12-25").split(),
    2027: ("01-01 02-08 02-09 03-26 03-29 04-05 05-13 06-09 07-01 09-16 10-01 10-08 12-27").split(),
}
HK_HALF_DAYS = {
    2026: ("02-16", "12-24", "12-31"),
    2027: ("02-05", "12-24", "12-31"),
}
MARKET_YEARS = {"CN": CN_CLOSURES, "HK": HK_CLOSURES}


def coverage(day: date, market: str) -> dict:
    """Show the last continuously verified day and announce renewals in advance."""
    years = MARKET_YEARS[market]
    if day.year not in years:
        return {"status": "NOT_VERIFIED", "verified_through": None, "days_remaining": None}
    year = day.year
    while year + 1 in years:
        year += 1
    through = date(year, 12, 31)
    remaining = (through - day).days
    return {"status": "RENEWAL_DUE" if remaining <= 31 else "VERIFIED",
            "verified_through": through.isoformat(), "days_remaining": remaining}


def sessions(day: date, market: str = "CN") -> tuple[tuple[time, time], ...]:
    if market not in MARKET_YEARS or day.year not in MARKET_YEARS[market]:
        raise ValueError(f"{market} calendar for {day.year} is NOT_VERIFIED")
    if day.weekday() >= 5:
        return ()
    key = day.strftime("%m-%d")
    if market == "CN":
        if any(start <= key <= end for start, end in CN_CLOSURES[day.year]):
            return ()
        return ((time(9, 30), time(11, 30)), (time(13), time(15)))
    if key in HK_CLOSURES[day.year]:
        return ()
    morning = ((time(9, 30), time(12)),)
    return morning if key in HK_HALF_DAYS[day.year] else morning + ((time(13), time(16)),)


def phase(now: datetime, market: str = "CN") -> str:
    local = now.astimezone(CN if market == "CN" else HK)
    periods = sessions(local.date(), market)
    clock = local.time()
    if any(start <= clock < end for start, end in periods):
        return "IN_SESSION"
    if periods and clock < periods[0][0]:
        return "PRE_OPEN"
    if periods and clock < periods[-1][1]:
        return "LUNCH"
    return "CLOSED"


def completed_daily(day: date, now: datetime, confirmed: bool) -> bool:
    """Caller supplies final provider evidence for today's bar."""
    local = now.astimezone(CN)
    try:
        periods = sessions(day)
    except ValueError:
        return False
    return bool(periods and (day < local.date() or (
        day == local.date() and local.time() >= periods[-1][1] and confirmed
    )))


def latest_complete_end(now: datetime, delay: int = 8) -> datetime | None:
    local = now.astimezone(CN)
    cutoff = local - timedelta(seconds=delay)
    for start, end in reversed(sessions(local.date())):
        start_at = datetime.combine(local.date(), start, CN)
        elapsed = min(cutoff, datetime.combine(local.date(), end, CN)) - start_at
        slots = elapsed // timedelta(minutes=5)
        if slots >= 1:
            return start_at + slots * timedelta(minutes=5)
    return None


def previous_trading_day(day: date, market: str = "CN") -> date:
    cursor = day - timedelta(days=1)
    while not sessions(cursor, market):
        cursor -= timedelta(days=1)
    return cursor
