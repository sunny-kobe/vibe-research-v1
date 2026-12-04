from datetime import datetime, timezone

import pytest

from v1_2 import market_overview as overview


@pytest.mark.parametrize(("market", "market_code", "ticker", "timestamp", "offset"), [
    ("CN", "1", "000300", "20261204145500", "+08:00"),
    ("HK", "100", "HSI", "2026/12/04 14:55:00", "+08:00"),
    ("US", "200", ".INX", "2026-12-04 14:55:00", "-05:00"),
])
def test_market_index_times_and_reference(market, market_code, ticker, timestamp, offset):
    row = [""] * 35
    row[0], row[2], row[30] = market_code, ticker, timestamp
    row[3], row[4], row[32], row[33], row[34] = "110", "100", "10", "111", "109"
    received = datetime.fromisoformat("2026-12-04T15:00:00" + offset).astimezone(timezone.utc)
    record = overview.read_index(row, ticker, market, received)
    assert record["quote_time"] == "2026-12-04T14:55:00" + offset
    assert record["age_seconds"] == 300
    assert record["change_pct"] == 10
    assert record["status"] == "RECENT"
    row[32] = "90"
    with pytest.raises(ValueError, match="REFERENCE_CHANGE_MISMATCH"):
        overview.read_index(row, ticker, market, received)


def test_source_failure_is_explicit_for_every_index(monkeypatch):
    def failed(_):
        raise TimeoutError()

    monkeypatch.setattr(overview, "read", failed)
    payload = overview.market_overview()
    assert len(payload["indices"]) == 6
    assert payload["raw_sha256"] is None
    assert all(row["status"] == "UNKNOWN" and row["price"] is None and row["reason"] == "SOURCE_UNAVAILABLE"
               for row in payload["indices"])


def test_index_refuses_future_and_hides_expired_values():
    row = [""] * 35
    row[0], row[2], row[30] = "200", ".IXIC", "2026-12-04 13:00:00"
    row[3], row[4], row[32], row[33], row[34] = "110", "100", "10", "111", "109"
    before = datetime(2026, 12, 4, 17, 59, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="FUTURE_QUOTE"):
        overview.read_index(row, ".IXIC", "US", before)
    after = datetime(2026, 12, 12, 19, 0, tzinfo=timezone.utc)
    expired = overview.read_index(row, ".IXIC", "US", after)
    assert expired["status"] == "STALE"
    assert expired["price"] is None and expired["change_pct"] is None
    assert expired["quote_time"] == "2026-12-04T13:00:00-05:00"
