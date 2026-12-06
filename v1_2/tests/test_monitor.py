from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from subprocess import CompletedProcess
import subprocess
import sys
from unittest.mock import patch

import pandas as pd
import pytest

from v1_1.data_quality import envelope_records, fetch_endpoint, read_raw_rows
from v1_1.etf_backtest import (MemoryLoader, SymbolProvenance, build_cash_flow_schedule,
                              run_ma200_holdout, simulate_cash_flow_model, simulate_cost_sensitivity,
                              trading_rules)
from v1_1.s1_s4_shadow import evaluate_daily_frame
from v1_2.calendar import CN, completed_daily, latest_complete_end, phase
from v1_2.market import Bar, Quote, complete_bars, final_daily_bar, quote_quality
from v1_2 import monitor
from v1_2.monitor import Monitor, health_snapshot
from v1_2.state import connect, drain, queue, send
from v1_2.strategy import evaluate, load_config, structures, validate_hk_context


def ledger_frame(days, opens, closes=None):
    return pd.DataFrame({"open": opens, "close": closes or opens, "raw_pre_close": opens,
                         "reference_verified": True}, index=pd.to_datetime(days))


def test_independent_fees_cash_and_returns_from_one_ledger():
    frame = ledger_frame(["2026-04-01", "2026-05-06", "2026-06-01"], [10, 10, 10], [10, 9, 11])
    result = simulate_cash_flow_model(frame, "monthly_external", 1005, market="CN", symbol="159915")
    assert [row["fee"] for row in result["trades"]] == [5, 5, 5]
    assert [row["cash_after"] for row in result["trades"]] == [0, 0, 0]
    assert min(row["cash"] for row in result["equity"]) == 0
    assert result["fees"] == 15
    assert result["final_value"] == 3300
    assert result["total_return"] == pytest.approx(3300 / 3015 - 1)
    assert result["max_drawdown"] == pytest.approx(min(row["unit_nav"] for row in result["equity"]) - 1)


def test_fees_reserved_and_market_selected_explicitly():
    frame = ledger_frame(["2026-04-01", "2026-04-02"], [10, 10])
    cn = simulate_cash_flow_model(frame, "buy_hold", 1000, market="CN", symbol="159915")
    us = simulate_cash_flow_model(frame, "buy_hold", 1000, market="US")
    assert cn["trades"] == []
    assert us["trades"][0]["quantity"] == 100
    assert us["fees"] == 0
    assert trading_rules("CN", "etf", "159915").fee(10000, "SELL") == 5
    assert trading_rules("CN", "stock", "601899").fee(10000, "SELL") == 10


def test_manual_xirr_and_unverified_cn_reference():
    frame = ledger_frame(["2025-12-01", "2026-12-01"], [10, 10], [10, 11])
    result = simulate_cash_flow_model(frame, "buy_hold", 1000)
    assert result["cash_flows"] == [{"date": "2025-12-01", "amount": -1000},
                                    {"date": "2026-12-01", "amount": 1100}]
    assert result["xirr"] == pytest.approx(.10)
    frame["reference_verified"] = False
    blocked = simulate_cash_flow_model(frame, "buy_hold", 1005, market="CN", symbol="159915")
    assert not blocked["trades"]
    assert blocked["blocked"][0]["reason"] == "EXCHANGE_REFERENCE_NOT_VERIFIED"


def test_six_batches_do_not_depend_on_future_and_ma_uses_prior_close():
    days = pd.date_range("2025-01-02", periods=220, freq="B")
    short = build_cash_flow_schedule(days[:65], "six_batches", 6000)
    assert build_cash_flow_schedule(days, "six_batches", 6000)[:len(short)] == short
    frame = ledger_frame(days, [10] * 220, [10] * 199 + [20] + [10] * 20)
    assert simulate_cash_flow_model(frame, "ma200", 1000)["reason"] == "MA200_WARMUP_MISSING"
    result = simulate_cash_flow_model(frame, "ma200", 1000, start=days[200].date())
    assert [row["side"] for row in result["trades"]] == ["BUY", "SELL"]
    assert result["trades"][0]["date"] == days[200].date().isoformat()


def test_prefunded_deploys_cash_on_six_preplanned_batches():
    days = pd.date_range("2026-01-02", periods=101, freq="B")
    frame = ledger_frame(days, [10] * len(days))
    result = simulate_cash_flow_model(frame, "prefunded", 600, market="US")
    expected_days = days[[0, 20, 40, 60, 80, 100]]
    assert [trade["date"] for trade in result["trades"]] == [day.date().isoformat() for day in expected_days]
    assert [trade["quantity"] for trade in result["trades"]] == [10] * 6
    assert result["cash_flows"] == [{"date": days[0].date().isoformat(), "amount": -600},
                                    {"date": days[-1].date().isoformat(), "amount": 600}]


def test_backtest_reports_daily_capital_exposure_from_same_ledger():
    days = pd.date_range("2026-01-02", periods=101, freq="B")
    frame = ledger_frame(days, [10] * len(days))
    result = simulate_cash_flow_model(frame, "prefunded", 600, market="US")
    exposures = [row["capital_exposure"] for row in result["equity"]]
    assert exposures[0] == pytest.approx(1 / 6)
    assert exposures[20] == pytest.approx(2 / 6)
    assert exposures[-1] == pytest.approx(1)
    assert result["max_capital_exposure"] == pytest.approx(1)
    assert result["average_capital_exposure"] == pytest.approx(sum(exposures) / len(exposures))


