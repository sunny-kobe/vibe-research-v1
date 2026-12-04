from datetime import date, datetime, timedelta
from decimal import Decimal
import json

import pytest

from v1_2.calendar import HK
from v1_2.hk_participation_replay import minute_prices, participation_windows


DAY = date(2026, 12, 1)
SYMBOL = "hk00013"
REFERENCE = Decimal("10")


def test_hk_minute_identity_reference_and_duplicates():
    identity = [""] * 76
    identity[0], identity[2], identity[75] = "100", "00013", "HKD"
    session = {"date": "20261201", "prec": "10.000", "data": ["0934 11 100 1100"]}
    payload = {"code": 0, "data": {SYMBOL: {"qt": {SYMBOL: identity}, "data": [session]}}}

    assert minute_prices(json.dumps(payload), SYMBOL, DAY, REFERENCE) == {
        datetime(2026, 12, 1, 9, 34, tzinfo=HK): Decimal("11")
    }
    with pytest.raises(ValueError, match="HK_MINUTE_REFERENCE_MISMATCH"):
        minute_prices(json.dumps(payload), SYMBOL, DAY, Decimal("9"))
    session["data"] += ["0934 12 200 2300"]
    with pytest.raises(ValueError, match="HK_MINUTE_DUPLICATE_OR_INVALID"):
        minute_prices(json.dumps(payload), SYMBOL, DAY, REFERENCE)
    identity[75] = "CNY"
    with pytest.raises(ValueError, match="HK_MINUTE_IDENTITY"):
        minute_prices(json.dumps(payload), SYMBOL, DAY, REFERENCE)


def test_hk_breadth_replay_uses_only_prior_minutes_and_restarts_at_lunch():
    members = {SYMBOL: (REFERENCE,), "hk00460": (REFERENCE,)}
    early = datetime(2026, 12, 1, 9, 35, tzinfo=HK)
    later = early + timedelta(minutes=5)
    afternoon = early.replace(hour=13, minute=5)
    prices = {
        SYMBOL: {
            early - timedelta(minutes=1): Decimal("9"),
            early: Decimal("20"),
            later - timedelta(minutes=1): Decimal("11"),
            afternoon - timedelta(minutes=1): Decimal("11"),
        },
        "hk00460": {
            early - timedelta(minutes=1): Decimal("10"),
            later - timedelta(minutes=1): Decimal("11"),
            later + timedelta(minutes=5): Decimal("11"),
            afternoon - timedelta(minutes=1): Decimal("11"),
        },
    }

    windows = participation_windows(DAY, members, prices)
    assert len(windows) == 48
    first = windows[early.isoformat()]
    assert (first["advancing"], first["declining"], first["unchanged"], first["improving"]) == (0, 1, 1, None)
    assert windows[later.isoformat()]["improving"] is True
    missing = windows[(later + timedelta(minutes=5)).isoformat()]
    assert missing == {"status": "UNKNOWN", "covered": 0, "total": 2,
                       "minute_at": "2026-12-01T09:44:00+08:00"}
    assert windows[afternoon.isoformat()]["improving"] is None
    assert participation_windows(date(2026, 12, 5), members, prices) == {}
