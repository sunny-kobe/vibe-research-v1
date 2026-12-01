"""Exchange sessions supported by the published 2026 calendars."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
HK = ZoneInfo("Asia/Hong_Kong")
CN_CLOSURES = (
    ("01-01", "01-03"), ("02-15", "02-23"), ("04-04", "04-06"),
    ("05-01", "05-05"), ("06-19", "06-21"), ("09-25", "09-27"), ("10-01", "10-07"),
)
HK_CLOSURES = frozenset("01-01 02-17 02-18 02-19 04-03 04-06 04-07 05-01 05-25 06-19 07-01 10-01 10-19 12-25".split())
HK_HALF_DAYS = frozenset("02-16 12-24 12-31".split())


def sessions(day: date, market: str = "CN") -> tuple[tuple[time, time], ...]:
    if day.year != 2026:
        raise ValueError("calendar year is NOT_VERIFIED")
    key = day.strftime("%m-%d")
    if market == "CN":
        if day.weekday() >= 5 or any(start <= key <= end for start, end in CN_CLOSURES):
            return ()
        return ((time(9, 30), time(11, 30)), (time(13), time(15)))
    if market != "HK":
        raise ValueError("calendar market is NOT_VERIFIED")
    if day.weekday() >= 5 or key in HK_CLOSURES:
        return ()
    morning = ((time(9, 30), time(12)),)
    return morning if key in HK_HALF_DAYS else morning + ((time(13), time(16)),)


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


def previous_trading_day(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not sessions(cursor):
        cursor -= timedelta(days=1)
    return cursor
