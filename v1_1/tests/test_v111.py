from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from v1_1.data_quality import envelope_records, parse_quote_time
from v1_1.etf_backtest import build_a_share_frame, build_cash_flow_schedule, calculate_xirr
from v1_1.portfolio_risk import aggregate_risk_status
from v1_1.s1_s4_shadow import evaluate_daily_frame


class DataQualityTests(unittest.TestCase):
    def test_exact_quote_time_is_parsed_with_market_timezone(self):
        raw, standard = parse_quote_time("20261130161415", "CN")
        self.assertEqual(raw, "20261130161415")
        self.assertEqual(standard, "2026-11-30T16:14:15+08:00")

    def test_field_status_is_independent_from_endpoint_status(self):
        records = envelope_records({
            "status": "partial", "symbol": "sz159915", "market": "CN", "fetched_at": "2026-11-30T16:20:00+08:00",
            "evidence": [
                {"symbol": "sz159915", "market": "CN", "field": "price", "value": 2.5, "period": "2026-11-30", "source": "tencent"},
                {"symbol": "sz159915", "market": "CN", "field": "pb", "value": 0, "period": "2026-11-30", "source": "tencent"},
                {"symbol": "sz159915", "market": "CN", "field": "quote_time", "value": "20261130161415", "period": "2026-11-30", "source": "tencent"},
            ],
        }, "tx_quote")
        by_field = {r.field: r for r in records}
        self.assertEqual(by_field["price"].endpoint_status, "PARTIAL")
        self.assertEqual(by_field["price"].field_status, "PASS")
        self.assertEqual(by_field["pb"].field_status, "NOT_AVAILABLE")
        self.assertEqual(by_field["quote_time"].quote_time, "2026-11-30T16:14:15+08:00")

    def test_security_types_are_distinguished(self):
        payload = {"status": "ok", "fetched_at": "2026-11-30T16:20:00+08:00", "evidence": [
            {"symbol": "sz159915", "market": "CN", "field": "price", "value": 1, "period": "2026-11-30", "note": "创业板ETF"},
            {"symbol": "sh000300", "market": "CN", "field": "price", "value": 1, "period": "2026-11-30", "note": "沪深300指数"},
            {"symbol": "600519", "market": "CN", "field": "price", "value": 1, "period": "2026-11-30", "note": "贵州茅台"},
            {"symbol": "113001", "market": "CN", "field": "price", "value": 1, "period": "2026-11-30", "note": "可转债"},
        ]}
        types = {r.symbol: r.instrument_type for r in envelope_records(payload, "tx_quote")}
        self.assertEqual(types["sz159915"], "etf")
        self.assertEqual(types["sh000300"], "index")
        self.assertEqual(types["600519"], "stock")
        self.assertEqual(types["113001"], "convertible_bond")


class PriceAndCashFlowTests(unittest.TestCase):
    def test_qfq_and_raw_execution_prices_stay_separate(self):
        qfq = [{"date": "2026-01-02", "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1}]
        raw = [{"date": "2026-01-02", "open": 5, "high": 5.5, "low": 4.5, "close": 5, "volume": 1}]
        frame = build_a_share_frame(qfq, raw)
        self.assertEqual(frame.iloc[0]["technical_close"], 10)
        self.assertEqual(frame.iloc[0]["open"], 5)
        self.assertEqual(frame.iloc[0]["close"], 5)
        self.assertNotEqual(frame.iloc[0]["raw_open"], frame.iloc[0]["technical_open"])

    def test_monthly_cash_flow_dates_and_xirr(self):
        dates = pd.date_range("2025-01-02", periods=65, freq="B")
        schedule = build_cash_flow_schedule(dates, "monthly_external", 1000)
        self.assertEqual([d.isoformat() for d, _ in schedule[:3]], ["2025-01-02", "2025-02-03", "2025-03-03"])
        rate = calculate_xirr([(date(2025, 1, 1), -100.0), (date(2026, 1, 1), 110.0)])
        self.assertAlmostEqual(rate, 0.1, places=4)

    def test_six_batches_are_separate_from_monthly_schedule(self):
        dates = pd.date_range("2025-01-02", periods=260, freq="B")
        monthly = build_cash_flow_schedule(dates, "monthly_external", 1000)
        six = build_cash_flow_schedule(dates, "six_batches", 6000)
        self.assertGreater(len(monthly), len(six))
        self.assertEqual(len(six), 6)
        self.assertNotEqual([d for d, _ in monthly[:6]], [d for d, _ in six])


class RiskAndSignalTests(unittest.TestCase):
    def test_unverified_lookthrough_caps_risk_status(self):
        self.assertEqual(aggregate_risk_status("PASS", "NOT_VERIFIED", "NOT_VERIFIED", "PARTIAL"), "PARTIAL")
        self.assertEqual(aggregate_risk_status("FAIL", "PASS", "PASS", "PASS"), "FAIL")

    def test_incomplete_daily_bar_is_unknown(self):
        dates = pd.date_range("2026-11-01", periods=20, freq="B")
        frame = pd.DataFrame({"open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 100}, index=dates)
        result = evaluate_daily_frame("159915", frame, pd.DataFrame(), as_of=pd.Timestamp("2026-11-30", tz="Asia/Shanghai"))
        self.assertEqual(result["stages"]["S2"]["status"], "UNKNOWN")
        self.assertEqual(result["stages"]["S3"]["status"], "UNKNOWN")
        self.assertEqual(result["stages"]["S4"]["status"], "UNKNOWN")

    def test_dashboard_uses_latest_run_pointer(self):
        html = Path("v1_1/dashboard.html").read_text()
        self.assertIn("latest.json", html)
        self.assertNotIn("outputs/v1_1/backtests-matrix.json", html)


if __name__ == "__main__":
    unittest.main()
