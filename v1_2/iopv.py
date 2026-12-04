"""Vendor IOPV observations with explicit snapshot timing limits."""
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from urllib.parse import urlencode

from .calendar import CN, phase
from .market import read

IOPV_URL = "https://push2delay.eastmoney.com/api/qt/clist/get?" + urlencode({
    "pn": 1, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2, "fid": "f12",
    "ut": "bd1d9ddb04089700cf9c27f6f7426281", "fields": "f12,f13,f14,f2,f124,f297,f402,f441",
    "fs": "i:1.520500",
})


def parse_iopv_snapshot(raw):
    payload = json.loads(raw)
    data = payload.get("data")
    if payload.get("rc") != 0 or not isinstance(data, dict) or data.get("total") != 1:
        raise ValueError("IOPV_SNAPSHOT_UNAVAILABLE")
    row, = data["diff"]
    if row["f12"] != "520500" or row["f13"] != 1:
        raise ValueError("IOPV_SNAPSHOT_IDENTITY")
    timestamp = row["f124"]
    if type(timestamp) is not int or timestamp <= 0:
        raise ValueError("IOPV_SNAPSHOT_TIMESTAMP")
    snapshot_at = datetime.fromtimestamp(timestamp, CN)
    if str(row["f297"]) != snapshot_at.strftime("%Y%m%d"):
        raise ValueError("IOPV_SNAPSHOT_DATE_MISMATCH")
    try:
        value, price, discount = (Decimal(str(row[field])) for field in ("f441", "f2", "f402"))
    except InvalidOperation as exc:
        raise ValueError("IOPV_SNAPSHOT_VALUE") from exc
    if not all(number.is_finite() for number in (value, price, discount)) or min(value, price) <= 0:
        raise ValueError("IOPV_SNAPSHOT_VALUE")
    expected_discount = ((1 - price / value) * 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    if abs(expected_discount - discount) > Decimal(".01"):
        raise ValueError("IOPV_SNAPSHOT_DISCOUNT_MISMATCH")
    return {"symbol": "520500", "currency": "CNY", "value": float(value), "price": float(price),
            "discount_pct_points": float(discount), "snapshot_at": snapshot_at.isoformat(),
            "source_ref": IOPV_URL}


def fetch_iopv_snapshot(capture):
    raw = read(IOPV_URL).decode()
    capture(raw)
    return parse_iopv_snapshot(raw), raw


def iopv_observation(snapshot, now, max_age):
    observed = datetime.fromisoformat(snapshot["snapshot_at"])
    age = (now - observed).total_seconds()
    status = "UNVERIFIED_TIMESTAMP"
    reason = "IOPV_FIELD_TIMESTAMP_UNAVAILABLE"
    if age < 0:
        status, reason = "UNKNOWN", "IOPV_SNAPSHOT_IN_FUTURE"
    elif age > max_age or observed.date() != now.astimezone(CN).date():
        status, reason = "STALE", "IOPV_SNAPSHOT_STALE"
    elif phase(observed) != "IN_SESSION":
        status, reason = "UNKNOWN", "IOPV_SNAPSHOT_OUTSIDE_SESSION"
    return snapshot | {"status": status, "reason": reason, "snapshot_age_seconds": age}
