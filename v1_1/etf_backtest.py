"""A股 ETF / 美股 ETF 的最小可审计回测扩展。

入口复用 Vibe-Research 的引擎、交易规则和指标，只替换 ETF 取数闸口。
原版 A 股 ETF 闸口仍保持拒绝，避免改变上游行为。
"""

from __future__ import annotations

import json
import hashlib
import math
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd

from .data_quality import fetch_endpoint, read_raw_rows


PRODUCT_ROOT = Path(__file__).resolve().parents[1] / "installed" / "VibeResearch-2.2.8-mac-arm64"
sys.path.insert(0, str(PRODUCT_ROOT))

from backtest.engines.china_a import ChinaAEngine  # noqa: E402
from backtest.engines.global_equity import GlobalEquityEngine  # noqa: E402
from backtest.loader import SymbolProvenance  # noqa: E402
from backtest.portfolio_perf import xirr  # noqa: E402
from backtest.strategies import BuyAndHold  # noqa: E402


ETF_UNIVERSE = {
    "563360": ("563360.SH", "CN", "A500ETF"),
    "159915": ("159915.SZ", "CN", "创业板ETF"),
    "512480": ("512480.SH", "CN", "半导体ETF"),
    "159819": ("159819.SZ", "CN", "人工智能ETF"),
    "515880": ("515880.SH", "CN", "通信ETF"),
    "VOO": ("VOO", "US", "VOO"),
    "QQQM": ("QQQM", "US", "QQQM"),
}


@dataclass
class BacktestStatus:
    strategy: str
    status: str
    reason: str | None = None


