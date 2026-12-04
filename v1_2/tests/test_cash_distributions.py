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


@pytest.mark.parametrize(("symbol", "code", "market", "currency", "capital", "paid"), [
    ("159915", "159915.SZ", "a_share", "CNY", 2005, 40),
    ("QQQM", "QQQM", "us_equity", "USD", 2000, 40),
])
def test_configured_distribution_archive_is_bound_to_report(tmp_path, monkeypatch,
                                                             symbol, code, market, currency, capital, paid):
    from hashlib import sha256
    import json

    from v1_1.etf_backtest import MemoryLoader, SymbolProvenance, run_backtest

    archive = tmp_path / "actions"
    archive.mkdir()
    raw = json.dumps({"version": 1, "symbol": symbol, "currency": currency, "events": [
        {"record_date": "2026-04-15" if currency == "CNY" else "2026-04-16",
         "ex_date": "2026-04-16", "pay_date": "2026-04-21", "cash_per_share": 0.2,
         "published_date": "2026-04-13" if currency == "CNY" else None,
         "source": "https://example.org/synthetic"}
    ]}).encode()
    (archive / f"{symbol}.json").write_bytes(raw)
    monkeypatch.setenv("VIBE_CASH_DISTRIBUTIONS", str(archive))
    loader = MemoryLoader(tmp_path)
    loader._cache[code] = prices()
    loader.provenance[code] = SymbolProvenance(code=code, market=market, endpoint="synthetic")
    loader.metadata[code] = {"data_hash": "synthetic-daily-input"}
    report = run_backtest(symbol, "buy_hold", start="2026-04-15", end="2026-04-21",
                          cash=capital, out_root=tmp_path / "out", loader=loader)
    assert report["run_card"]["cash_distributions"]["sha256"] == sha256(raw).hexdigest()
    assert report["ledger"]["distribution_cash"] == paid
    assert report["ledger"]["distribution_currency"] == currency
    assert report["ledger"]["distribution_payments"][0]["amount"] == paid
    assert report["ledger"]["distribution_payments"][0]["currency"] == currency
    assert report["status"] == "PARTIAL"


@pytest.mark.parametrize("record_day", ["2026-04-16", "2026-04-17"])
def test_us_ex_date_sale_keeps_dividend_and_ex_date_purchase_excludes_it(record_day):
    from v1_2.cash_distributions import parse_distributions
    import json

    dates = pd.bdate_range(end="2026-04-15", periods=201).append(
        pd.to_datetime(["2026-04-16", "2026-04-17", "2026-04-20", "2026-04-21"]))
    frame = pd.DataFrame({"open": [10] * 201 + [9.8] * 4,
                          "close": [10] * 199 + [11, 9.9] + [9.8] * 4}, index=dates)
    events = parse_distributions(json.dumps({"version": 1, "symbol": "QQQM", "currency": "USD", "events": [
        {"record_date": record_day, "ex_date": "2026-04-16", "pay_date": "2026-04-21", "cash_per_share": .2,
         "source": "https://example.org/synthetic"},
    ]}), "QQQM", "USD")
    sold = simulate_cash_flow_model(frame, "ma200", 1000, start="2026-04-15", distributions=events)
    assert [trade["date"] for trade in sold["trades"]] == ["2026-04-15", "2026-04-16"]
    assert sold["equity"][1]["dividend_receivable"] == 20
    assert sold["distribution_cash"] == 20
    assert sold["final_value"] == pytest.approx(1000)
    bought = simulate_cash_flow_model(frame, "buy_hold", 1000, start="2026-04-16", distributions=events)
    assert bought["distribution_cash"] == 0


def test_ma200_keeps_cash_dividends_out_of_automatic_reinvestment():
    days = pd.bdate_range(end="2026-04-15", periods=201).append(
        pd.to_datetime(["2026-04-16", "2026-04-17", "2026-04-20", "2026-04-21"]))
    prices = [9] * 199 + [10] * 2 + [9.8] * 4
    frame = pd.DataFrame({"open": prices, "close": prices}, index=days)
    distribution = CashDistribution(date(2026, 4, 16), date(2026, 4, 16), date(2026, 4, 17),
                                    .2, None, "https://example.org/synthetic", "USD")
    ledger = simulate_cash_flow_model(frame, "ma200", 1000, start="2026-04-15", distributions=[distribution])
    assert [trade["side"] for trade in ledger["trades"]] == ["BUY"]
    assert ledger["equity"][-1]["cash"] == pytest.approx(20)


def test_us_ma200_adjusts_on_ex_date_and_fills_at_unadjusted_open():
    from dataclasses import replace

    days = pd.bdate_range(end="2026-04-15", periods=201).append(
        pd.to_datetime(["2026-04-16", "2026-04-17", "2026-04-20"]))
    frame = pd.DataFrame({"open": [10] * 201 + [9.95, 9.9, 9.25],
                          "close": [10] * 199 + [10.1, 10.15, 9.95, 9.4, 9.25]}, index=days)
    event = CashDistribution(date(2026, 4, 16), date(2026, 4, 16), date(2026, 4, 20),
                             .2, None, "https://example.org/synthetic", "USD")
    future = replace(event, ex_date=days[-1].date(), record_date=days[-1].date())
    ledger = simulate_cash_flow_model(frame, "ma200", 1000, start="2026-04-15", distributions=[event, future])
    assert [(row["side"], row["date"], row["price"]) for row in ledger["trades"]] == [
        ("BUY", "2026-04-15", 10), ("SELL", "2026-04-20", 9.25),
    ]
    assert ledger["equity"][1]["signal_close"] == pytest.approx(10.15)
    assert ledger["equity"][1]["close"] == 9.95
    assert ledger["final_value"] == pytest.approx(965)
    prefix = simulate_cash_flow_model(frame.iloc[:-1], "ma200", 1000,
                                      start="2026-04-15", distributions=[event, future])
    assert prefix["equity"] == ledger["equity"][:-1]


def test_us_ma200_rejects_unusable_distribution_in_warmup():
    days = pd.bdate_range(end="2026-04-15", periods=202)
    frame = pd.DataFrame({"open": 10.0, "close": 10.0}, index=days)
    ex_date = days[5].date()
    valid = CashDistribution(ex_date, ex_date, days[8].date(), .2, None,
                             "https://example.org/synthetic", "USD")
    with pytest.raises(ValueError, match="DISTRIBUTION_EX_BAR_MISSING"):
        simulate_cash_flow_model(frame.drop(days[5]), "ma200", 1000, start="2026-04-15",
                                 distributions=[valid])
    frame.loc[days[4], "close"] = .1
    with pytest.raises(ValueError, match="INVALID_DISTRIBUTION_SIGNAL_REFERENCE"):
        simulate_cash_flow_model(frame, "ma200", 1000, start="2026-04-15", distributions=[valid])
