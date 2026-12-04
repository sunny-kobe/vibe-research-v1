"""Public Hong Kong evidence adapters used by the deterministic monitor."""
from datetime import datetime
from math import isfinite
import json
import re
from urllib.request import Request, urlopen

from .calendar import HK, phase


HSIDI_VALUES_URL = (
    "https://www.hsi.com.hk/api/wsit-hsi-ddoc-ea-public-website-proxy/v1/"
    "product-data/pub/series/metadata/v2?data=values&seriesCode=hsidi&language=en-hk"
)
HKDCNY_URL = "https://qt.gtimg.cn/q=whHKDCNY"
FX_LINE = re.compile(r'v_whHKDCNY="([^"]*)"')


def read(url, timeout=5):
    request = Request(url, headers={"User-Agent": "Vibe-Research/1.2", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(500_000)
    return raw.decode("gb18030" if "qt.gtimg.cn" in url else "utf-8")


def parse_hsidi(payload, now, max_age):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise ValueError("HSIDI_INDEX_DATA_MISSING")
    row = data[0]
    observed = datetime.fromisoformat(row["indexTime"]).replace(tzinfo=HK)
    age = (now - observed).total_seconds()
    value = float(row["indexValue"])
    change = float(row["changePercentage"].replace("+", ""))
    if (payload.get("code") != "0" or row["indexCode"] != "02198.00"
            or age < 0 or age > max_age or not isfinite(value) or value <= 0 or not isfinite(change)):
        raise ValueError("HSIDI_INDEX_STALE_OR_INVALID")
    return {"value": value, "change_pct": change, "as_of": observed.isoformat(),
            "source_ref": HSIDI_VALUES_URL, "index_code": row["indexCode"],
            "index_name": row["indexName"]}


def parse_hkd_cny(raw, now, max_age):
    matches = FX_LINE.findall(raw)
    if not matches:
        raise ValueError("HKD_CNY_DATA_MISSING")
    row = matches[0].split("~")
    observed = datetime.strptime(row[5], "%Y%m%d%H%M%S").replace(tzinfo=HK)
    age = (now - observed).total_seconds()
    rate = float(row[3])
    if row[2] != "HKDCNY" or age < 0 or age > max_age or not isfinite(rate) or rate <= 0:
        raise ValueError("HKD_CNY_STALE_OR_INVALID")
    return {"currency": "HKD", "cny_per_hkd": rate, "as_of": observed.isoformat(),
            "source_ref": HKDCNY_URL}


def fetch_hk_context(now, max_age, clock=None):
    context = {"session": phase(now, "HK"), "settlement_currency": "CNY",
               "underlying_currency": "HKD", "index_code": "HSIDI",
               "index": None, "breadth": None, "iopv": None, "fx": None,
               "fx_policy": "CNY per HKD"}
    attempts = []
    for scope, source, url, parser in (
        ("hk:hsidi", "hsi-official", HSIDI_VALUES_URL, parse_hsidi),
        ("hk:hkd_cny", "tencent", HKDCNY_URL, parse_hkd_cny),
    ):
        started = (clock() if clock is not None else now).isoformat()
        raw = None
        try:
            raw = read(url)
            observed = clock() if clock is not None else now
            value = parser(json.loads(raw), observed, max_age) if source == "hsi-official" else parser(raw, observed, max_age)
            if source == "hsi-official":
                context["index"] = value
            else:
                context["fx"] = value
            attempts.append({"scope": scope, "source": source, "at": started,
                             "status": "PASS", "reason": None, "raw": raw})
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            attempts.append({"scope": scope, "source": source, "at": started,
                             "status": "FAIL", "reason": f"{type(exc).__name__}: {exc}", "raw": raw})
    return context, attempts