class MemoryLoader:
    name = "vibe-v1.1"

    def __init__(self, out_dir: Path):
        self.out_dir = Path(out_dir)
        self.provenance: Dict[str, SymbolProvenance] = {}
        self.failures: Dict[str, str] = {}
        self.benchmark_provenance: Dict[str, SymbolProvenance] = {}
        self.benchmark_failures: Dict[str, str] = {}
        self._cache: Dict[str, pd.DataFrame] = {}
        self.metadata: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _cn_symbol(code: str) -> str:
        six, exchange = code.split(".")
        return exchange.lower() + six

    def _load(self, code: str) -> pd.DataFrame:
        if code in self._cache:
            return self._cache[code].copy()
        raw_refs: list[str] = []
        data_hash = ""
        execution_status = "PASS"
        corporate_actions_status = "NOT_VERIFIED"
        if code.startswith("INDEX:"):
            raw = code.split(":", 1)[1]
            qfq_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "qfq", "count": 640}, self.out_dir / "benchmark" / "qfq")
            raw_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "", "count": 640}, self.out_dir / "benchmark" / "raw")
            qfq_rows = read_raw_rows(qfq_result)
            raw_rows = read_raw_rows(raw_result)
            if not qfq_rows or not raw_rows:
                raise RuntimeError(f"指数 {raw} 没有可用日线")
            rows = qfq_rows
            raw_refs = list((qfq_result["envelope"].get("extra") or {}).get("raw_files") or []) + list((raw_result["envelope"].get("extra") or {}).get("raw_files") or [])
            key = code
            endpoint = "tx_kline"
            market = "a_share"
        elif code.endswith((".SH", ".SZ")):
            raw = code.split(".", 1)[0]
            qfq_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "qfq", "count": 640}, self.out_dir / code.replace(".", "_") / "qfq")
            raw_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "", "count": 640}, self.out_dir / code.replace(".", "_") / "raw")
            qfq_rows = read_raw_rows(qfq_result)
            raw_rows = read_raw_rows(raw_result)
            if not qfq_rows or not raw_rows:
                raise RuntimeError(f"ETF {code} 没有可用日线")
            rows = qfq_rows
            raw_refs = list((qfq_result["envelope"].get("extra") or {}).get("raw_files") or []) + list((raw_result["envelope"].get("extra") or {}).get("raw_files") or [])
            key = code
            endpoint = "tx_kline"
            market = "a_share"
        else:
            result = fetch_endpoint("yahoo_kline", code, {"interval": "1d", "range_": "5y"}, self.out_dir / code)
            envelope = result["envelope"]
            refs = (envelope.get("extra") or {}).get("raw_files") or []
            raw_path = next((result_dir / r for r in reversed(refs) if str(r).endswith(".json") and (result_dir := Path(result["out_dir"])) / r), None)
            if raw_path is None or not raw_path.exists():
                raise RuntimeError(f"美股 {code} 没有可用 Yahoo 原始序列")
            payload = json.loads(raw_path.read_text(encoding="utf-8"))
            chart = (((payload.get("chart") or {}).get("result") or [{}])[0])
            meta = chart.get("meta") or {}
            timestamps = chart.get("timestamp") or []
            quote = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
            rows = []
            for i, ts in enumerate(timestamps):
                row = {"date": pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York").date().isoformat()}
                for k in ("open", "high", "low", "close", "volume"):
                    values = quote.get(k) or []
                    row[k] = values[i] if i < len(values) else None
                if row["close"] is not None:
                    rows.append(row)
            key = code
            endpoint = "yahoo_kline"
            market = "us_equity"
        is_a_share = code.endswith((".SH", ".SZ")) or code.startswith("INDEX:")
        if is_a_share:
            df = build_a_share_frame(qfq_rows, raw_rows)
            data_hash = _hash_rows(qfq_rows, raw_rows)
        else:
            df = pd.DataFrame(rows)
        if df.empty:
            raise RuntimeError(f"{code} 返回空序列")
        if not is_a_share:
            df["date"] = pd.to_datetime(df["date"])
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["open", "high", "low", "close"]).set_index("date").sort_index()
            # pandas 3 defaults to microsecond-resolution datetime indexes. The
            # upstream engine serializes bar timestamps as nanoseconds, so pin the
            # extension input to ns before handing it over.
            df.index = pd.DatetimeIndex(df.index).as_unit("ns")
        else:
            df.index = pd.DatetimeIndex(df.index).as_unit("ns")
        if "technical_close" not in df:
            df["technical_open"] = df["open"]
            df["technical_high"] = df["high"]
            df["technical_low"] = df["low"]
            df["technical_close"] = df["close"]
            df["pre_close"] = df["close"].shift(1)
            df["raw_open"] = df["open"]
            df["raw_pre_close"] = df["pre_close"]
        df["trade_date"] = df.index
        df = df.loc[:, ["open", "high", "low", "close", "volume", "pre_close", "raw_open", "raw_pre_close", "trade_date", "technical_open", "technical_high", "technical_low", "technical_close", "adjustment_factor"] if "adjustment_factor" in df else ["open", "high", "low", "close", "volume", "pre_close", "raw_open", "raw_pre_close", "trade_date", "technical_open", "technical_high", "technical_low", "technical_close"]]
        self._cache[key] = df
        self.provenance[key] = SymbolProvenance(
            code=key, market=market, endpoint=endpoint, rows=len(df),
            first_bar=str(df.index[0].date()), last_bar=str(df.index[-1].date()),
            raw_refs=raw_refs, note="A股技术指标使用 qfq，成交和涨跌停使用腾讯未复权日线；现金分红 / 公司行动未接入" if market == "a_share" else "Yahoo OHLC，现金分红未接入",
            price_basis="A股 qfq 指标 + raw 执行价格 / 美股 Yahoo quote OHLC",
        )
        self.metadata[key] = {
            "data_hash": data_hash or _hash_frame(df),
            "raw_refs": raw_refs,
            "execution_price_status": execution_status,
            "corporate_actions_status": corporate_actions_status,
        }
        return df.copy()

    def fetch(self, codes, start_date, end_date, fields=None, interval="1D"):
        if str(interval).lower() not in {"1d", "d", "day", "daily"}:
            raise RuntimeError("ETF 扩展只支持日线")
        out = {}
        for code in codes:
            try:
                df = self._load(str(code)).loc[str(start_date):str(end_date)]
                if not df.empty:
                    out[str(code)] = df
                else:
                    self.failures[str(code)] = "请求区间内没有日线"
            except Exception as exc:
                self.failures[str(code)] = f"{type(exc).__name__}: {exc}"
        return out


