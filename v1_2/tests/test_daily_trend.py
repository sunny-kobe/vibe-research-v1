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


def test_hsidi_close_updates_only_same_day_s2_s3_price_diagnostics():
    from v1_2.daily_trend import apply_hsidi_close

    report = evaluate_daily_trend(history(), {}, [], AFTER_CLOSE, closing_verified=True)
    assert report["stages"]["S2"]["status"] == "UNKNOWN"
    assert report["stages"]["S3"]["status"] == "UNKNOWN"
    valid = {"status": "PASS", "date": "2026-12-01",
             "comparison": {"status": "PASS", "improving": True}}
    ready = apply_hsidi_close(report, valid)
    assert ready["stages"]["S2"]["status"] == ready["stages"]["S3"]["status"] == "CANDIDATE"
    assert ready["stages"]["S4"] == report["stages"]["S4"]
    assert all(row["buy_permission"] == "WITHHELD" for row in ready["stages"].values())
    assert apply_hsidi_close(report, valid | {"date": "2026-11-30"}) == report
    weak = apply_hsidi_close(report, valid | {"comparison": {"status": "PASS", "improving": False}})
    assert weak["stages"]["S2"]["status"] == "NO_SIGNAL"
    changed = apply_hsidi_close(report, valid | {"comparison": {"status": "UNKNOWN"}})
    assert changed["stages"]["S3"]["missing"] == ["HSIDI_CLOSE_PARTICIPATION"]


def test_hsidi_close_comparison_blocks_roster_changes_and_checks_both_conditions():
    from decimal import Decimal

    from v1_2.hk_breadth import compare_close_breadth

    def members(changes):
        return {symbol: (Decimal(10), Decimal(change), Decimal(1)) for symbol, change in changes.items()}

    prior = members({"a": 1, "b": -1, "c": -1, "d": -1, "e": 0})
    still_weak = members({"a": 1, "b": 1, "c": -1, "d": -1, "e": -1})
    improved = members({"a": 1, "b": 1, "c": 1, "d": -1, "e": -1})
    assert compare_close_breadth(still_weak, prior) == {"status": "PASS", "previous_advancing": 1, "improving": False}
    assert compare_close_breadth(improved, prior)["improving"] is True
    assert compare_close_breadth({k: v for k, v in improved.items() if k != "e"}, prior)["reason"] == "HK_CLOSE_COHORT_CHANGED"


def test_worker_adds_hk_comparison_after_a_confirmed_mainland_close(tmp_path, monkeypatch):
    from v1_2.monitor import Monitor
    from v1_2.strategy import load_config

    clock = AFTER_CLOSE
    comparisons = []
    bars = history()

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    def fetch_hk_close(day, now, attempts):
        comparisons.append(now)
        if now.astimezone(CN).minute < 15:
            return {"status": "UNKNOWN", "reason": "HK_SESSION_CLOSE_PENDING"}
        return {"status": "PASS", "date": day.isoformat(),
                "comparison": {"status": "PASS", "improving": True}}

    def mainland_close(_, candidates, quotes, daily, stamp, rid, attempts):
        daily["520500"] = {"date": "2026-12-01"}
        return {"520500": evaluate_daily_trend(bars, {}, [], stamp, closing_verified=True)}

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.fetch_close_breadth", fetch_hk_close)
    monkeypatch.setattr(Monitor, "quotes", lambda *_: {})
    monkeypatch.setattr(Monitor, "closed_trends", mainland_close)
    config = load_config()
    config["universe"] = {"520500": config["universe"]["520500"]}
    worker = Monitor(config, tmp_path / "events.db", tmp_path / "ledger.json", tmp_path / "report.json")
    early = worker.acquire(False)
    assert early["daily_confirmed"] is True
    assert early["daily_trend"]["520500"]["stages"]["S2"]["status"] == "UNKNOWN"
    clock += timedelta(minutes=20)
    late = worker.acquire(False)
    assert late["daily_trend"]["520500"]["stages"]["S2"]["status"] == "CANDIDATE"
    assert worker.acquire(False)["daily_trend"] == late["daily_trend"]
    assert len(comparisons) == 2
