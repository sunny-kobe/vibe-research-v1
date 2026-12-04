"""Read market index snapshots for the dashboard."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from .calendar import CN, HK, phase, sessions
from .market import numbers, read

INDICES = (
    ("sh000300", "000300", "沪深300", "CN"),
    ("sz399006", "399006", "创业板指", "CN"),
    ("hkHSI", "HSI", "恒生指数", "HK"),
    ("hkHSTECH", "HSTECH", "恒生科技指数", "HK"),
    ("usINX", ".INX", "标普500", "US"),
    ("usIXIC", ".IXIC", "纳斯达克综合", "US"),
)
SOURCE_URL = "https://qt.gtimg.cn/q=" + ",".join(index[0] for index in INDICES)
LINE = re.compile(r'v_([A-Za-z0-9]+)="([^"]*)"')
FORMATS = {
    "CN": ("1", CN, "%Y%m%d%H%M%S"),
    "HK": ("100", HK, "%Y/%m/%d %H:%M:%S"),
    "US": ("200", ZoneInfo("America/New_York"), "%Y-%m-%d %H:%M:%S"),
}


def read_index(row, expected_code, market, received_at):
    wire_market, tz, timestamp_format = FORMATS[market]
    if row[0] != wire_market and not (market == "CN" and row[0] == "51"):
        raise ValueError("WRONG_MARKET")
    if row[2] != expected_code:
        raise ValueError("WRONG_INDEX")
    try:
        quote_time = datetime.strptime(row[30], timestamp_format).replace(tzinfo=tz)
    except ValueError as exc:
        raise ValueError("INVALID_QUOTE_TIME") from exc
    if quote_time.strftime(timestamp_format) != row[30]:
        raise ValueError("INVALID_QUOTE_TIME")
    age = received_at - quote_time
    if age < timedelta(0):
        raise ValueError("FUTURE_QUOTE")
    if quote_time.weekday() >= 5:
        raise ValueError("NON_TRADING_DATE")
    session = "UNVERIFIED"
    if market in {"CN", "HK"}:
        try:
            quote_sessions = sessions(quote_time.date(), market)
            session = phase(received_at, market)
        except ValueError:
            pass
        else:
            if not quote_sessions:
                raise ValueError("NON_TRADING_DATE")
    try:
        price, reference, change, high, low = numbers(row[3], row[4], row[32], row[33], row[34])
    except ValueError as exc:
        raise ValueError("INVALID_INDEX_PRICE") from exc
    if not 0 < low <= price <= high or reference <= 0:
        raise ValueError("INVALID_INDEX_PRICE")
    if abs((price / reference - 1) * 100 - change) > .02:
        raise ValueError("REFERENCE_CHANGE_MISMATCH")
    status = "RECENT" if age <= timedelta(minutes=15) else "EARLIER"
    if age > timedelta(days=7):
        status, price, change = "STALE", None, None
    return {"status": status, "price": price, "change_pct": change, "raw_quote_time": row[30],
            "quote_time": quote_time.isoformat(), "timezone": tz.key, "session": session,
            "age_seconds": age.total_seconds()}


def market_overview():
    try:
        payload = read(SOURCE_URL)
        lines = LINE.findall(payload.decode("gb18030"))
        digest = sha256(payload).hexdigest()
        error = None
    except (OSError, ValueError):
        lines = []
        digest = None
        error = "SOURCE_UNAVAILABLE"
    received_at = datetime.now(timezone.utc)
    records = []
    for key, code, label, market in INDICES:
        record = {"symbol": key, "label": label, "market": market, "unit": "POINTS",
                  "source": "Tencent", "status": "UNKNOWN", "price": None, "change_pct": None}
        matching = [raw for name, raw in lines if name == key]
        if len(matching) == 1:
            try:
                record.update(read_index(matching[0].split("~"), code, market, received_at))
            except (IndexError, ValueError) as exc:
                record["reason"] = str(exc) if isinstance(exc, ValueError) else "MISSING_FIELDS"
        else:
            record["reason"] = error or ("DUPLICATE_INDEX" if matching else "MISSING_INDEX")
        records.append(record)
    return {"received_at": received_at.isoformat(), "source_ref": SOURCE_URL,
            "raw_sha256": digest, "indices": records}
