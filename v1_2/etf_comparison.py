"""Compare issuer-reported NAV returns and benchmark returns."""
import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from statistics import median

from .accounts import amount, unique_object
from .calendar import CN, sessions
from .fund_disclosures import CATALOG
from .state import encode

METRICS = Path(__file__).with_name("core-etf-disclosed-metrics.json")
CLOSE_NAV = Path(__file__).with_name("core-etf-close-nav.json")


def reviewed_close_nav(as_of):
    archive = json.loads(CLOSE_NAV.read_bytes(), object_pairs_hook=unique_object)
    reviewed = date.fromisoformat(archive["reviewed_on"])
    if reviewed > as_of:
        return {}
    start, end = (date.fromisoformat(archive[key]) for key in ("start", "end"))
    if not start <= end <= reviewed:
        raise ValueError("ETF_CLOSE_NAV_SCOPE_MISMATCH")
    expected = set()
    day = start
    while day <= end:
        if sessions(day):
            expected.add(day.isoformat())
        day += timedelta(days=1)
    result = {}
    for symbol, row in archive["funds"].items():
        values = row["sessions"]
        observed = datetime.fromisoformat(row["quote_at"])
        if observed.utcoffset() is None:
            raise ValueError("ETF_CLOSE_NAV_SCOPE_MISMATCH")
        quote_at = observed.astimezone(CN)
        turnover = amount(row["turnover_cny"])
        if (not expected or values.keys() != expected or quote_at.date() != end or not sessions(end)
                or quote_at.time() < sessions(end)[-1][1] or turnover <= 0):
            raise ValueError("ETF_CLOSE_NAV_SCOPE_MISMATCH")
        premiums = {}
        for day, (raw_close, raw_nav) in values.items():
            close, nav = amount(raw_close), amount(raw_nav)
            if min(close, nav) <= 0:
                raise ValueError("ETF_CLOSE_NAV_VALUE_INVALID")
            premiums[day] = (close / nav - 1) * 100
        result[symbol] = {
            "start": archive["start"], "end": archive["end"], "sample_sessions": len(expected),
            "latest_close_cny": amount(values[archive["end"]][0]),
            "latest_nav_cny": amount(values[archive["end"]][1]),
            "latest_premium_pct": premiums[archive["end"]],
            "median_premium_pct": median(premiums.values()),
            "premium_range_pct": [min(premiums.values()), max(premiums.values())],
            "turnover_cny": turnover, "quote_at": quote_at.isoformat(),
            "price_source_sha256": row["price_source_sha256"],
            "nav_source_sha256": row["nav_source_sha256"],
            "quote_sha256": archive["quote_sha256"],
        }
    return result


def compare_core_etfs(as_of):
    catalog = json.loads(CATALOG.read_bytes(), object_pairs_hook=unique_object)
    metrics = json.loads(METRICS.read_bytes(), object_pairs_hook=unique_object)
    close_nav = reviewed_close_nav(as_of)
    rows = []
    for symbol, record in metrics.items():
        quarter = catalog["cn_quarterly_top10"][symbol]
        fee_report = catalog["cn_semiannual_full"]["funds"][symbol]
        if date.fromisoformat(quarter["published"]) > as_of:
            continue
        fund = amount(record["fund_return_pct"])
        benchmark = amount(record["benchmark_return_pct"])
        gap = fund - benchmark
        if gap != amount(record["reported_difference_pp"]):
            raise ValueError("ETF_NAV_BENCHMARK_DIFFERENCE_MISMATCH")
        management = amount(record["management_fee_pct"])
        custody = amount(record["custody_fee_pct"])
        if not (0 <= management <= 100 and 0 <= custody <= 100):
            raise ValueError("ETF_FEE_RATE_INVALID")
        rows.append({
            "symbol": symbol, "name": record["name"], "benchmark": record["benchmark"],
            "close_nav_review": close_nav.get(symbol),
            "report_period_end": quarter["as_of"], "report_published": quarter["published"],
            "fund_return_pct": fund, "benchmark_return_pct": benchmark, "tracking_difference_pp": gap,
            "annual_management_fee_pct": management, "annual_custody_fee_pct": custody,
            "fee_report_period_end": catalog["cn_semiannual_full"]["as_of"],
            "return_source": {"source": quarter["source"].split("#", 1)[0] + f"#page={record['return_page']}",
                              "source_sha256": quarter["source_sha256"], "page": record["return_page"]},
            "fee_source": {"source": fee_report["source"].split("#", 1)[0] + f"#page={record['fee_pages'][0]}",
                           "source_sha256": fee_report["source_sha256"], "pages": record["fee_pages"]},
        })
    return {"status": "AVAILABLE" if rows else "NOT_YET_PUBLISHED", "as_of": as_of.isoformat(), "funds": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(CN).date())
    print(encode(compare_core_etfs(parser.parse_args().as_of)))


if __name__ == "__main__":
    main()