def test_cost_sensitivity_reuses_cash_flow_schedule_and_same_ledger():
    days = pd.date_range("2026-01-02", periods=101, freq="B")
    frame = ledger_frame(days, [10] * len(days))
    report = simulate_cost_sensitivity(
        frame, "prefunded", 600, market="US", symbol="VOO",
        scenarios=[{"label": "base"}, {"label": "stress", "commission_multiplier": 2,
                                  "slippage_ticks": 2}],
    )
    assert report["status"] == "PASS"
    assert report["scenarios"][0]["metrics"]["fees"] == 0
    assert report["scenarios"][1]["metrics"]["final_value"] < report["scenarios"][0]["metrics"]["final_value"]
    assert report["scenarios"][1]["metrics"]["fees"] == 0
    assert report["scenarios"][0]["blocked"] == report["scenarios"][1]["blocked"] == []
    assert len(report["cash_flow_schedule"]) == 1


def test_time_weighted_return_values_old_shares_at_open_before_contribution():
    frame = ledger_frame(["2025-01-02", "2025-02-03"], [10, 20])
    ledger = simulate_cash_flow_model(frame, "monthly_external", 100)
    assert ledger["total_return"] == pytest.approx(.5)
    assert ledger["time_weighted_return"] == pytest.approx(1.0)


def test_cost_sensitivity_missing_warmup_and_execution_evidence():
    frame = ledger_frame(["2026-04-01", "2026-04-02"], [10, 10])
    warmup = simulate_cost_sensitivity(frame, "ma200", 1005)
    assert warmup["status"] == "NOT_VERIFIED"
    assert warmup["scenarios"][0]["reason"] == "MA200_WARMUP_MISSING"
    assert warmup["scenarios"][0]["metrics"] is None

    frame.loc[:, "raw_pre_close"] = 8
    blocked = simulate_cost_sensitivity(frame, "buy_hold", 2000, "CN", symbol="159915")
    assert blocked["scenarios"][0]["metrics"] is None
    assert blocked["scenarios"][0]["blocked"][0]["reason"] == "LIMIT_OR_UNFILLABLE"


def test_cost_sensitivity_buy_does_not_slip_through_price_limit():
    frame = ledger_frame(["2026-04-01", "2026-04-02"], [11.998, 11.998])
    frame.loc[:, "raw_pre_close"] = 10
    report = simulate_cost_sensitivity(
        frame, "buy_hold", 2000, "CN", symbol="159915",
        scenarios=[{"label": "base"}, {"label": "stress", "slippage_ticks": 2}],
    )
    base, stress = report["scenarios"]
    assert base["metrics"]["fees"] == 5
    assert stress["metrics"] is None
    assert stress["blocked"][0]["reason"] == "LIMIT_OR_UNFILLABLE"


def test_holdout_uses_separate_ledgers_and_never_trades_within_warmup(tmp_path, monkeypatch):
    days = pd.date_range("2024-01-01", periods=230, freq="B")
    loader = MemoryLoader(tmp_path)
    loader._cache["VOO"] = ledger_frame(days, [10] * 230, [10] * 199 + [12] + [10] * 30)
    loader.provenance["VOO"] = SymbolProvenance(code="VOO", market="us_equity", endpoint="synthetic")
    loader.metadata["VOO"] = {"data_hash": "synthetic"}
    scenarios = tmp_path / "costs.json"
    scenarios.write_text('[{"label":"base"},{"label":"stress","slippage_ticks":2}]')
    monkeypatch.setenv("VIBE_COST_SENSITIVITY", str(scenarios))
    start, split, end = (str(days[index].date()) for index in (200, 213, 229))
    report = run_ma200_holdout("VOO", start, split, end, 500, tmp_path, loader=loader)
    first, second = (report["windows"][key] for key in ("in_sample", "holdout"))
    assert first["end"] < second["start"]
    assert all(window["state"] == "COMPARABLE_PRICE_MODEL" for window in (first, second))
    for name, left, right in (("in_sample", start, str(days[212].date())), ("holdout", split, end)):
        ma = json.loads((tmp_path / name / "VOO-ma200/result.json").read_text())
        passive = json.loads((tmp_path / name / "VOO-buy_hold/result.json").read_text())
        assert ma["ledger"]["cash_flows"] == passive["ledger"]["cash_flows"] == [
            {"date": left, "amount": -500}, {"date": right, "amount": 500}]
        assert all(left <= trade["date"] <= right for trade in ma["ledger"]["trades"])
        assert ma["cost_sensitivity"]["scenario_sha256"] == passive["cost_sensitivity"]["scenario_sha256"]


def test_snapshot_association_and_wrong_date():
    common = {"symbol": "sz159915", "market": "CN", "source": "tencent", "period": "2026-12-01", "raw_ref": "fresh"}
    fields = {"price": 2.4, "amount": 23000, "change_pct": 1.01, "quote_time": "20261201100201"}
    evidence = [common | {"field": key, "value": value} for key, value in fields.items()]
    evidence += [common | {"field": "other", "raw_ref": "other", "value": 1},
                 common | {"field": "last_close", "value": 2.3, "quote_time": "20261130100201"}]
    envelope = {"status": "ok", "symbol": "sz159915", "market": "CN",
                "fetched_at": "2026-12-01T10:02:30+08:00", "evidence": evidence}
    rows = {r.field: r for r in envelope_records(envelope, "tx_quote")}
    for field in fields:
        assert rows[field].quote_time == "2026-12-01T10:02:01+08:00"
        assert rows[field].quote_age_seconds == 29
        assert rows[field].vendor_delay_seconds is None
    assert rows["other"].quote_time is None
    assert rows["last_close"].field_status == "FAIL"


def test_failed_request_cannot_read_previous_cache(tmp_path):
    old = tmp_path / "fetch"
    old.mkdir()
    (old / "tx_kline.json").write_text('{"status":"ok"}')
    with patch("v1_1.data_quality.subprocess.run", return_value=CompletedProcess([], 2, "", "failed")):
        result = fetch_endpoint("tx_kline", "159915", out_root=tmp_path)
    assert result["envelope"]["status"] == "failed"
    assert result["out_dir"] != str(tmp_path)
    assert read_raw_rows(result) == []


