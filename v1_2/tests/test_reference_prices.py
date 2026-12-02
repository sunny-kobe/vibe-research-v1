from contextlib import closing
from datetime import date
import json

import pandas as pd
import pytest

from v1_1.etf_backtest import apply_observed_references
from v1_2.reference_prices import collect_reference, validate_reference
from v1_2.state import connect


DAY = date(2026, 12, 2)


def raw_quote(reference="2.400"):
    fields = [""] * 83
    fields[2], fields[30], fields[82] = "159915", "20261202104500", "CNY"
    for index, value in {3: "2.450", 4: reference, 37: "320", 32: "2.08",
                         9: "2.448", 19: "2.451", 10: "100", 20: "100",
                         47: "2.880", 48: "1.920"}.items():
        fields[index] = value
    return 'v_sz159915="' + "~".join(fields) + '";'


def capture(db, key, raw, source="tencent"):
    at = "2026-12-02T02:45:02+00:00"
    report = {"run_id": key, "report_version": "1.2", "results": {
        "159915": {"status": "PASS", "quote_time": "2026-12-02T10:45:00+08:00", "source": source}
    }, "config": {"engineering_assumptions": {"quote_max_age_seconds": 90}}}
    with db:
        db.execute("INSERT INTO rounds VALUES (?,?,?)", (key, at, json.dumps(report)))
        db.execute("""INSERT INTO attempts (round_id,scope,source,at,status,raw)
                      VALUES (?, 'quote:batch', 'tencent', ?, 'PASS', ?)""", (key, at, raw))


def frame(low=2.41, high=2.46):
    return pd.DataFrame({"open": [2.34, 2.44], "low": [2.3, low], "high": [2.36, high],
                         "close": [2.35, 2.45], "reference_verified": [False, False]},
                        index=pd.to_datetime(["2026-12-01", "2026-12-02"]))


def test_recover_only_observed_session_reference_and_bind_raw_ohlc(tmp_path):
    journal = tmp_path / "monitor.sqlite3"
    with closing(connect(journal)) as db:
        capture(db, "first", raw_quote())
        capture(db, "not-used", raw_quote("2.300"), source="eastmoney")
    record = collect_reference(journal, "sz159915", DAY)
    verified = validate_reference(record)
    assert verified["reference_price"] == 2.4
    assert len(record["captures"]) == 1
    archive = tmp_path / "references"
    archive.mkdir()
    (archive / "sz159915-2026-12-02.json").write_text(json.dumps(record))
    raw = frame()
    attached, used = apply_observed_references(raw, "159915.SZ", archive)
    assert len(used) == 1
    assert not attached.iloc[0]["reference_verified"]
    assert attached.iloc[1]["reference_verified"]
    assert attached.iloc[1]["raw_pre_close"] == 2.4
    assert attached.iloc[1]["raw_pre_close"] != attached.iloc[0]["close"]
    with pytest.raises(ValueError, match="REFERENCE_QUOTE_OUTSIDE_DAILY_RANGE"):
        apply_observed_references(frame(low=2.451, high=2.48), "159915.SZ", archive)


def test_research_does_not_hide_disagreement_or_changed_raw_source(tmp_path):
    journal = tmp_path / "raw.sqlite3"
    with closing(connect(journal)) as db:
        capture(db, "one", raw_quote())
    record = collect_reference(journal, "sz159915", DAY)
    record["captures"][0]["raw"] = raw_quote("2.3")
    with pytest.raises(ValueError, match="REFERENCE_RAW_HASH_MISMATCH"):
        validate_reference(record)

    with closing(connect(journal)) as db:
        capture(db, "two", raw_quote("2.300"))
    with pytest.raises(ValueError, match="REFERENCE_OBSERVATIONS_DISAGREE"):
        collect_reference(journal, "sz159915", DAY)


def test_existing_reference_or_limits_cannot_be_overwritten_by_conflicting_archive(tmp_path):
    journal = tmp_path / "capture.db"
    with closing(connect(journal)) as db:
        capture(db, "observed", raw_quote())
    (tmp_path / "sz159915-2026-12-02.json").write_text(json.dumps(collect_reference(journal, "sz159915", DAY)))
    daily = frame()
    daily.loc[pd.Timestamp(DAY), ["reference_verified", "raw_pre_close", "limit_up", "limit_down"]] = [True, 2.4, 2.77, 1.92]
    with pytest.raises(ValueError, match="REFERENCE_CONFLICTS_WITH_VERIFIED_BAR"):
        apply_observed_references(daily, "159915.SZ", tmp_path)
    with pytest.raises(ValueError, match="REFERENCE_ARCHIVE_UNAVAILABLE"):
        apply_observed_references(daily, "159915.SZ", tmp_path / "absent")
