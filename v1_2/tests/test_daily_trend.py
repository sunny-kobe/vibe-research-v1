from datetime import datetime, timedelta

from v1_2.calendar import CN, sessions
from v1_2.daily_trend import evaluate_daily_trend
from v1_2.market import Bar


ENDING = datetime(2026, 12, 1, tzinfo=CN)
AFTER_CLOSE = ENDING.replace(hour=16)


def history(last=ENDING, count=76):
    dates = []
    day = last
    while len(dates) < count:
        if sessions(day.date()):
            dates.append(day)
        day -= timedelta(days=1)
    bars = []
    for index, stamp in enumerate(reversed(dates)):
        value = (100 + index * 0.5 + max(index - 65, 0) ** 2 * .05) / 100
        bars.append(Bar(stamp, value, value, value + .01, value - .01, 200))
    return bars


def test_daily_candidates_show_complete_prices_and_independent_missing_s4_checks():
    rows = history()
    report = evaluate_daily_trend(rows, {"sh000300": rows}, ["sh000300"], AFTER_CLOSE, closing_verified=True)
    assert report["session_date"] == "2026-12-01"
    assert report["stages"]["S2"]["status"] == "CANDIDATE"
    assert report["stages"]["S3"]["status"] == "CANDIDATE"
    assert report["stages"]["S4"]["status"] == "UNKNOWN"
    assert report["stages"]["S4"]["price_pass"]
    assert "FUNDAMENTALS_VALUATION_AND_PORTFOLIO_REVIEW" in report["stages"]["S4"]["missing"]
    assert all(stage["buy_permission"] == "WITHHELD" for stage in report["stages"].values())


def test_reject_same_day_incomplete_and_missing_previous_session_bar():
    rows = history()
    intraday = ENDING.replace(hour=11)
    # Current unfinished bar is excluded. The genuine previous session remains usable.
    report = evaluate_daily_trend(rows, {"sh000300": rows}, ["sh000300"], intraday)
    assert report["session_date"] == "2026-11-30"
    assert report["latest_completed_close"] == rows[-2].close
    incomplete = evaluate_daily_trend(rows, {}, ["sh000300"], AFTER_CLOSE)
    assert incomplete["stages"]["S2"]["status"] == "UNKNOWN"
    assert "DAILY_CLOSE_NOT_CONFIRMED" in incomplete["stages"]["S2"]["missing"]
    missing = evaluate_daily_trend(rows[:-2] + rows[-1:], {}, ["sh000300"], AFTER_CLOSE, closing_verified=True)
    assert missing["stages"]["S3"]["status"] == "UNKNOWN"
    assert "CONTIGUOUS_DAILY_SESSIONS" in missing["stages"]["S3"]["missing"]


def test_quote_structure_does_not_imply_market_participation():
    rows = history()
    report = evaluate_daily_trend(rows, {"sh000300": rows[:-1]}, ["sh000300"], AFTER_CLOSE, closing_verified=True)
    assert report["stages"]["S2"]["price_pass"]
    assert report["stages"]["S2"]["status"] == "UNKNOWN"
    assert "SAME_DAY_PEER_PARTICIPATION" in report["stages"]["S2"]["missing"]


def test_worker_binds_confirmed_daily_peer_histories_and_reuses_closed_result(tmp_path, monkeypatch):
    from dataclasses import replace
    from v1_2.monitor import Monitor
    from v1_2.strategy import load_config
    from v1_2.tests.test_monitor import quote

    bars = history()

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return AFTER_CLOSE.astimezone(tz)

    def snapshots(keys, capture):
        capture("synthetic close quotes")
        return {key: replace(quote(AFTER_CLOSE, bars[-1].close), symbol=key,
                             lower=0.5, upper=3) for key in keys}, "synthetic close quotes"

    def daily(_symbol, start, end, period, capture):
        assert period == 101 and (end - start).days >= 120
        capture("synthetic daily history")
        return bars, "synthetic daily history"

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.tencent_quotes", snapshots)
    monkeypatch.setattr("v1_2.monitor.eastmoney_bars", daily)
    config = load_config()
    config["universe"] = {"159915": config["universe"]["159915"]}
    monitor = Monitor(config, tmp_path / "events.db", tmp_path / "unused.json", tmp_path / "latest.json")
    first = monitor.acquire(False)
    assert first["status"] == "CLOSED"
    assert first["daily_confirmed"]
    result = first["daily_trend"]["159915"]
    assert result["stages"]["S2"]["status"] == "CANDIDATE"
    assert all(source == "eastmoney" for source in result["evidence"]["peer_sources"].values())
    assert result["evidence"]["round_id"] == first["run_id"]
    assert sum(a["scope"].endswith(":101") for a in first["attempts"]) == 3
    later = monitor.acquire(False)
    assert later["daily_trend"] == first["daily_trend"]
    assert not later["attempts"]
