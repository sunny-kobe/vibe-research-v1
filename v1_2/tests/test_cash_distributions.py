from datetime import date

import pandas as pd
import pytest

from v1_1.etf_backtest import simulate_cash_flow_model
from v1_2.cash_distributions import CashDistribution


def event():
    return CashDistribution(date(2026, 4, 15), date(2026, 4, 16), date(2026, 4, 21),
                            0.2, date(2026, 4, 13), "https://example.org/synthetic-announcement")


def prices():
    return pd.DataFrame({"open": [10, 9.8, 9.8, 9.8], "close": [10, 9.8, 9.8, 9.8],
                         "reference_verified": [True, True, True, True],
                         "raw_pre_close": [10, 9.8, 9.8, 9.8]},
                        index=pd.to_datetime(["2026-04-15", "2026-04-16", "2026-04-20", "2026-04-21"]))


def test_dividend_accrues_on_ex_day_and_cash_arrives_once_after_pay_close():
    result = simulate_cash_flow_model(prices(), "buy_hold", 2005, market="CN", symbol="159915",
                                      distributions=[event()])
    equity = result["equity"]
    assert equity[0]["shares"] == 200
    assert [row["dividend_receivable"] for row in equity] == [0, 40, 40, 0]
    assert [row["cash"] for row in equity] == [0, 0, 0, 40]
    assert all(row["value"] == pytest.approx(2000) for row in equity)
    assert result["distribution_cash_cny"] == 40
    assert result["final_value"] == pytest.approx(2000)
    assert len(result["cash_flows"]) == 2


def test_buying_on_ex_day_does_not_receive_prior_holder_dividends():
    result = simulate_cash_flow_model(prices().iloc[1:], "buy_hold", 2005, market="CN", symbol="159915",
                                      distributions=[event()])
    assert result["distribution_cash_cny"] == 0


def test_missing_record_day_within_backtest_is_not_silently_assumed():
    rows = prices().iloc[1:].copy()
    previous = prices().iloc[:1].copy()
    previous.index = pd.to_datetime(["2026-04-14"])
    with pytest.raises(ValueError, match="DISTRIBUTION_RECORD_BAR_MISSING"):
        simulate_cash_flow_model(pd.concat([previous, rows]), "buy_hold", 2005, market="CN",
                                 symbol="159915", distributions=[event()])


def test_unpaid_entitlement_remains_in_value_and_does_not_become_cash():
    result = simulate_cash_flow_model(prices().iloc[:3], "buy_hold", 2005, market="CN", symbol="159915",
                                      distributions=[event()])
    last = result["equity"][-1]
    assert last["cash"] == 0
    assert last["dividend_receivable"] == 40
    assert result["final_value"] == pytest.approx(2000)


def test_primary_disclosure_example_preserves_security_and_dates():
    from pathlib import Path
    from v1_2.cash_distributions import parse_distributions

    path = Path(__file__).resolve().parents[1] / "examples" / "560610-cash-distributions.json"
    released, = parse_distributions(path.read_bytes(), "560610")
    assert released.record_date == date(2026, 4, 15)
    assert released.ex_date == date(2026, 4, 16)
    assert released.pay_date == date(2026, 4, 21)
    assert released.cash_per_share == 0.002
    with pytest.raises(ValueError, match="CASH_DISTRIBUTION_SCOPE_MISMATCH"):
        parse_distributions(path.read_bytes(), "159915")


def test_configured_distribution_archive_is_bound_to_report(tmp_path, monkeypatch):
    from hashlib import sha256
    import json

    from v1_1.etf_backtest import MemoryLoader, SymbolProvenance, run_backtest

    archive = tmp_path / "actions"
    archive.mkdir()
    raw = json.dumps({"version": 1, "symbol": "159915", "currency": "CNY", "events": [
        {"record_date": "2026-04-15", "ex_date": "2026-04-16", "pay_date": "2026-04-21",
         "cash_per_share": 0.2, "published_date": "2026-04-13", "source": "https://example.org/synthetic"}
    ]}).encode()
    (archive / "159915.json").write_bytes(raw)
    monkeypatch.setenv("VIBE_CASH_DISTRIBUTIONS", str(archive))
    loader = MemoryLoader(tmp_path)
    code = "159915.SZ"
    loader._cache[code] = prices()
    loader.provenance[code] = SymbolProvenance(code=code, market="a_share", endpoint="synthetic")
    loader.metadata[code] = {"data_hash": "synthetic-daily-input"}
    report = run_backtest("159915", "buy_hold", start="2026-04-15", end="2026-04-21",
                          cash=2005, out_root=tmp_path / "out", loader=loader)
    assert report["run_card"]["cash_distributions"]["sha256"] == sha256(raw).hexdigest()
    assert report["ledger"]["distribution_cash_cny"] == 40
    assert report["status"] == "PARTIAL"
