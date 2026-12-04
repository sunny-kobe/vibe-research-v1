"""Compare issuer-reported NAV returns and benchmark returns."""
import argparse
from datetime import date, datetime
import json
from pathlib import Path

from .accounts import amount, unique_object
from .calendar import CN
from .fund_disclosures import CATALOG
from .state import encode

METRICS = Path(__file__).with_name("core-etf-disclosed-metrics.json")


def compare_core_etfs(as_of):
    catalog = json.loads(CATALOG.read_bytes(), object_pairs_hook=unique_object)
    metrics = json.loads(METRICS.read_bytes(), object_pairs_hook=unique_object)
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
