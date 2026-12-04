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
