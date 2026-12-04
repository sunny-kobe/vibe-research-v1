import json

import pandas as pd

from v1_1.etf_backtest import MemoryLoader, SymbolProvenance, run_walk_forward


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
    best = max(item["metrics"]["time_weighted_return"] for item in first["candidates"].values())
    assert first["candidates"][str(first["selected_ma_days"])]["metrics"]["time_weighted_return"] == best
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
