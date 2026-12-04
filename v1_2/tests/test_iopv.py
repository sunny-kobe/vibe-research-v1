from datetime import datetime, timedelta
import json

import pytest

from v1_2.calendar import CN
from v1_2.iopv import iopv_observation, parse_iopv_snapshot


def quote_payload():
    timestamp = int(datetime(2026, 12, 4, 14, 0, tzinfo=CN).timestamp())
    row = {"f12": "520500", "f13": 1, "f124": timestamp, "f297": 20261204,
           "f441": 1.282, "f2": 1.281, "f402": 0.08}
    return {"rc": 0, "data": {"total": 1, "diff": [row]}}


def test_iopv_vendor_snapshot_time_is_not_a_field_timestamp():
    snapshot = parse_iopv_snapshot(json.dumps(quote_payload()))
    assert snapshot["value"] == 1.282
    assert snapshot["discount_pct_points"] == .08
    latest = datetime(2026, 12, 4, 14, 0, 30, tzinfo=CN)
    observation = iopv_observation(snapshot, latest, 90)
    assert observation["status"] == "UNVERIFIED_TIMESTAMP"
    assert "as_of" not in observation
    assert iopv_observation(snapshot, latest + timedelta(minutes=5), 90)["status"] == "STALE"
    assert iopv_observation(snapshot, latest - timedelta(minutes=1), 90)["status"] == "UNKNOWN"


@pytest.mark.parametrize("field,value,reason", [
    ("f12", "510300", "IDENTITY"),
    ("f13", 0, "IDENTITY"),
    ("f297", 20261203, "DATE_MISMATCH"),
    ("f402", -0.08, "DISCOUNT_MISMATCH"),
    ("f441", "-", "VALUE"),
])
def test_iopv_requires_consistent_identity_date_and_discount(field, value, reason):
    payload = quote_payload()
    payload["data"]["diff"][0][field] = value
    with pytest.raises(ValueError, match=reason):
        parse_iopv_snapshot(json.dumps(payload))