@pytest.mark.parametrize("endpoint", ["fetch_trade_calendar", "fetch_pe_history"])
def test_legacy_endpoint_uses_the_registered_standalone_script(tmp_path, endpoint):
    output = json.dumps({"status": "ok", "symbol": "601899", "market": "SH", "evidence": []})
    with patch("v1_1.data_quality.subprocess.run", return_value=CompletedProcess([], 0, output, "")) as runner:
        result = fetch_endpoint(endpoint, "601899", out_root=tmp_path)
        cmd = runner.call_args.args[0]
    assert result["envelope"]["status"] == "ok"
    assert Path(cmd[1]).name == f"{endpoint}.py"
    assert cmd[2:] == ["--symbol", "601899", "--out-dir", result["out_dir"]]


def test_legacy_arguments_fail_before_running_a_script(tmp_path):
    with patch("v1_1.data_quality.subprocess.run") as runner:
        result = fetch_endpoint("fetch_pe_history", "601899", {"years": 2}, out_root=tmp_path)
    assert result["envelope"]["errors"] == [{"error": "LEGACY_ENDPOINT_ARGS_UNSUPPORTED"}]
    runner.assert_not_called()


def quote(at, price=10.06):
    return Quote("sz159915", at, at.isoformat(), price, 10, 8e7, 1, price - .001, price, 1000, 1000, 12, 8)


def test_freshness_is_contextual_and_trading_date_required():
    now = datetime(2026, 12, 1, 10, 30, tzinfo=CN)
    q = quote(now - timedelta(seconds=91))
    assert quote_quality(q, q.symbol, now, 90)["status"] == "UNKNOWN"
    assert quote_quality(q, q.symbol, now, 90, "historical")["status"] == "PASS"
    old = replace(q, at=q.at - timedelta(days=1))
    assert "WRONG_TRADING_DATE" in quote_quality(old, q.symbol, now, 90)["errors"]
    assert quote_quality(replace(q, at=now - timedelta(seconds=30)), q.symbol, now, 90)["status"] == "PASS"


def test_health_snapshot_distinguishes_missing_stale_and_degraded_reports():
    now = datetime(2026, 12, 1, 10, 30, tzinfo=CN)
    assert health_snapshot({}, now, 180)["health_status"] == "UNKNOWN"
    stale = {"at": (now - timedelta(seconds=181)).isoformat(), "status": "LUNCH"}
    assert health_snapshot(stale, now, 180)["health_status"] == "STALE"
    lunch = {"at": now.isoformat(), "status": "LUNCH", "data_health": "PASS"}
    assert health_snapshot(lunch, now, 180)["health_status"] == "PASS"
    degraded = {"at": now.isoformat(), "status": "DEGRADED", "data_health": "DEGRADED"}
    assert health_snapshot(degraded, now, 180)["health_status"] == "DEGRADED"
    calendar_unknown = {"at": now.isoformat(), "status": "CALENDAR_NOT_VERIFIED", "data_health": "NOT_CHECKED"}
    assert health_snapshot(calendar_unknown, now, 180)["health_status"] == "UNKNOWN"


