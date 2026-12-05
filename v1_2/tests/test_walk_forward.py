import json

import pandas as pd
import pytest

from v1_1.etf_backtest import (MemoryLoader, SymbolProvenance, ledger_metrics, run_walk_forward,
                               simulate_cash_flow_model)


def cached_loader(root, frame):
    loader = MemoryLoader(root)
    loader._cache["VOO"] = frame
    loader.provenance["VOO"] = SymbolProvenance(code="VOO", market="us_equity", endpoint="synthetic")
    loader.metadata["VOO"] = {"data_hash": "synthetic"}
    return loader


def test_walk_forward_selects_before_test_and_keeps_auditable_ledgers(tmp_path, monkeypatch):
    monkeypatch.delenv("VIBE_CASH_DISTRIBUTIONS", raising=False)
    costs = tmp_path / "costs.json"
    costs.write_text('[{"label":"base"},{"label":"stress","slippage_ticks":2}]')
    monkeypatch.setenv("VIBE_COST_SENSITIVITY", str(costs))
    days = pd.bdate_range("2024-01-01", periods=225)
    closes = [10.0] * 199 + [9, 10, 11, 12, 13, 12, 11, 10, 9, 10, 11,
                             12, 13, 14, 13, 12, 11, 12, 13, 14, 15, 16, 15, 14, 13, 12]
    frame = pd.DataFrame({"open": closes, "close": closes}, index=days)
    start, end = (day.date().isoformat() for day in (days[200], days[-1]))
    options = dict(train_bars=10, test_bars=6, candidates=(2, 5))
    report = run_walk_forward("VOO", start, end, 500, tmp_path / "a",
                              loader=cached_loader(tmp_path, frame), **options)
    first, second = report["windows"]
    assert report["remaining_bars"] == 3
    assert first["training"]["end"] < first["test"]["start"]
    assert first["test"]["end"] < second["test"]["start"]
    assert first["status"] == "EVALUATED"
    test = first["test"]
    selected = test["strategies"]["selected"]["metrics"]
    for role, comparison in test["benchmark_comparisons"].items():
        benchmark = test["strategies"][role]["metrics"]
        assert comparison["twr_difference"] == pytest.approx(
            selected["time_weighted_return"] - benchmark["time_weighted_return"])
        assert comparison["max_drawdown_difference"] == pytest.approx(
            selected["max_drawdown"] - benchmark["max_drawdown"])
    assert set(test["benchmark_comparisons"]) == {"buy_hold", "fixed_ma200", "exposure_benchmark"}
    best = max(item["metrics"]["time_weighted_return"] for item in first["candidates"].values())
    assert first["candidates"][str(first["selected_ma_days"])]["metrics"]["time_weighted_return"] == best
    training_exposure = first["candidates"][str(first["selected_ma_days"])]["metrics"]["average_capital_exposure"]
    assert first["test"]["strategies"]["exposure_benchmark"]["run_card"]["initial_etf_weight"] == training_exposure
    assert all(row["cost_sensitivity"] is None for row in first["candidates"].values())
    for role, summary in first["test"]["strategies"].items():
        result = json.loads((tmp_path / "a" / summary["ledger_path"]).read_text())
        trades = result["ledger"]["trades"]
        assert all(first["test"]["start"] <= trade["date"] <= first["test"]["end"] for trade in trades)
        assert result["ledger"]["cash_flows"][0] == {"date": first["test"]["start"], "amount": -500}
        if role == "selected":
            assert result["run_card"]["ma_days"] == first["selected_ma_days"]
            assert result["cost_sensitivity"]["scenarios"][0]["metrics"] == result["metrics"]

    changed = frame.copy()
    changed.loc[first["test"]["start"]:, ["open", "close"]] *= 2
    replay = run_walk_forward("VOO", start, end, 500, tmp_path / "b",
                              loader=cached_loader(tmp_path, changed), **options)
    assert replay["windows"][0]["selected_ma_days"] == first["selected_ma_days"]
    assert replay["windows"][0]["test"]["strategies"]["exposure_benchmark"]["run_card"]["initial_etf_weight"] == training_exposure
    assert {key: row["metrics"] for key, row in replay["windows"][0]["candidates"].items()} == {
        key: row["metrics"] for key, row in first["candidates"].items()}


