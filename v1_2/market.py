"""Current-request-only quotes and unadjusted bars."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import json
from math import isfinite
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .calendar import CN, completed_daily, phase, sessions

SYMBOL = re.compile(r"(sh|sz)\d{6}")
QUOTE_LINE = re.compile(r'v_([a-z0-9]+)="([^"]*)"')


@dataclass(frozen=True)
class Quote:
    symbol: str
    at: datetime
    raw_time: str
    price: float
    reference: float
    amount: float
    change_pct: float
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    upper: float
    lower: float
    currency: str = "CNY"


@dataclass(frozen=True)
class Bar:
    end: datetime
    open: float
    close: float
    high: float
    low: float
    volume: float
    amount: float | None = None


def read(url, timeout=5):
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/",
        "Cache-Control": "no-cache",
    })
    with urlopen(request, timeout=timeout) as response:
        return response.read(2_000_000)


def numbers(*values):
    parsed = tuple(float(value) for value in values)
    if not all(map(isfinite, parsed)):
        raise ValueError("non-finite number")
    return parsed


def tencent_quotes(symbols, capture=None):
    raw = read("https://qt.gtimg.cn/q=" + ",".join(symbols)).decode("gb18030")
    if capture:
        capture(raw)
    return parse_tencent_quotes(raw, symbols), raw


def parse_tencent_quotes(raw, symbols):
    quotes = {}
    for key, line in QUOTE_LINE.findall(raw):
        if key not in symbols:
            continue
        row = line.split("~")
        try:
            if not SYMBOL.fullmatch(key) or row[2] != key[2:] or row[82] != "CNY":
                raise ValueError("unexpected symbol or currency")
            at = datetime.strptime(row[30], "%Y%m%d%H%M%S").replace(tzinfo=CN)
            fields = numbers(row[3], row[4], row[37], row[32], row[9], row[19],
                             row[10], row[20], row[47], row[48])
            quotes[key] = Quote(key, at, row[30], fields[0], fields[1],
                                fields[2] * 10_000, *fields[3:6], fields[6] * 100,
                                fields[7] * 100, *fields[8:])
        except (IndexError, ValueError) as exc:
            quotes[key] = f"PARSE_{type(exc).__name__}"
    return quotes


def eastmoney_quote(symbol, capture=None):
    market_id = 1 if symbol.startswith("sh") else 0
    fields = "f19,f20,f39,f40,f43,f48,f51,f52,f57,f59,f60,f86,f170"
    query = urlencode({"secid": f"{market_id}.{symbol[2:]}", "fields": fields})
    raw = read("https://push2.eastmoney.com/api/qt/stock/get?" + query).decode()
    if capture:
        capture(raw)
    payload = json.loads(raw)
    d = payload.get("data") or {}
    if payload.get("rc") != 0 or d.get("f57") != symbol[2:]:
        raise ValueError(f"Eastmoney quote response rc={payload.get('rc')} or symbol mismatch")
    scale = 10 ** int(d["f59"])
    at = datetime.fromtimestamp(float(d["f86"]), timezone.utc).astimezone(CN)
    # Quote book fields may be missing outside continuous trading. Keep their
    # absence explicit via zeros, then fail the execution gate.
    def book(field):
        value = d.get(field)
        return 0.0 if value in (None, "-") else float(value)

    return Quote(symbol, at, str(d["f86"]), float(d["f43"]) / scale,
                 float(d["f60"]) / scale, float(d["f48"]), float(d["f170"]) / 100,
                 book("f19") / scale, book("f39") / scale, book("f20") * 100, book("f40") * 100,
                 book("f51") / scale, book("f52") / scale), raw


def quote_quality(quote: Quote, symbol: str, now: datetime, max_age: int, mode="live", require_limit=True,
                  received_at=None):
    if mode not in {"live", "close", "historical"}:
        raise ValueError("invalid quality mode")
    age = (now - quote.at).total_seconds()
    vendor_delay = None
    if received_at is not None:
        if received_at.utcoffset() is None:
            raise ValueError("received_at must include timezone")
        vendor_delay = (received_at - quote.at).total_seconds()
    result = {"mode": mode, "quote_age_seconds": age, "vendor_delay_seconds": vendor_delay,
              "raw_quote_time": quote.raw_time, "raw_date": quote.at.date().isoformat(),
              "quote_time": quote.at.isoformat(), "received_at": now.isoformat()}
    errors = []
    if vendor_delay is not None and vendor_delay < 0:
        errors.append("VENDOR_TIMESTAMP_AHEAD_OF_RECEIPT")
    if quote.symbol != symbol or not SYMBOL.fullmatch(symbol) or quote.currency != "CNY":
        errors.append("SECURITY_IDENTITY")
    if quote.at.utcoffset() != timedelta(hours=8):
        errors.append("MARKET_TIMEZONE")
    values = (quote.price, quote.reference, quote.amount, quote.change_pct, quote.upper, quote.lower)
    if (not all(map(isfinite, values)) or min(quote.price, quote.reference, quote.amount) <= 0
            or (require_limit and not 0 < quote.lower <= quote.price <= quote.upper)):

        errors.append("INVALID_QUOTE")
    if age < 0:
        errors.append("FUTURE_QUOTE")
    today = now.astimezone(CN).date()
    if mode != "historical" and quote.at.date() != today:
        errors.append("WRONG_TRADING_DATE")
    trading_today = sessions(today) if mode != "historical" else ()
    try:
        trading_quote_day = sessions(quote.at.date())
    except ValueError:
        trading_quote_day = ()
    if not trading_quote_day:
        errors.append("NON_TRADING_DATE")
    if mode == "live":
        if now.astimezone(CN).time() >= time(14, 57):
            errors.append("CLOSING_AUCTION")
        clock = quote.at.time()
        common_session = any(start <= clock < end and start <= now.astimezone(CN).time() < end
                             for start, end in trading_today)
        if age > max_age or not common_session:
            errors.append("STALE_OR_OUTSIDE_SESSION")
    if mode == "close" and (not trading_today or phase(now) != "CLOSED"
                            or quote.at.time() < trading_today[-1][1]):
        errors.append("CLOSE_NOT_CONFIRMED")
    return result | {"status": "PASS" if not errors else "UNKNOWN", "errors": errors}


def eastmoney_bars(symbol, start, end, period=5, capture=None):
    market = 1 if symbol.startswith("sh") else 0
    query = urlencode({
        "secid": f"{market}.{symbol[2:]}", "klt": period, "fqt": 0,
        "beg": start.strftime("%Y%m%d"), "end": end.strftime("%Y%m%d"), "lmt": 640,
        "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57",
    })
    raw = read("https://push2his.eastmoney.com/api/qt/stock/kline/get?" + query).decode()
    if capture:
        capture(raw)
    payload = json.loads(raw)
    d = payload.get("data") or {}
    if payload.get("rc") != 0 or d.get("code") != symbol[2:] or d.get("market") != market or not d.get("klines"):
        raise ValueError(f"Eastmoney bars response rc={payload.get('rc')}, empty or symbol mismatch")
    fmt = "%Y-%m-%d %H:%M" if period == 5 else "%Y-%m-%d"
    rows = []
    for line in d["klines"]:
        fields = line.split(",")
        end_at = datetime.strptime(fields[0], fmt).replace(tzinfo=CN)
        rows.append(Bar(end_at, *numbers(*fields[1:7])))
    return rows, raw


def tencent_bars(symbol, period=5, capture=None, *, daily_count=8):
    if period == 5:
        url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},m5,,240"
        key, fmt = "m5", "%Y%m%d%H%M"
    else:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{daily_count},"
        key, fmt = "day", "%Y-%m-%d"
    raw = read(url).decode()
    if capture:
        capture(raw)
    data = json.loads(raw)
    rows = data.get("data", {}).get(symbol, {}).get(key) or []
    if data.get("code") != 0 or not rows:
        raise ValueError("Tencent bars empty or symbol mismatch")
    return [Bar(datetime.strptime(row[0], fmt).replace(tzinfo=CN), *numbers(*row[1:6]))
            for row in rows], raw


def complete_bars(rows, cutoff):
    """Bar timestamps denote close. Reject conflicting duplicates and off-grid rows."""
    day = cutoff.astimezone(CN).date()
    allowed = set()
    for start, end in sessions(day):
        cursor = datetime.combine(day, start, CN) + timedelta(minutes=5)
        through = min(cutoff, datetime.combine(day, end, CN))
        while cursor <= through:
            allowed.add(cursor)
            cursor += timedelta(minutes=5)
    complete = {}
    for bar in rows:
        if bar.end.date() != day or bar.end > cutoff:
            continue
        if bar.end not in allowed or not (
            0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
            and isfinite(bar.volume) and bar.volume > 0
        ):
            raise ValueError("invalid intraday bar")
        if bar.end in complete and complete[bar.end] != bar:
            raise ValueError("conflicting bar duplicate")
        complete[bar.end] = bar
    if complete.keys() != allowed:
        raise ValueError("missing completed bars")
    return [complete[stamp] for stamp in sorted(complete)]


def final_daily_bar(rows, now, closing_quote):
    """Confirm today's daily close against the provider's closing snapshot."""
    if closing_quote is None or not rows:
        return None
    row = max(rows, key=lambda bar: bar.end)
    day = row.end.date()
    try:
        periods = sessions(day)
    except ValueError:
        return None
    valid = (bool(periods) and periods[-1][1] <= closing_quote.at.time()
             and closing_quote.at <= now and day == closing_quote.at.date() and abs(row.close - closing_quote.price) < 0.0005
             and row.volume > 0 and 0 < row.low <= min(row.open, row.close)
             <= max(row.open, row.close) <= row.high)
    return row if completed_daily(day, now, valid) and valid else None