class MonthlyDCA:
    name = "每月定投（现金预置）"

    def generate(self, data_map):
        out = {}
        for code, df in data_map.items():
            months = pd.Series(df.index.to_period("M"), index=df.index)
            firsts = ~months.duplicated()
            steps = firsts.cumsum().astype(float)
            out[code] = (steps / max(float(steps.iloc[-1]), 1.0)).clip(0, 1)
        return out


class StagedLumpSum:
    name = "一次性资金分六批投入"

    def generate(self, data_map):
        out = {}
        for code, df in data_map.items():
            n = len(df)
            if n == 0:
                out[code] = pd.Series(dtype=float)
                continue
            tranche = max(1, math.ceil(n / 6))
            steps = pd.Series(np.minimum(np.arange(n) // tranche + 1, 6) / 6.0, index=df.index)
            out[code] = steps
        return out


class MA200:
    name = "MA200 趋势过滤"
    warmup_bars = 200

    def generate(self, data_map):
        out = {}
        for code, df in data_map.items():
            technical = df.get("technical_close", df["close"])
            ma = technical.rolling(200, min_periods=200).mean()
            out[code] = (technical > ma).astype(float).fillna(0.0)
        return out


def _config(codes: list[str], start: str, end: str, market: str, cash: float, benchmark: str | None, position_adjustment: str) -> dict[str, Any]:
    return {
        "codes": codes, "start_date": start, "end_date": end, "interval": "1D",
        "initial_cash": cash, "position_adjustment": position_adjustment, "source": "vibe-v1.1",
        "benchmark": benchmark, "validation": {"bootstrap": {"n_bootstrap": 300, "confidence": 0.95, "seed": 42}, "walk_forward": {"n_windows": 5}},
        "market": market,
    }


def calculate_xirr(flows: list[tuple[date, float]]) -> float | None:
    try:
        return xirr(flows)
    except Exception:
        return None


def build_cash_flow_schedule(index: pd.DatetimeIndex, model: str, amount: float) -> list[tuple[date, float]]:
    dates = pd.DatetimeIndex(index).sort_values()
    if len(dates) == 0 or amount <= 0:
        return []
    if model == "monthly_external":
        month = pd.Series(dates.to_period("M"), index=dates)
        return [(stamp.date(), -float(amount)) for stamp in dates[~month.duplicated()]]
    if model == "six_batches":
        positions = np.linspace(0, len(dates) - 1, 6, dtype=int)
        return [(dates[int(pos)].date(), -float(amount) / 6.0) for pos in positions]
    if model == "prefunded":
        return [(dates[0].date(), -float(amount))]
    raise ValueError(f"unknown cash flow model: {model}")


def simulate_cash_flow_model(df: pd.DataFrame, model: str, amount: float, cash_rate: float = 0.0, market: str = "US") -> dict[str, Any]:
    schedule = build_cash_flow_schedule(pd.DatetimeIndex(df.index), model, amount)
    flow_map = {d: v for d, v in schedule}
    shares = 0.0
    cash = 0.0
    fees = 0.0
    idle_start = 0.0
    last_day = None
    deploy_dates = [d for d, _ in schedule] if model != "prefunded" else [df.index[int(pos)].date() for pos in np.linspace(0, len(df) - 1, 6, dtype=int)]
    deploy_set = set(deploy_dates)
    pending = 0.0
    for stamp, row in df.iterrows():
        day = stamp.date()
        if last_day is not None and cash_rate and cash:
            cash *= (1.0 + cash_rate) ** ((day - last_day).days / 365.0)
        if day in flow_map:
            cash += -flow_map[day]
        if model == "prefunded" and day == schedule[0][0]:
            pending = cash
        if model == "prefunded" and day in deploy_set:
            target = pending / max(1, len(deploy_set))
        elif model == "prefunded":
            target = 0.0
        else:
            target = cash
        if target > 0:
            price = float(row["open"])
            if market == "CN":
                quantity = int(target / price / 100) * 100
            else:
                quantity = target / price
            if quantity > 0:
                notional = quantity * price
                fees += max(5.0, notional * 0.00025) if quantity >= 100 and quantity == int(quantity / 100) * 100 else 0.0
                cash -= notional + fees
                shares += quantity
        if last_day is None:
            idle_start = cash
        last_day = day
    final_value = cash + shares * float(df["close"].iloc[-1])
    flows = list(schedule) + [(df.index[-1].date(), final_value)]
    return {"model": model, "cash_flows": [{"date": d.isoformat(), "amount": round(v, 6)} for d, v in schedule], "final_value": final_value, "fees": fees, "idle_cash_return": max(0.0, cash - idle_start), "xirr": calculate_xirr(flows), "status": "PASS"}


def build_a_share_frame(qfq_rows: list[dict[str, Any]], raw_rows: list[dict[str, Any]]) -> pd.DataFrame:
    def frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
        result = pd.DataFrame(rows)
        result["date"] = pd.to_datetime(result["date"])
        result = result.set_index("date").sort_index()
        for col in ("open", "high", "low", "close", "volume"):
            result[col] = pd.to_numeric(result[col], errors="coerce")
        return result.dropna(subset=["open", "high", "low", "close"])
    technical = frame(qfq_rows).rename(columns={"open": "technical_open", "high": "technical_high", "low": "technical_low", "close": "technical_close"})
    execution = frame(raw_rows).rename(columns={"open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume"})
    common = technical.index.intersection(execution.index)
    if len(common) < min(len(technical), len(execution)) * 0.99:
        raise RuntimeError("qfq 和未复权日线重叠过少，不能安全撮合")
    result = execution.loc[common].copy()
    for col in ("technical_open", "technical_high", "technical_low", "technical_close"):
        result[col] = technical.loc[common, col]
    result["pre_close"] = result["close"].shift(1)
    result["raw_open"] = result["open"]
    result["raw_pre_close"] = result["pre_close"]
    result["adjustment_factor"] = result["technical_close"] / result["close"]
    return result


def _hash_rows(*rows: list[dict[str, Any]]) -> str:
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _hash_frame(frame: pd.DataFrame) -> str:
    return hashlib.sha256(frame.to_csv().encode()).hexdigest()


def _git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=PRODUCT_ROOT.parent.parent, text=True).strip()
    except Exception:
        return None


def _xirr_for_strategy(metrics: dict[str, Any], df: pd.DataFrame, strategy_name: str, cash: float) -> float | None:
    end = df.index[-1].date()
    if strategy_name == "买入持有":
        flows = [(df.index[0].date(), -cash), (end, cash * (1 + float(metrics.get("total_return", 0.0))))]
    else:
        months = pd.Series(df.index.to_period("M"), index=df.index)
        dates = list(df.index[~months.duplicated()])
        contribution = cash / max(len(dates), 1)
        flows = [(d.date(), -contribution) for d in dates]
        flows.append((end, cash * (1 + float(metrics.get("total_return", 0.0)))))
    try:
        return calculate_xirr(flows)
    except Exception:
        return None


def run_backtest(symbol: str, strategy_key: str, start: str = "2024-04-01", end: str = "2026-11-30",
                 cash: float = 100_000.0, out_root: Path | None = None) -> dict[str, Any]:
    if symbol not in ETF_UNIVERSE:
        raise ValueError(f"不支持的 ETF: {symbol}")
    code, market, label = ETF_UNIVERSE[symbol]
    out_root = Path(out_root or ROOT / "work" / "v1_1_backtests") / f"{symbol}-{strategy_key}"
    out_root.mkdir(parents=True, exist_ok=True)
    loader = MemoryLoader(out_root / "data")
    data = loader.fetch([code], start, end)
    if code not in data:
        return {"symbol": symbol, "strategy": strategy_key, "status": "FAIL", "reason": loader.failures.get(code), "provenance": {}}
    df = data[code]
    if len(df) < 240:
        return {"symbol": symbol, "strategy": strategy_key, "status": "PARTIAL", "reason": f"仅 {len(df)} 根日线，低于波段最低样本 240 根", "provenance": asdict(loader.provenance[code])}
    strategies = {
        "buy_hold": BuyAndHold(), "monthly_dca": MonthlyDCA(),
        "staged": StagedLumpSum(), "ma200": MA200(),
    }
    if strategy_key in {"valuation_percentile", "valuation_trend"}:
        return {"symbol": symbol, "strategy": strategy_key, "status": "NOT_VERIFIED", "reason": "现有端点没有 ETF 历史估值序列，不能用价格分位替代估值分位", "provenance": asdict(loader.provenance[code])}
    adjustment = "rebalance" if strategy_key in {"monthly_dca", "staged"} else "hold"
    strategy = strategies.get(strategy_key)
    if strategy is None and strategy_key == "prefunded":
        result = {"symbol": symbol, "label": label, "code": code, "market": market, "strategy": strategy_key,
                  "strategy_label": "初始资金预置后分期投入", "status": "PARTIAL",
                  "cashflow": simulate_cash_flow_model(df, "prefunded", cash, cash_rate=0.02, market=market),
                  "provenance": asdict(loader.provenance[code]), "metadata": loader.metadata.get(code, {})}
        return result
    if strategy is None:
        raise ValueError(f"不支持的策略: {strategy_key}")
    engine_config = {"initial_cash": cash, "position_adjustment": adjustment}
    engine = ChinaAEngine(engine_config) if market == "CN" else GlobalEquityEngine(engine_config, market="us")
    config = _config([code], start, end, market, cash, "INDEX:sh000300" if market == "CN" else "INDEX:SPY", adjustment)
    try:
        metrics = engine.run_backtest(config=config, loader=loader, signal_engine=strategy,
                                      run_dir=out_root, bars_per_year=252)
    except Exception as exc:
        return {"symbol": symbol, "strategy": strategy_key, "status": "FAIL", "reason": f"{type(exc).__name__}: {exc}", "provenance": asdict(loader.provenance[code])}
    metrics["xirr"] = _xirr_for_strategy(metrics, df, getattr(strategy, "name", ""), cash)
    if strategy_key == "monthly_dca":
        cashflow = simulate_cash_flow_model(df, "monthly_external", cash, market=market)
        metrics["xirr"] = cashflow["xirr"]
    elif strategy_key == "staged":
        cashflow = simulate_cash_flow_model(df, "six_batches", cash, market=market)
    else:
        cashflow = None
    metadata = loader.metadata.get(code, {})
    result_status = "PARTIAL" if metadata.get("corporate_actions_status") == "NOT_VERIFIED" else "PASS"
    result = {
        "symbol": symbol, "label": label, "code": code, "market": market,
        "strategy": strategy_key, "strategy_label": getattr(strategy, "name", strategy_key),
        "status": result_status, "metrics": metrics,
        "provenance": asdict(loader.provenance[code]),
        "metadata": metadata,
        "cashflow": cashflow,
        "run_card": {"symbol": symbol, "code": code, "start": start, "end": end, "frequency": "1D", "adjustment": "qfq_indicators_raw_execution" if market == "CN" else "Yahoo OHLC", "parameters": {"strategy": strategy_key, "initial_cash": cash, "position_adjustment": adjustment}, "transaction_costs": "ChinaAEngine" if market == "CN" else "GlobalEquityEngine", "engine_version": "Vibe-Research 2.2.8 + V1.1.1", "code_commit": _git_commit(), "data_hash": metadata.get("data_hash"), "status": result_status},
        "limitations": [
            "A股使用腾讯前复权价格，涨跌停判断使用复权前收的近似值",
            "现金分红、分红再投资和现金收益没有独立数据端点，结果是价格口径",
            "历史 ETF 成分变化和历史估值分位未接入",
            "定投与分批投入模型把现金预置在初始资金中，XIRR 仅作为现金流近似",
        ],
    }
    (out_root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return result


def run_matrix(symbols: list[str], strategies: list[str], out_root: Path | None = None) -> dict[str, Any]:
    results = []
    for symbol in symbols:
        for strategy in strategies:
            results.append(run_backtest(symbol, strategy, out_root=out_root))
    payload = {"generated_at": pd.Timestamp.utcnow().isoformat(), "results": results}
    path = Path(out_root or ROOT / "work" / "v1_1_backtests") / "matrix.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    symbols = sys.argv[1].split(",") if len(sys.argv) > 1 else ["159915", "512480", "VOO", "QQQM"]
    strategies = ["buy_hold", "monthly_dca", "staged", "prefunded", "ma200", "valuation_percentile", "valuation_trend"]
    print(json.dumps(run_matrix(symbols, strategies), ensure_ascii=False, indent=2, default=str))