def test_missing_warmup_for_one_candidate_prevents_selection(tmp_path, monkeypatch):
    monkeypatch.delenv("VIBE_CASH_DISTRIBUTIONS", raising=False)
    days = pd.bdate_range("2024-01-01", periods=30)
    frame = pd.DataFrame({"open": 10.0, "close": 10.0}, index=days)
    report = run_walk_forward("VOO", str(days[5].date()), str(days[-1].date()), 500, tmp_path / "study",
                              train_bars=10, test_bars=6, candidates=(2, 8),
                              loader=cached_loader(tmp_path, frame))
    first = report["windows"][0]
    assert first["candidates"]["2"]["metrics"] is not None
    assert first["candidates"]["8"]["reason"] == "MA_WARMUP_MISSING"
    assert first["reason"] == "INCOMPLETE_TRAINING_CANDIDATES"
    assert first["selected_ma_days"] is None
    assert first["test"]["strategies"] == {}


def test_holdout_with_mismatched_execution_data_withholds_excess_return(tmp_path, monkeypatch):
    from v1_1 import etf_backtest

    monkeypatch.delenv("VIBE_CASH_DISTRIBUTIONS", raising=False)
    days = pd.bdate_range("2024-01-01", periods=240)
    frame = pd.DataFrame({"open": 10.0, "close": 10.0}, index=days)
    start, split, end = (days[i].date().isoformat() for i in (201, 218, -1))
    original = etf_backtest.run_backtest

    def run(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[1] == "buy_hold" and args[2] == split:
            result["run_card"]["execution_window_hash"] = "different"
        return result

    monkeypatch.setattr(etf_backtest, "run_backtest", run)
    report = etf_backtest.run_ma200_holdout("VOO", start, split, end, 500, tmp_path,
                                           loader=cached_loader(tmp_path, frame))
    assert report["windows"]["in_sample"]["buy_hold_comparison"]["twr_difference"] == 0
    holdout = report["windows"]["holdout"]
    assert holdout["state"] == "NOT_VERIFIED"
    assert holdout["comparison_reason"] == "INCONSISTENT_BACKTEST_INPUTS"
    assert holdout["ma200_minus_buy_hold_value"] is holdout["buy_hold_comparison"] is None


def test_partial_buy_hold_keeps_cash_and_risk_metrics_in_one_ledger():
    prices = pd.DataFrame({"open": [10, 10, 12], "close": [10, 12, 8]},
                          index=pd.to_datetime(["2025-01-02", "2025-01-03", "2025-01-06"]))
    ledger = simulate_cash_flow_model(prices, "buy_hold", 1000, initial_etf_weight=.6)
    assert [row["cash"] for row in ledger["equity"]] == [400, 400, 400]
    assert [row["shares"] for row in ledger["equity"]] == [60, 60, 60]
    assert ledger["final_value"] == 880
    assert ledger["annualized_volatility"] == pytest.approx(pd.Series([0, .12, 880 / 1120 - 1]).std() * 252**.5)
    assert ledger["cash_flows"][0]["amount"] == -1000
    returns = pd.Series([0, .12, 880 / 1120 - 1])
    metrics = ledger_metrics(ledger)
    assert metrics["sharpe"] == pytest.approx(returns.mean() / returns.std() * 252**.5)
    assert metrics["sortino"] == pytest.approx(returns.mean() / ((880 / 1120 - 1)**2 / 3)**.5 * 252**.5)
    assert metrics["cagr"] == pytest.approx(.88**(365 / 4) - 1)
    assert metrics["trade_count"] == 1
    assert metrics["holding_sessions"] == 3


def test_risk_ratios_use_unit_returns_and_leave_undefined_values_empty():
    days = pd.to_datetime(["2025-01-31", "2025-02-03"])
    frame = pd.DataFrame({"open": [10., 20.], "close": [10., 20.]}, index=days)
    metrics = ledger_metrics(simulate_cash_flow_model(frame, "monthly_external", 100))
    assert metrics["total_return"] == .5
    assert metrics["cagr"] == pytest.approx(2**(365 / 3) - 1)
    assert metrics["sharpe"] == pytest.approx(252**.5 / 2**.5)
    assert metrics["sortino"] is None
    assert metrics["trade_count"] == 2

    frame.loc[:, ["open", "close"]] = 10.
    flat = ledger_metrics(simulate_cash_flow_model(frame, "buy_hold", 100))
    assert flat["annualized_volatility"] == flat["cagr"] == 0
    assert flat["sharpe"] is flat["sortino"] is None
    single = ledger_metrics(simulate_cash_flow_model(frame.iloc[:1], "buy_hold", 100))
    assert single["annualized_volatility"] is single["cagr"] is None
