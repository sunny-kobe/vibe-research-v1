from datetime import date
from decimal import Decimal

from v1_2.etf_comparison import compare_core_etfs


def test_etf_comparison_respects_publication_and_keeps_each_disclosure_identity():
    assert compare_core_etfs(date(2026, 10, 26))["status"] == "NOT_YET_PUBLISHED"
    funds = {row["symbol"]: row for row in compare_core_etfs(date(2026, 10, 27))["funds"]}
    assert {symbol: row["tracking_difference_pp"] for symbol, row in funds.items()} == {
        "563360": Decimal(".57"), "159915": Decimal(".17"), "520500": Decimal(".18"),
    }
    assert funds["520500"]["annual_management_fee_pct"] == Decimal(".5")
    assert "估值汇率" in funds["520500"]["benchmark"]
    assert funds["520500"]["return_source"]["source"].endswith("#page=4")
    assert funds["520500"]["fee_source"]["source"].endswith("#page=30")


def test_etf_close_nav_review_uses_same_date_nav_and_reports_only_verified_turnover():
    before = compare_core_etfs(date(2026, 12, 4))["funds"]
    assert all(row["close_nav_review"] is None for row in before)
    funds = {row["symbol"]: row for row in compare_core_etfs(date(2026, 12, 5))["funds"]}
    row = funds["520500"]["close_nav_review"]
    assert row["sample_sessions"] == 20
    assert row["end"] == "2026-12-04"
    assert row["latest_close_cny"] == Decimal("1.281")
    assert row["latest_nav_cny"] == Decimal("1.2889")
    assert row["latest_premium_pct"] == (Decimal("1.281") / Decimal("1.2889") - 1) * 100
    assert row["turnover_cny"] == Decimal("859830000")


def test_etf_tracking_error_uses_daily_nav_relative_to_disclosed_benchmark():
    funds = {row["symbol"]: row for row in compare_core_etfs(date(2026, 12, 5))["funds"]}
    for symbol, expected, count in (("563360", ".192696", 62), ("159915", ".105108", 62),
                                    ("520500", ".819958", 58)):
        row = funds[symbol]["tracking_error"]
        assert row["observations"] == count
        assert row["annualized_tracking_error_pp"].quantize(Decimal(".000001")) == Decimal(expected)
    assert len(funds["520500"]["tracking_error"]["fx_source_sha256"]) == 2
    assert funds["520500"]["tracking_error"]["excluded_interval_endpoints"] == [
        ["2026-09-24", "2026-09-28"],
        ["2026-09-30", "2026-10-08"],
        ["2026-10-16", "2026-10-20"],
    ]
    assert funds["563360"]["tracking_error"]["excluded_interval_endpoints"] == []
