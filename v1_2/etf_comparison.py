"""Compare issuer-reported NAV returns and benchmark returns."""
import argparse
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

from .accounts import amount, unique_object
from .calendar import CN, sessions
from .fund_disclosures import CATALOG
from .state import encode

METRICS = Path(__file__).with_name("core-etf-disclosed-metrics.json")
CLOSE_NAV = Path(__file__).with_name("core-etf-close-nav.json")
ACTION_REVIEW = Path(__file__).with_name("examples") / "core-etf-actions-20261204.json"
TRACKING_ARCHIVE = Path(__file__).with_name("core-etf-tracking.json")
TRACKING_INDEX = {"563360": ("000510", ".SH"), "159915": ("399006", ".SZ"), "520500": ("02198.00", ".SH")}


def trading_days(start, end, market="CN"):
    day, last = date.fromisoformat(start), date.fromisoformat(end)
    while day <= last:
        if sessions(day, market):
            yield day
        day += timedelta(days=1)


def reviewed_close_nav(archive, as_of):
    reviewed = date.fromisoformat(archive["reviewed_on"])
    if reviewed > as_of:
        return {}
    start, end = (date.fromisoformat(archive[key]) for key in ("start", "end"))
    if not start <= end <= reviewed:
        raise ValueError("ETF_CLOSE_NAV_SCOPE_MISMATCH")
    expected = {day.isoformat() for day in trading_days(archive["start"], archive["end"])}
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


def tracking_error(archive, as_of, symbol, reported_benchmark):
    if date.fromisoformat(archive["reviewed_on"]) > as_of:
        return None
    fund = archive["funds"].get(symbol)
    if fund is None:
        return {"status": "UNKNOWN", "reason": "ETF_TRACKING_SAMPLE_UNAVAILABLE"}
    values = fund["sessions"]
    days = sorted(values)
    action_raw = ACTION_REVIEW.read_bytes()
    actions = json.loads(action_raw, object_pairs_hook=unique_object)
    code, suffix = TRACKING_INDEX[symbol]
    if fund["benchmark_symbol"] != code:
        raise ValueError("ETF_BENCHMARK_IDENTITY_MISMATCH")
    review = actions["funds"][symbol + suffix]
    mainland = [day.isoformat() for day in trading_days(days[0], days[-1])]
    if symbol == "520500":
        hong_kong = {day.isoformat() for day in trading_days(days[0], days[-1], "HK")}
        expected = [day for day in mainland if day in hong_kong]
    else:
        hong_kong = set(mainland)
        expected = mainland
    if (len(days) < 3 or not actions["start"] <= days[0] <= days[-1] <= actions["end"]
            or days != expected
            or review["cash_and_units_reviewed"] is not True or review["no_unit_changes"] is not True
            or any(days[0] <= event["ex_date"] <= days[-1] for event in review["events"])):
        raise ValueError("ETF_TRACKING_SAMPLE_SCOPE_MISMATCH")

    def benchmark_in_cny(row):
        close, fx = map(amount, row)
        if min(close, fx) <= 0 or (symbol != "520500" and fx != 1):
            raise ValueError("ETF_BENCHMARK_PRICE_INVALID")
        return close * fx

    first, last = (benchmark_in_cny(row) for row in fund["q3_anchors"])
    calculated = ((last / first - 1) * 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    if calculated != reported_benchmark:
        raise ValueError("ETF_BENCHMARK_DISCLOSURE_MISMATCH")
    nav = {day: amount(values[day][0]) for day in days}
    benchmark = {day: benchmark_in_cny(values[day][1:]) for day in days}
    if min(nav.values()) <= 0:
        raise ValueError("ETF_TRACKING_SAMPLE_VALUE_INVALID")
    mainland_pairs = set(zip(mainland, mainland[1:]))
    hk_days = sorted(hong_kong)
    shared_pairs = mainland_pairs & set(zip(hk_days, hk_days[1:]))
    spreads, unmatched = [], []
    for previous, current in zip(days, days[1:]):
        if (previous, current) not in shared_pairs:
            unmatched.append([previous, current])
            continue
        spreads.append((nav[current] / nav[previous] - benchmark[current] / benchmark[previous]) * 100)
    if len(spreads) < 2:
        raise ValueError("ETF_TRACKING_SAMPLE_SCOPE_MISMATCH")
    mean = sum(spreads) / len(spreads)
    daily_variance = sum((spread - mean) ** 2 for spread in spreads) / (len(spreads) - 1)
    return {"status": "MODELED", "start": days[0], "end": days[-1], "observations": len(spreads),
            "benchmark_symbol": code, "daily_tracking_error_pp": daily_variance.sqrt(),
            "excluded_interval_endpoints": unmatched,
            "annualized_tracking_error_pp": (daily_variance * 252).sqrt(),
            "source_sha256": fund["benchmark_sha256"], "nav_source_sha256": fund["nav_source_sha256"],
            "fx_source_sha256": fund.get("fx_source_sha256"),
            "action_review_sha256": sha256(action_raw).hexdigest()}


def compare_core_etfs(as_of):
    catalog = json.loads(CATALOG.read_bytes(), object_pairs_hook=unique_object)
    metrics = json.loads(METRICS.read_bytes(), object_pairs_hook=unique_object)
    archive = json.loads(CLOSE_NAV.read_bytes(), object_pairs_hook=unique_object)
    close_nav = reviewed_close_nav(archive, as_of)
    tracking = json.loads(TRACKING_ARCHIVE.read_bytes(), object_pairs_hook=unique_object)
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
            "tracking_error": tracking_error(tracking, as_of, symbol, benchmark),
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