def test_health_strict_mode_returns_nonzero_for_missing_report(tmp_path):
    result = subprocess.run([sys.executable, "-m", "v1_2.monitor", "health", "--strict",
                             "--db", str(tmp_path / "missing.sqlite3")],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert json.loads(result.stdout)["health_status"] == "UNKNOWN"


def test_quote_quality_separates_quote_age_from_vendor_delay():
    now = datetime(2026, 12, 1, 10, 30, tzinfo=CN)
    q = quote(now)
    checked = quote_quality(q, q.symbol, now + timedelta(seconds=10), 90,
                            received_at=now + timedelta(seconds=2))
    assert checked["quote_age_seconds"] == 10
    assert checked["vendor_delay_seconds"] == 2
    ahead = quote_quality(q, q.symbol, now + timedelta(seconds=10), 90,
                          received_at=now - timedelta(seconds=1))
    assert ahead["status"] == "UNKNOWN"
    assert "VENDOR_TIMESTAMP_AHEAD_OF_RECEIPT" in ahead["errors"]


def test_daily_completion_and_lunch():
    now = datetime(2026, 12, 1, 15, 10, tzinfo=CN)
    q = quote(now, 10)
    row = Bar(now.replace(hour=0, minute=0), 10, 10, 11, 9, 100)
    assert final_daily_bar([row], now, q) == row
    assert completed_daily(now.date(), now, True)
    assert not completed_daily(now.date(), now, False)
    intraday = now.replace(hour=14)
    assert final_daily_bar([row], intraday, replace(q, at=intraday)) is None
    assert phase(now.replace(hour=12)) == "LUNCH"
    assert phase(now.replace(month=10, day=1)) == "CLOSED"
    history = ledger_frame(["2026-12-01"], [10])
    assert evaluate_daily_frame("159915", history, pd.DataFrame(), as_of=pd.Timestamp(now),
                                close_confirmed=True)["daily_complete"] is True


def test_cutoff_ignores_future_and_rejects_conflicting_duplicates():
    open_ = datetime(2026, 12, 1, 9, 30, tzinfo=CN)
    first = Bar(open_ + timedelta(minutes=5), 1, 1, 1.1, .9, 10)
    second = replace(first, end=first.end + timedelta(minutes=5))
    now = second.end + timedelta(seconds=3)
    assert latest_complete_end(now, 8) == first.end
    assert complete_bars([second, first, first], first.end) == [first]
    with pytest.raises(ValueError, match="conflicting"):
        complete_bars([first, replace(first, volume=99)], first.end)
    with pytest.raises(ValueError, match="missing"):
        complete_bars([second], second.end)


def example_bars(path, resistance=10.9):
    # Synthetic fixture, including a confirmed high well before either setup.
    base = [(9.91, 9.95, 9.99, 9.88, 100)] * 8
    if path == "S1-A":
        base[2] = (9.9, 9.94, 9.99, 9.8, 100)
        tail = [(9.95, 10.01, 10.04, 9.94, 150), (9.95, 9.9, 9.98, 9.81, 55),
                (9.9, 9.94, 9.98, 9.85, 60), (9.94, 10.06, 10.07, 9.93, 130)]
    else:
        base[2] = (9.93, 9.99, 10.025, 9.91, 100)
        tail = [(9.99, 10.04, 10.045, 9.98, 140), (10.04, 10.03, 10.041, 10.026, 60),
                (10.03, 10.035, 10.04, 10.027, 58), (10.035, 10.06, 10.07, 10.03, 130)]
    prefix = [(9.95, 10, 10.01, 9.92, 100), (10, 10.02, resistance, 9.95, 100),
              (10, 9.95, 10.035, 9.92, 100)]
    start = datetime(2026, 12, 1, 9, 35, tzinfo=CN)
    return [Bar(start + timedelta(minutes=5 * i), *row) for i, row in enumerate(prefix + base + tail)]


@pytest.mark.parametrize("path", ["S1-A", "S1-B"])
def test_s1_paths_and_funding_independent(tmp_path, path):
    cfg = load_config()
    bars = example_bars(path)
    now = bars[-1].end + timedelta(seconds=12)
    q = quote(now)
    params = cfg["engineering_assumptions"]
    assert structures(bars, params)[path]["status"] == "STRUCTURE"
    assert structures(bars[:-1] + [replace(bars[-1], volume=1)], params)[path]["status"] == "NO_SIGNAL"
    unknown = evaluate("159915", bars, None, "UNKNOWN", {}, cfg, now, tmp_path / "missing")
    assert unknown[path]["status"] == "UNKNOWN"
    peers = {"market": 1.0, "weight": 0.5}
    prior = [replace(bar, end=bar.end - timedelta(days=1)) for bar in bars]
    assert evaluate("159915", bars, q, "PASS", peers, cfg, now, tmp_path / "missing")[path]["status"] == "UNKNOWN"
    result = evaluate("159915", bars, q, "PASS", peers, cfg, now, tmp_path / "missing", prior_bars=prior)[path]
    assert result["status"] == "TECHNICAL_TRIGGER"
    assert result["buy_permission"] == "WITHHELD"
    assert result["funding"]["status"] == "PENDING_VERIFICATION"
    near = evaluate("159915", example_bars(path, 10.075), q, "PASS", peers, cfg, now,
                    tmp_path / "missing", prior_bars=prior)[path]
    assert near["status"] == "REJECTED"
    assert near["near_pressure"] == 10.075
    assert not near["conditions"]["reward_risk"]


def test_hk_context_requires_timestamped_index_breadth_iopv_fx_and_premium():
    cfg = load_config()
    now = datetime(2026, 12, 1, 10, 30, tzinfo=CN)
    quote_value = quote(now, 10.06)
    complete = {
        "session": "IN_SESSION",
        "index": {"value": 1000, "change_pct": 1.2, "as_of": now.isoformat(), "source_ref": "synthetic-index"},
        "breadth": {"advancing": 35, "declining": 15, "total": 60, "improving": True,
                    "as_of": now.isoformat(), "source_ref": "synthetic-breadth"},
        "iopv": {"value": 10.0, "as_of": now.isoformat(), "source_ref": "synthetic-iopv"},
        "fx": {"currency": "HKD", "cny_per_hkd": 0.92, "as_of": now.isoformat(), "source_ref": "synthetic-fx"},
    }
    checked = validate_hk_context(complete, quote_value, now, cfg["engineering_assumptions"])
    assert checked["status"] == "PASS"
    assert checked["premium_pct"] == pytest.approx(.006)
    incomplete = dict(complete)
    incomplete["breadth"] = {**complete["breadth"], "improving": False}
    incomplete["fx"] = {**complete["fx"], "currency": "USD"}
    checked = validate_hk_context(incomplete, quote_value, now, cfg["engineering_assumptions"])
    assert checked["status"] == "UNKNOWN"
    assert "HK_BREADTH_NOT_IMPROVING" in checked["missing"]
    assert "HK_FX_EVIDENCE" in checked["missing"]


def test_notification_dedupe_retry_and_shadow(tmp_path):
    start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    attempts = []
    def sender(key, body):
        attempts.append(key)
        if len(attempts) == 1:
            raise OSError("simulated timeout")
        return {"status": "SIMULATED"}

    with closing(connect(tmp_path / "state.db")) as db:
        with db:
            queue(db, "x", "[TEST] fixture", "TEST", start.isoformat())
            queue(db, "x", "[TEST] fixture", "TEST", start.isoformat())
            queue(db, "real", "signal", "SIGNAL", start.isoformat())
        drain(db, sender, now=start)
        drain(db, sender, now=start + timedelta(seconds=5))
        drain(db, sender, now=start + timedelta(seconds=20))
        drain(db, sender, now=start + timedelta(seconds=60))
        assert attempts == ["x", "x"]
        assert sorted(db.execute("SELECT id,state,tries FROM outbox")) == [
            ("real", "SUPPRESSED", 0), ("x", "ACCEPTED", 2)]


def test_lark_test_command_retries_with_the_same_request_id(tmp_path, monkeypatch, capsys):
    clock = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    request_keys = []

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    def advance(seconds):
        nonlocal clock
        clock += timedelta(seconds=seconds)

    def cli(command, **options):
        request_keys.append(command[command.index("--idempotency-key") + 1])
        assert "[TEST]" in command[command.index("--text") + 1]
        if len(request_keys) == 1:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return CompletedProcess(command, 0, '{"ok":true,"data":{"message_id":"om_fixture"}}', "")

    path = tmp_path / "test.sqlite3"
    monkeypatch.setenv("VIBE_LARK_USER_ID", "ou_fixture")
    monkeypatch.setattr(subprocess, "run", cli)
    monkeypatch.setattr("v1_2.state.datetime", Frozen)
    monkeypatch.setattr(monitor, "datetime", Frozen)
    monkeypatch.setattr(monitor, "sleep", advance)
    monkeypatch.setattr(sys, "argv", ["monitor", "notify-test", "--channel", "lark", "--db", str(path)])
    monitor.main()

    result = json.loads(capsys.readouterr().out)
    assert result["receipt"] == {"status": "API_ACCEPTED", "channel": "lark", "message_id": "om_fixture"}
    assert len(request_keys) == 2 and len(set(request_keys)) == 1
    with closing(connect(path)) as db:
        assert list(db.execute("SELECT state, tries FROM outbox")) == [("ACCEPTED", 2)]
        assert list(db.execute("SELECT state FROM delivery_attempts ORDER BY id")) == [("PENDING",), ("ACCEPTED",)]


def test_notification_test_reports_keychain_failure_without_storing_cli_output(tmp_path, monkeypatch):
    cli_error = json.dumps({"ok": False, "error": {"message": "keychain not initialized", "secret": "fixture"}})
    monkeypatch.setattr(subprocess, "run", lambda command, **_: CompletedProcess(command, 1, "", cli_error))
    monkeypatch.setenv("VIBE_LARK_USER_ID", "ou_fixture")
    now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    with closing(connect(tmp_path / "test.sqlite3")) as db:
        with db:
            queue(db, "test", "[TEST] fixture", "TEST", now.isoformat())
        drain(db, lambda key, body: send("lark", key, body), now=now, test_id="test")
        state, tries, receipt = db.execute("SELECT state, tries, receipt FROM outbox").fetchone()
        assert (state, tries, json.loads(receipt)) == ("FAILED", 1, {"error": "LARK_KEYCHAIN_NOT_INITIALIZED"})


def test_malformed_lark_receipt_is_a_logged_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_LARK_USER_ID", "ou_fixture")
    monkeypatch.setattr(subprocess, "run", lambda command, **_: CompletedProcess(command, 0, "[]", ""))
    now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    with closing(connect(tmp_path / "test.sqlite3")) as db:
        with db:
            queue(db, "signal", "fixture", "SIGNAL", now.isoformat())
        drain(db, lambda key, body: send("lark", key, body), now=now, shadow=False)
        state, tries, receipt = db.execute("SELECT state, tries, receipt FROM outbox").fetchone()
        assert (state, tries, json.loads(receipt)) == ("PENDING", 1, {"error": "LARK_RECEIPT_INVALID"})


def test_lark_webhook_posts_text_and_records_provider_receipt(monkeypatch):
    requests = []

    class Response:
        status = 200

        def read(self, *_):
            return b'{"code":0,"msg":"success"}'

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setenv("VIBE_LARK_WEBHOOK_URL", "https://example.test/lark-hook")
    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    receipt = send("lark-webhook", "notification-1", "[TEST] webhook")

    assert receipt == {"status": "API_ACCEPTED", "channel": "lark-webhook", "code": 0}
    request, timeout = requests[0]
    assert timeout == 10
    assert request.full_url == "https://example.test/lark-hook"
    assert request.get_header("Content-type") == "application/json; charset=utf-8"
    assert request.get_header("X-vibe-notification-id") == "notification-1"
    assert json.loads(request.data) == {
        "msg_type": "text", "content": {"text": "[TEST] webhook"}
    }


def test_telegram_posts_text_and_records_message_id(monkeypatch):
    requests = []

    class Response:
        status = 200

        def read(self, *_):
            return b'{"ok":true,"result":{"message_id":42}}'

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setenv("VIBE_TELEGRAM_BOT_TOKEN", "123:fixture")
    monkeypatch.setenv("VIBE_TELEGRAM_CHAT_ID", "987654")
    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    receipt = send("telegram", "notification-2", "[TEST] telegram")

    assert receipt == {"status": "API_ACCEPTED", "channel": "telegram", "message_id": 42}
    request, timeout = requests[0]
    assert timeout == 10
    assert request.full_url == "https://api.telegram.org/bot123:fixture/sendMessage"
    assert json.loads(request.data) == {
        "chat_id": "987654", "text": "[TEST] telegram", "disable_web_page_preview": True
    }


def test_webhook_configuration_errors_do_not_expose_secrets(monkeypatch):
    monkeypatch.setenv("VIBE_LARK_WEBHOOK_URL", "https://example.test/lark-hook")
    monkeypatch.delenv("VIBE_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("VIBE_TELEGRAM_CHAT_ID", raising=False)

    with pytest.raises(ValueError, match="TELEGRAM_BOT_NOT_CONFIGURED"):
        send("telegram", "notification-3", "body")

    monkeypatch.setenv("VIBE_LARK_WEBHOOK_URL", "http://example.test/lark-hook")
    with pytest.raises(ValueError, match="WEBHOOK_HTTPS_URL_REQUIRED"):
        send("lark-webhook", "notification-4", "body")


def test_event_survives_restart_until_invalidated(tmp_path):
    cfg = load_config()
    monitor = Monitor(cfg, tmp_path / "monitor.db", tmp_path / "private.json", tmp_path / "report.json")
    now = datetime(2026, 12, 1, 10, tzinfo=CN)
    stage = {"invalidation": 9.9, "do_not_chase_above": 10.5, "funding": {"status": "PENDING_VERIFICATION"}}
    with closing(connect(monitor.db_path)) as db, db:
        monitor.trigger(db, "159915", "S1-A", now, now, stage)
        monitor.trigger(db, "159915", "S1-A", now + timedelta(minutes=5), now, stage)
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
    with closing(connect(monitor.db_path)) as db, db:
        monitor.invalidate(db, "159915", quote(now, 9.8), now)
        assert db.execute("SELECT close_reason FROM events").fetchone() == ("STRUCTURE_INVALIDATED",)
        assert not list(db.execute("SELECT * FROM outbox"))


def test_worker_records_fresh_source_trigger_and_feed_failure(tmp_path, monkeypatch):
    bars = example_bars("S1-A")
    now = bars[-1].end + timedelta(seconds=10)
    last = bars[-1]
    prior = [replace(bar, end=bar.end - timedelta(days=1)) for bar in bars[:-1]]
    prior.append(replace(last, end=last.end - timedelta(days=1), high=last.close))
    for i in range(len(bars), 48):
        stamp = (last.end.replace(hour=9, minute=35) + timedelta(minutes=5 * i)
                 if i < 24 else last.end.replace(hour=13, minute=5) + timedelta(minutes=5 * (i - 24)))
        prior.append(Bar(stamp - timedelta(days=1), 9.94, 10.04, 10.05, 9.93, 110))
    config = load_config()
    config["universe"] = {key: config["universe"][key] for key in ["159915"]}
    service = Monitor(config, tmp_path / "events.db", tmp_path / "missing.json", tmp_path / "latest.json")

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def native(keys, capture):
        capture("SYNTHETIC_NATIVE")
        return {key: replace(quote(now), symbol=key) for key in keys}, "SYNTHETIC_NATIVE"

    def east(_symbol, _start, _end, _period, capture):
        capture("SYNTHETIC_BARS")
        return bars + prior, "SYNTHETIC_BARS"

    def failed(*_):
        raise OSError("SYNTHETIC_NETWORK_FAILURE")

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.tencent_quotes", native)
    monkeypatch.setattr("v1_2.monitor.eastmoney_bars", east)
    report = service.acquire(False)
    stage = report["results"]["159915"]["stages"]["S1-A"]
    assert stage["status"] == "TECHNICAL_TRIGGER"
    assert stage["funding"]["status"] == "PENDING_VERIFICATION"
    assert stage["same_slot_volume"]["prior_date"] == "2026-11-30"
    assert report["minute_health"] == "PASS"
    assert report["strategy_readiness"] == "READY"

    def stale_peer(keys, capture):
        quotes, raw = native(keys, capture)
        peer = "sz399006"
        earlier = bars[-1].end - timedelta(seconds=1)
        quotes[peer] = replace(quotes[peer], at=earlier)
        return quotes, raw

    with monkeypatch.context() as peers_only:
        peers_only.setattr("v1_2.monitor.tencent_quotes", stale_peer)
        uncovered = service.acquire(False)
    assert uncovered["status"] == "IN_SESSION"
    assert uncovered["data_health"] == "PASS"
    assert uncovered["strategy_readiness"] == "PARTIAL"
    assert "SYNCHRONIZED_PARTICIPATION" in uncovered["results"]["159915"]["stages"]["S1-A"]["missing"]

    now += timedelta(seconds=45)
    repeated = service.acquire(False)
    repeated_stage = repeated["results"]["159915"]["stages"]["S1-A"]
    assert repeated_stage["evidence"]["bar_round_id"] == report["run_id"]
    assert repeated_stage["evidence"]["quote"]["at"] != stage["evidence"]["quote"]["at"]
    assert [a["status"] for a in repeated["attempts"] if a["scope"].endswith(":5")] == ["REUSED"]

    now = bars[-1].end + timedelta(minutes=5, seconds=10)
    monkeypatch.setattr("v1_2.monitor.eastmoney_bars", failed)
    monkeypatch.setattr("v1_2.monitor.tencent_bars", failed)
    missing = service.acquire(False)
    unavailable = missing["results"]["159915"]["stages"]["S1-A"]
    assert unavailable["status"] == "UNKNOWN"
    assert unavailable["evidence"]["bar_round_id"] is None
    assert missing["quote_health"] == "PASS"
    assert missing["minute_health"] == "DEGRADED"
    assert missing["status"] == "DEGRADED"
    monkeypatch.setattr("v1_2.monitor.tencent_quotes", failed)
    monkeypatch.setattr("v1_2.monitor.eastmoney_quote", failed)
    next_report = service.acquire(False)
    assert next_report["results"]["159915"]["stages"]["S1-A"]["status"] == "UNKNOWN"
    assert next_report["latest_valid_quote_at"] == missing["latest_valid_quote_at"]
    with closing(connect(service.db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
        found = db.execute("SELECT source,raw FROM attempts WHERE round_id=? AND scope=?",
                           (report["run_id"], "sz159915:5")).fetchone()
        assert found == ("eastmoney", "SYNTHETIC_BARS")


def test_closing_auction_does_not_count_as_live_outage(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, 14, 57, 15, tzinfo=CN)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def no_continuous_quote(*_):
        pytest.fail("continuous-book quote should not be requested during auction")

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.tencent_quotes", no_continuous_quote)
    service = Monitor(load_config(), tmp_path / "events.db", tmp_path / "unused.json", tmp_path / "latest.json")
    result = service.acquire(False)
    assert result["status"] == "CLOSING_AUCTION"
    assert result["quote_health"] == "NOT_CHECKED"
    assert result["strategy_readiness"] == "NOT_EVALUATED"
    assert result["attempts"] == []


@pytest.mark.parametrize(("hour", "minute", "second", "phase_after"),
                         [(11, 29, 58, "LUNCH"), (14, 56, 58, "CLOSING_AUCTION")])
def test_retry_finishing_after_boundary_does_not_report_false_outage(tmp_path, monkeypatch, hour, minute, second, phase_after):
    now = datetime(2026, 12, 1, hour, minute, second, tzinfo=CN)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    cfg = load_config()
    cfg["mode"] = "enabled"
    cfg["universe"] = {"159915": cfg["universe"]["159915"]}
    service = Monitor(cfg, tmp_path / "journal.db", tmp_path / "unused.json", tmp_path / "latest.json")
    with closing(connect(service.db_path)) as db, db:
        db.execute("INSERT INTO rounds VALUES (?,?,?)", ("previous", now.isoformat(),
                    json.dumps({"data_health": "PASS", "latest_valid_quote_at": now.isoformat()})))

    def accepted(symbols, *_):
        return {symbol: {"quote": replace(quote(now), symbol=symbol),
                         "quality": {"quote_time": now.isoformat()}, "source": "synthetic"}
                for symbol in symbols}

    def slow_bars(*_):
        nonlocal now
        now += timedelta(seconds=5)
        rows = example_bars("S1-A")
        return (rows, rows), "synthetic"

    monkeypatch.setattr(service, "quotes", accepted)
    monkeypatch.setattr(service, "bars", slow_bars)
    report = service.acquire(False)
    assert report["status"] == phase_after
    assert report["phase_transition"] == {"from": "IN_SESSION", "to": phase_after}
    assert report["quote_health"] == "NOT_CHECKED"
    assert report["minute_health"] == "NOT_CHECKED"
    assert report["data_health"] == "PASS"
    assert service.completed_windows == {}
    assert report["results"]["159915"]["stages"]["S1-A"]["status"] == "UNKNOWN"
    with closing(connect(service.db_path)) as db:
        assert db.execute("SELECT count(*) FROM outbox").fetchone() == (0,)


def test_hsidi_worker_restarts_comparison_from_last_persisted_window(tmp_path, monkeypatch):
    from decimal import Decimal

    stamp = datetime(2026, 12, 4, 10, 0, 20, tzinfo=CN)
    symbol = "hk00013"

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz)

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.fetch_hk_context",
                        lambda *_: ({"session": "IN_SESSION", "breadth": None}, []))
    monkeypatch.setattr(Monitor, "quotes", lambda *_: {})
    monkeypatch.setattr(Monitor, "bars", lambda *_: (None, None))
    monkeypatch.setattr("v1_2.monitor.fetch_iopv_snapshot",
                        lambda _: ({"value": 1.2, "snapshot_at": stamp.isoformat()}, "snapshot body"))

    def roster(prior, capture):
        assert prior.isoformat() == "2026-12-03"
        return {"date": str(prior), "source": "fixture", "sha256": "fixture-hash",
                "members": {symbol: (Decimal(10),)}}, "roster document"

    def quotes(_, capture):
        price = Decimal(9 if stamp.minute == 0 else 11)
        return ("fixture", {symbol: (stamp, price, Decimal(10), (price - 10) * 10)}), "quote body"

    monkeypatch.setattr("v1_2.monitor.fetch_live_roster", roster)
    monkeypatch.setattr("v1_2.monitor.fetch_live_members", quotes)
    cfg = load_config()
    cfg["universe"] = {"520500": cfg["universe"]["520500"]}
    paths = (tmp_path / "monitor.db", tmp_path / "private.json", tmp_path / "report.json")
    first = Monitor(cfg, *paths).acquire(False)
    assert first["hk_live_breadth"]["improving"] is None
    stamp += timedelta(minutes=5)
    second = Monitor(cfg, *paths).acquire(False)
    assert second["hk_live_breadth"]["improving"] is True
    assert second["hk_iopv_observation"]["status"] == "UNVERIFIED_TIMESTAMP"
    stage = second["results"]["520500"]["stages"]["S1-A"]
    assert stage["status"] == "UNKNOWN" and "HK_IOPV_EVIDENCE" in stage["missing"]
    with closing(connect(paths[0])) as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM attempts WHERE scope='hk:hsidi_live_quotes' AND raw IS NOT NULL").fetchone() == (2,)


def test_worker_waits_for_bar_after_structural_invalidation_even_after_restart(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["universe"] = {"159915": cfg["universe"]["159915"]}
    paths = tmp_path / "events.db", tmp_path / "missing.json", tmp_path / "latest.json"
    now = datetime(2026, 12, 1, 10, 0, 10, tzinfo=CN)
    price = 10.1

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def quotes(_, symbols, mode, attempts):
        return {key: {"quote": replace(quote(now, price), symbol=key), "source": "fixture"}
                for key in symbols}

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr(Monitor, "quotes", quotes)
    monkeypatch.setattr(Monitor, "bars", lambda *_: (([], []), "fixture"))
    monkeypatch.setattr("v1_2.monitor.evaluate", lambda *_: {
        "S1-A": {"status": "TECHNICAL_TRIGGER", "invalidation": 9.9, "do_not_chase_above": 10.5,
                 "buy_permission": "WITHHELD", "funding": {"status": "PENDING_VERIFICATION"}},
        "S1-B": {"status": "NO_SIGNAL"},
    })
    worker = Monitor(cfg, *paths)
    first = worker.acquire(False)
    assert first["results"]["159915"]["stages"]["S1-A"]["status"] == "TECHNICAL_TRIGGER"

    now += timedelta(minutes=5)
    price = 9.8
    invalid = worker.acquire(False)["results"]["159915"]["stages"]["S1-A"]
    assert invalid["status"] == "REENTRY_WAIT"
    assert invalid["reentry"]["reason"] == "WAIT_FOR_BAR_AFTER_STRUCTURAL_INVALIDATION"

    now += timedelta(seconds=45)
    price = 10.1
    second = Monitor(cfg, *paths)
    same_window = second.acquire(False)["results"]["159915"]["stages"]["S1-A"]
    assert same_window["status"] == "REENTRY_WAIT"
    assert same_window["reentry"] == invalid["reentry"]

    now += timedelta(minutes=5)
    ready = second.acquire(False)["results"]["159915"]["stages"]["S1-A"]
    assert ready["status"] == "TECHNICAL_TRIGGER"
    with closing(connect(paths[0])) as db:
        assert list(db.execute("SELECT close_reason FROM events ORDER BY rowid")) == [
            ("STRUCTURE_INVALIDATED",), (None,),
        ]
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)


def test_worker_persists_joint_funding_before_recording_simultaneous_signals(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["universe"] = {code: cfg["universe"][code] for code in ("159915", "563360")}
    now = datetime(2026, 12, 1, 10, 0, 10, tzinfo=CN)
    costs = {"159915": (3000, 2600), "563360": (2500, 2300)}
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({
        "confirmed": True, "confirmed_at": now.isoformat(), "currency": "CNY",
        "global_book_complete": True, "leverage": False, "fills": [], "positions": {},
        "pending_cny": 0, "remaining_loss_budget_cny": 500, "open_risk_cny": 0,
        "remaining_theme_budget_cny": 10000, "cash_cny": 30000,
        "global_nav_cny": 100000, "global_equity_cny": 30000,
    }))

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def signals(symbol, *_):
        from v1_2.strategy import funding

        return {path: {"status": "TECHNICAL_TRIGGER", "planned_cost_cny": cost, "gap_loss_cny": 100,
                       "funding": funding(ledger, symbol, cfg, now, cost, 100),
                       "invalidation": 9.9, "do_not_chase_above": 10.5}
                for path, cost in zip(("S1-A", "S1-B"), costs[symbol], strict=True)}

    monkeypatch.setattr("v1_2.monitor.datetime", Frozen)
    monkeypatch.setattr("v1_2.monitor.evaluate", signals)
    monkeypatch.setattr(Monitor, "quotes", lambda *_: {})
    monkeypatch.setattr(Monitor, "bars", lambda *_: (([], []), "fixture"))
    worker = Monitor(cfg, tmp_path / "events.db", ledger, tmp_path / "latest.json")
    first = worker.acquire(False)
    assert first["s1_joint_funding"] == {
        "status": "REJECTED", "symbols": ["159915", "563360"], "reasons": ["SHARED_STAGE_BUDGET"],
    }
    with closing(connect(worker.db_path)) as db:
        archived = [json.loads(raw) for raw, in db.execute("SELECT trigger FROM events")]
        assert len(archived) == 4
        assert all(row["funding"]["status"] == "PENDING_VERIFICATION" for row in archived)

    costs["563360"] = (2000, 1900)
    now += timedelta(minutes=5)
    second = worker.acquire(False)
    assert second["s1_joint_funding"]["status"] == "PASS"
    assert second["results"]["159915"]["stages"]["S1-A"]["funding"]["status"] == "PASS"


def test_cross_round_joint_funding_suppresses_only_pending_old_pass_alerts(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["universe"] = {code: cfg["universe"][code] for code in ("159915", "563360")}
    now = datetime(2026, 12, 1, 10, 4, 30, tzinfo=CN)
    signaling = "159915"
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({
        "confirmed": True, "confirmed_at": now.isoformat(), "currency": "CNY",
        "global_book_complete": True, "leverage": False, "fills": [], "positions": {},
        "pending_cny": 0, "remaining_loss_budget_cny": 500, "open_risk_cny": 0,
        "remaining_theme_budget_cny": 10000, "cash_cny": 30000,
        "global_nav_cny": 100000, "global_equity_cny": 30000,
    }))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def evaluate(symbol, *_):
        if symbol != signaling:
            return {"S1-A": {"status": "NO_SIGNAL"}}
        return {path: {"status": "TECHNICAL_TRIGGER", "funding": {"status": "PASS", "reasons": []},
                       "planned_cost_cny": 3000, "gap_loss_cny": 100,
                       "invalidation": 9.9, "do_not_chase_above": 10.5}
                for path in ("S1-A", "S1-B")}

    monkeypatch.setattr("v1_2.monitor.datetime", Clock)
    monkeypatch.setattr("v1_2.monitor.evaluate", evaluate)
    monkeypatch.setattr(Monitor, "quotes", lambda *_: {})
    monkeypatch.setattr(Monitor, "bars", lambda *_: (([], []), "fixture"))
    paths = tmp_path / "events.db", ledger, tmp_path / "latest.json"
    worker = Monitor(cfg, *paths)
    assert "s1_joint_funding" not in worker.acquire(False)
    with closing(connect(paths[0])) as db, db:
        original = dict(db.execute("SELECT path,id FROM events"))
        for uid in original.values():
            queue(db, uid, "fixture funding passed", "SIGNAL", now.isoformat(),
                  (now + timedelta(minutes=5)).isoformat())
        db.execute("UPDATE outbox SET state='ACCEPTED' WHERE id=?", (original["S1-B"],))

    now += timedelta(seconds=45)
    signaling = "563360"
    worker = Monitor(cfg, *paths)
    next_round = worker.acquire(False)
    assert next_round["s1_joint_funding"]["symbols"] == ["159915", "563360"]
    assert next_round["s1_joint_funding"]["reasons"] == ["SHARED_STAGE_BUDGET"]
    assert next_round["results"]["563360"]["stages"]["S1-A"]["funding"]["status"] == "PENDING_VERIFICATION"
    with closing(connect(paths[0])) as db, db:
        states = dict(db.execute("SELECT id,state FROM outbox"))
        assert states == {original["S1-A"]: "SUPPRESSED", original["S1-B"]: "ACCEPTED"}
        assert db.execute("SELECT state FROM delivery_attempts WHERE notification_id=?",
                          (original["S1-A"],)).fetchone() == ("SUPPRESSED",)
        worker.invalidate(db, "159915", quote(now, 9.8), now)

    now += timedelta(minutes=5)
    assert "s1_joint_funding" not in worker.acquire(False)
