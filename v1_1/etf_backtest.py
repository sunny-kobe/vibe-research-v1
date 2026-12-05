"""Standalone ETF pricing ledger for the Vibe Research extension."""

from __future__ import annotations

import argparse
import json
import hashlib
import math
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import mean, stdev
from typing import Any, Dict

import pandas as pd

from .data_quality import fetch_endpoint, read_raw_rows
from .runtime import PRODUCT_ROOT, ROOT
from v1_2.calendar import CN, completed_daily
from v1_2.market import quote_quality, tencent_quotes
from v1_2.cash_distributions import DistributionLedger, parse_distributions
from v1_2.reference_prices import validate_reference
from v1_2.strategy import round_tick


sys.path.insert(0, str(PRODUCT_ROOT))

from backtest.loader import SymbolProvenance  # noqa: E402
from backtest.portfolio_perf import xirr  # noqa: E402


ETF_UNIVERSE = {
    "563360": ("563360.SH", "CN", "A500ETF"),
    "159915": ("159915.SZ", "CN", "创业板ETF"),
    "512480": ("512480.SH", "CN", "半导体ETF"),
    "520500": ("520500.SH", "CN", "恒生创新药ETF"),
    "159819": ("159819.SZ", "CN", "人工智能ETF"),
    "515880": ("515880.SH", "CN", "通信ETF"),
    "VOO": ("VOO", "US", "VOO"),
    "QQQM": ("QQQM", "US", "QQQM"),
}
LEDGER_METRICS = ("total_return", "time_weighted_return", "xirr", "max_drawdown", "fees", "final_value",
                  "max_capital_exposure", "average_capital_exposure", "annualized_volatility",
                  "cagr", "sharpe", "sortino", "trade_count", "holding_sessions")
RISK_SESSIONS_PER_YEAR = 252
STRATEGY_MODELS = {"buy_hold": "buy_hold", "monthly_dca": "monthly_external",
                   "staged": "six_batches", "prefunded": "prefunded", "ma200": "ma200"}


class MemoryLoader:
    name = "vibe-v1.1"

    def __init__(self, out_dir: Path, daily_range=None):
        self.daily_range = daily_range or {}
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
        execution_status = "NOT_VERIFIED" if code.endswith((".SH", ".SZ")) else "PASS"
        corporate_actions_status = "NOT_VERIFIED"
        reference_evidence = None
        if code.startswith("INDEX:"):
            raw = code.split(":", 1)[1]
            qfq_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "qfq", "count": 640, **self.daily_range}, self.out_dir / "benchmark" / "qfq")
            raw_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "", "count": 640, **self.daily_range}, self.out_dir / "benchmark" / "raw")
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
            qfq_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "qfq", "count": 640, **self.daily_range}, self.out_dir / code.replace(".", "_") / "qfq")
            raw_result = fetch_endpoint("tx_kline", raw, {"period": "day", "adjust": "", "count": 640, **self.daily_range}, self.out_dir / code.replace(".", "_") / "raw")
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
            if envelope.get("status") not in {"ok", "partial"}:
                raise RuntimeError(f"美股 {code} Yahoo 取数失败")
            refs = (envelope.get("extra") or {}).get("raw_files") or []
            result_dir = Path(result["out_dir"])
            raw_path = next((result_dir / r for r in reversed(refs) if str(r).endswith(".json")), None)
            if raw_path is None or not raw_path.exists():
                raise RuntimeError(f"美股 {code} 没有可用 Yahoo 原始序列")
            payload = json.loads(raw_path.read_text(encoding="utf-8"))
            chart = (((payload.get("chart") or {}).get("result") or [{}])[0])
            if (chart.get("meta") or {}).get("symbol") != code:
                raise ValueError("Yahoo 日线标的与请求不符")
            raw_refs.append(str(raw_path))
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
            now = datetime.now(timezone.utc)
            latest_day = df.index[-1].date() if not df.empty else None
            if latest_day and latest_day >= now.astimezone(CN).date() and not code.startswith("INDEX:"):
                symbol = self._cn_symbol(code)
                try:
                    snapshots, raw_quote = tencent_quotes([symbol])
                    current = snapshots[symbol]
                    quote_ok = quote_quality(current, symbol, datetime.now(timezone.utc), 90, "close")["status"] == "PASS"
                    if (quote_ok and current.at.date() == latest_day
                            and abs(current.price - df.iloc[-1]["close"]) < 0.0005):
                        raw_path = self.out_dir / code.replace(".", "_") / "closing-quote.txt"
                        raw_path.parent.mkdir(parents=True, exist_ok=True)
                        raw_path.write_text(raw_quote, encoding="utf-8")
                        raw_refs.append(str(raw_path))
                        df.loc[df.index[-1], ["pre_close", "raw_pre_close", "reference_verified",
                                              "limit_up", "limit_down"]] = [
                            current.reference, current.reference, True, current.upper, current.lower]
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    pass
                if not completed_daily(latest_day, now, bool(df.iloc[-1]["reference_verified"])):
                    df = df.iloc[:-1]
            used = []
            archive = os.getenv("VIBE_EXECUTION_REFERENCES")
            if archive and code.endswith((".SH", ".SZ")):
                df, used = apply_observed_references(df, code, Path(archive))
                raw_refs.extend(used)
            if code.endswith((".SH", ".SZ")):
                verified_rows = int(df["reference_verified"].sum())
                reference_evidence = {"verified_rows": verified_rows, "raw_daily_rows": len(df),
                                      "replayed_observed_rows": len(used)}
                if verified_rows:
                    execution_status = "PASS" if verified_rows == len(df) else "PARTIAL"
            data_hash = _hash_frame(df)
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
            "reference_evidence": reference_evidence,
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


def calculate_xirr(flows: list[tuple[date, float]]) -> float | None:
    try:
        return xirr(flows)
    except Exception:
        return None


def build_cash_flow_schedule(index: pd.DatetimeIndex, model: str, amount: float) -> list[tuple[date, float]]:
    dates = pd.DatetimeIndex(index).sort_values()
    if not len(dates) or not math.isfinite(amount) or amount <= 0:
        return []
    months = dates.to_period("M")
    firsts = dates[~months.duplicated()]
    if model == "monthly_external":
        return [(stamp.date(), -amount) for stamp in firsts]
    if model == "six_batches":
        scheduled = dates[:120:20]
        return [(stamp.date(), -amount / 6) for stamp in scheduled]
    if model in {"buy_hold", "prefunded", "ma200"}:
        return [(dates[0].date(), -amount)]
    raise ValueError(f"unknown cash flow model: {model}")


@dataclass(frozen=True)
class TradingRules:
    lot: int
    tick: float
    commission: float
    minimum: float
    sell_tax: float = 0.0
    limit: float | None = None

    def fee(self, notional, side):
        return max(self.minimum, notional * self.commission) + (notional * self.sell_tax if side == "SELL" else 0)

    def quantity(self, budget, price):
        affordable = max(0, min((budget - self.minimum) / price, budget / (price * (1 + self.commission))))
        return math.floor(affordable / self.lot) * self.lot if self.lot else affordable


def trading_rules(market, instrument_type, symbol=None):
    if market == "US" and instrument_type in {"etf", "stock"}:
        return TradingRules(0, .01, 0, 0)
    if market == "CN" and instrument_type == "etf":
        return TradingRules(100, .001, .00025, 5, limit={
            "159915": .20, "159819": .20, "512480": .10, "515880": .10,
            "563360": .10, "520500": .10,
        }.get(symbol))
    if market == "CN" and instrument_type == "stock" and symbol == "601899":
        return TradingRules(100, .01, .00025, 5, .0005, .10)
    raise ValueError("unverified market and instrument type")


def us_distribution_adjusted_close(close, distributions):
    """Forward-normalize the signal series at each declared ex-date."""
    sessions = {stamp.date(): stamp for stamp in close.index}
    first, last = close.index[0].date(), close.index[-1].date()
    cash_by_day = {}
    for event in distributions:
        if first < event.ex_date <= last:
            if event.ex_date not in sessions:
                raise ValueError("DISTRIBUTION_EX_BAR_MISSING")
            cash_by_day[event.ex_date] = cash_by_day.get(event.ex_date, 0.0) + event.cash_per_share
    previous_close = close.shift(1)
    factors = pd.Series(1.0, index=close.index)
    for day, cash in cash_by_day.items():
        stamp = sessions[day]
        reference = float(previous_close.at[stamp])
        if not math.isfinite(reference) or not 0 < cash < reference:
            raise ValueError("INVALID_DISTRIBUTION_SIGNAL_REFERENCE")
        factors.at[stamp] = reference / (reference - cash)
    if not cash_by_day:
        return None
    return close * factors.cumprod()


def simulate_cash_flow_model(df, model, amount, cash_rate=0.0, market="US", *,
                             instrument_type="etf", symbol=None, start=None, distributions=(),
                             rules_override=None, slippage_ticks=0, ma_days=200, initial_etf_weight=1.0):
    full = df.sort_index()
    if full.empty or full.index.has_duplicates or not math.isfinite(cash_rate) or cash_rate <= -1:
        raise ValueError("invalid price series or cash rate")
    if not 0 <= initial_etf_weight <= 1 or (model != "buy_hold" and initial_etf_weight != 1):
        raise ValueError("partial initial ETF allocation requires buy_hold and a weight from zero to one")
    rows = full.loc[str(start):] if start is not None else full
    schedule = build_cash_flow_schedule(rows.index, model, amount)
    if not schedule:
        raise ValueError("empty evaluation window or invalid contribution")
    contributions = {day: -value for day, value in schedule}
    deploy = dict(build_cash_flow_schedule(rows.index, "six_batches", amount)) if model == "prefunded" else {}
    rules = rules_override or trading_rules(market, instrument_type, symbol)
    if type(slippage_ticks) is not int or slippage_ticks < 0:
        raise ValueError("invalid slippage ticks")
    try:
        slippage = float(Decimal(str(rules.tick)) * slippage_ticks)
    except OverflowError as exc:
        raise ValueError("slippage price is not finite") from exc
    if not math.isfinite(slippage):
        raise ValueError("slippage price is not finite")
    distributions = tuple(distributions)
    if distributions and (market not in {"CN", "US"} or instrument_type != "etf"):
        raise ValueError("CASH_DISTRIBUTIONS_REQUIRE_CN_OR_US_ETF")
    currency = "USD" if market == "US" else "CNY"
    distributions_ledger = DistributionLedger(distributions, set(rows.index.date), currency)
    signal_basis = None
    if model == "ma200":
        if type(ma_days) is not int or ma_days < 2:
            raise ValueError("moving-average period must be an integer of at least 2")
        signal_close = full.get("technical_close", full["close"])
        if market == "US":
            adjusted = us_distribution_adjusted_close(full["close"], distributions)
            if adjusted is not None:
                signal_close = adjusted
                signal_basis = "US_DECLARED_CASH_DISTRIBUTION_ADJUSTED_CLOSE"
            else:
                signal_basis = ("US_RAW_CLOSE" if signal_close.equals(full["close"])
                                else "US_PROVIDED_TECHNICAL_CLOSE")
        else:
            signal_basis = "CN_TECHNICAL_CLOSE" if "technical_close" in full else "CN_RAW_CLOSE"
        ma = signal_close.rolling(ma_days, min_periods=ma_days).mean()
        trend = (signal_close > ma).where(ma.notna()).shift(1)
        if pd.isna(trend.loc[rows.index[0]]):
            reason = "MA200_WARMUP_MISSING" if ma_days == 200 else "MA_WARMUP_MISSING"
            return {"model": model, "status": "NOT_VERIFIED", "reason": reason,
                    "signal_price_basis": signal_basis}
    cash = shares = fees = cash_yield = units = 0.0
    distribution_reserve = 0.0
    equity, trades, blocked = [], [], []
    exposure_observations = []
    daily_returns = []
    pending = 0.0
    holding_target = None
    last_day = None
    nav, high_water, drawdown = 1.0, 1.0, 0.0
    for stamp, row in rows.iterrows():
        day = stamp.date()
        opened, closed = float(row["open"]), float(row["close"])
        if not all(math.isfinite(price) and price > 0 for price in (opened, closed)):
            raise ValueError("invalid OHLC price")
        if last_day is not None:
            interest_rate = (1 + cash_rate) ** ((day - last_day).days / 365) - 1
            interest = cash * interest_rate
            cash += interest
            cash_yield += interest
            distribution_reserve *= 1 + interest_rate
        distributions_ledger.open(day, shares)
        contribution = contributions.get(day, 0.0)
        if contribution:
            before_contribution = cash + shares * opened + distributions_ledger.receivable
            opening_nav = before_contribution / units if units else 1.0
            if opening_nav <= 0:
                raise ArithmeticError("cannot issue units at nonpositive NAV")
            units += contribution / opening_nav
            cash += contribution
        if model == "buy_hold":
            pending += contribution * initial_etf_weight
        elif model in {"monthly_external", "six_batches"}:
            pending += contribution
        elif model == "prefunded":
            pending += -deploy.get(day, 0.0)
        else:
            desired = trend.loc[stamp]
            if not pd.isna(desired):
                holding_target = bool(desired)
            pending = cash - distribution_reserve if holding_target else 0
        side = "SELL" if model == "ma200" and holding_target is False and shares else "BUY"
        execution_price = opened
        if slippage_ticks:
            offset = slippage_ticks if side == "BUY" else -slippage_ticks
            execution_price = float(Decimal(str(opened)) + Decimal(str(rules.tick)) * offset)
        if side == "SELL":
            quantity = shares
        else:
            quantity = rules.quantity(min(pending, cash - distribution_reserve), execution_price)
        if quantity > 1e-10:
            reason = None
            if not math.isfinite(execution_price) or execution_price <= 0:
                reason = "INVALID_EXECUTION_PRICE"
            elif market == "CN":
                reference = float(row.get("raw_pre_close", math.nan))
                verified = row.get("reference_verified", False)
                if pd.isna(verified) or not verified or rules.limit is None or not math.isfinite(reference) or reference <= 0:
                    reason = "EXCHANGE_REFERENCE_NOT_VERIFIED"
                elif abs(round_tick(opened, rules.tick) - opened) > 1e-8:
                    reason = "INVALID_TICK"
                else:
                    upper, lower = (round_tick(Decimal(str(reference)) * (1 + Decimal(str(offset))), rules.tick)
                                    for offset in (rules.limit, -rules.limit))
                    supplied = (row.get("limit_up", math.nan), row.get("limit_down", math.nan))
                    if all(pd.notna(value) for value in supplied) and (upper, lower) != supplied:
                        reason = "LIMIT_MISMATCH"
                    elif any(not lower <= price <= upper or (side == "BUY" and price == upper) or
                             (side == "SELL" and price == lower) for price in (opened, execution_price)):
                        reason = "LIMIT_OR_UNFILLABLE"
            if reason:
                blocked.append({"date": day.isoformat(), "side": side, "reason": reason})
            else:
                notional = quantity * execution_price
                fee = rules.fee(notional, side)
                if side == "BUY":
                    debit = notional + fee
                    if debit > cash - distribution_reserve + 1e-8:
                        raise ArithmeticError("trade exceeds unlevered cash")
                    cash = max(distribution_reserve, cash - debit)
                    pending = max(0.0, pending - debit)
                    shares += quantity
                elif notional - fee + cash - distribution_reserve >= 0:
                    cash += notional - fee
                    shares = 0.0
                else:
                    blocked.append({"date": day.isoformat(), "side": side, "reason": "SALE_FEE_EXCEEDS_CASH"})
                    fee = 0.0
                    quantity = 0.0
                if quantity:
                    fees += fee
                    trades.append({"date": day.isoformat(), "side": side, "quantity": quantity,
                                   "price": execution_price, "fee": fee, "cash_after": cash})
        distribution_payment = distributions_ledger.close(day, shares)
        cash += distribution_payment
        distribution_reserve += distribution_payment
        gross_exposure = shares * closed
        value = cash + gross_exposure + distributions_ledger.receivable
        capital_exposure = gross_exposure / value if value > 0 else None
        if capital_exposure is not None:
            exposure_observations.append(capital_exposure)
        previous_nav = nav
        nav = value / units
        if previous_nav > 0:
            daily_returns.append(nav / previous_nav - 1)
        high_water = max(high_water, nav)
        drawdown = min(drawdown, nav / high_water - 1)
        equity.append({"date": day.isoformat(), "cash": cash, "shares": shares, "close": closed,
                       "value": value, "unit_nav": nav, "contribution": contribution,
                       "gross_exposure": gross_exposure, "capital_exposure": capital_exposure,
                       "dividend_receivable": distributions_ledger.receivable,
                       "distribution_cash_reserve": distribution_reserve})
        if model == "ma200":
            equity[-1]["signal_close"] = float(signal_close.at[stamp])
        last_day = day
    final_value = equity[-1]["value"]
    flows = schedule + [(last_day, final_value)]
    invested = sum(contributions.values())
    elapsed_days = (last_day - schedule[0][0]).days
    cagr = None
    if elapsed_days and nav >= 0:
        try:
            annualized_growth = nav ** (365 / elapsed_days) - 1
        except OverflowError:
            annualized_growth = math.inf
        if math.isfinite(annualized_growth):
            cagr = annualized_growth

    volatility = sharpe = sortino = None
    if len(daily_returns) == len(equity) > 1:
        scale = math.sqrt(RISK_SESSIONS_PER_YEAR)
        deviation = stdev(daily_returns)
        average_return = mean(daily_returns)
        downside = math.sqrt(mean(min(value, 0.0) ** 2 for value in daily_returns))
        volatility = deviation * scale
        sharpe = average_return / deviation * scale if deviation else None
        sortino = average_return / downside * scale if downside else None
    return {"model": model, "cash_flows": [{"date": day.isoformat(), "amount": value} for day, value in flows],
            "final_value": final_value, "invested": invested, "fees": fees, "idle_cash_return": cash_yield,
            "xirr": calculate_xirr(flows) if last_day > schedule[0][0] else None,
            "total_return": final_value / invested - 1, "time_weighted_return": nav - 1,
            "max_drawdown": drawdown,
            "max_capital_exposure": max(exposure_observations, default=None),
            "average_capital_exposure": (sum(exposure_observations) / len(exposure_observations)
                                         if exposure_observations else None),
            "annualized_volatility": volatility, "cagr": cagr, "sharpe": sharpe, "sortino": sortino,
            "trade_count": len(trades), "holding_sessions": sum(row["shares"] > 0 for row in equity),
            "trades": trades, "equity": equity, "blocked": blocked,
            "status": "PARTIAL" if blocked else "PASS", "distribution_cash": distributions_ledger.paid,
            "distribution_currency": currency,
            "distribution_cash_cny": distributions_ledger.paid if currency == "CNY" else None,
            "distribution_payments": distributions_ledger.payments, "signal_price_basis": signal_basis}


def simulate_cost_sensitivity(df, model, amount, market="US", *, instrument_type="etf",
                              symbol=None, start=None, distributions=(), scenarios=None,
                              cash_rate=0.0, ma_days=200, initial_etf_weight=1.0):
    """Run explicit fee and slippage scenarios through the same cash-flow ledger."""
    base = trading_rules(market, instrument_type, symbol)
    if scenarios is None:
        scenarios = [{"label": "base"}]
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("cost scenarios are required")
    distributions = tuple(distributions)
    outputs = []
    labels = set()
    multiplier_keys = ("commission_multiplier", "minimum_commission_multiplier", "sell_tax_multiplier")
    cash_flow_schedule = None
    for raw in scenarios:
        if not isinstance(raw, dict) or not isinstance(raw.get("label"), str) or not raw["label"].strip():
            raise ValueError("cost scenario label is required")
        label = raw["label"].strip()
        if label in labels or set(raw) - {"label", "slippage_ticks", *multiplier_keys}:
            raise ValueError("duplicate cost scenario label or unknown parameter")
        labels.add(label)
        multipliers = {key: raw.get(key, 1.0) for key in multiplier_keys}
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
               for value in multipliers.values()):
            raise ValueError("cost scenario multipliers must be nonnegative numbers")
        slippage = raw.get("slippage_ticks", 0)
        if type(slippage) is not int or slippage < 0:
            raise ValueError("cost scenario slippage_ticks must be a nonnegative integer")
        rules = replace(
            base,
            commission=base.commission * multipliers["commission_multiplier"],
            minimum=base.minimum * multipliers["minimum_commission_multiplier"],
            sell_tax=base.sell_tax * multipliers["sell_tax_multiplier"],
        )
        ledger = simulate_cash_flow_model(
            df, model, amount, cash_rate=cash_rate, market=market,
            instrument_type=instrument_type, symbol=symbol, start=start,
            distributions=distributions, rules_override=rules, slippage_ticks=slippage, ma_days=ma_days,
            initial_etf_weight=initial_etf_weight,
        )
        schedule = ledger.get("cash_flows", [])[:-1]
        if cash_flow_schedule is None:
            cash_flow_schedule = schedule
        elif schedule != cash_flow_schedule:
            raise RuntimeError("cost scenarios changed external cash-flow schedule")
        outputs.append({
            "label": label,
            "parameters": {**multipliers, "slippage_ticks": slippage},
            "effective_costs": asdict(rules),
            "status": ledger["status"],
            "reason": ledger.get("reason"),
            "metrics": ledger_metrics(ledger),
            "blocked": ledger.get("blocked", []),
        })
    statuses = {item["status"] for item in outputs}
    status = statuses.pop() if len(statuses) == 1 else "PARTIAL"
    return {"version": 1, "status": status, "model": model, "market": market,
            "symbol": symbol, "cash_flow_schedule": cash_flow_schedule,
            "scenarios": outputs,
            "limitations": ["固定滑点仅为成本假设，未模拟成交队列或成交量冲击"]}


def ledger_metrics(ledger):
    if "final_value" not in ledger or (ledger["blocked"] and not ledger["trades"]):
        return None
    return {key: ledger[key] for key in LEDGER_METRICS}


def build_a_share_frame(qfq_rows: list[dict[str, Any]], raw_rows: list[dict[str, Any]]) -> pd.DataFrame:
    def frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
        result = pd.DataFrame(rows)
        result["date"] = pd.to_datetime(result["date"])
        result = result.set_index("date").sort_index()
        if result.index.has_duplicates:
            raise ValueError("duplicate daily bar")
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
    verified = result.get("reference_verified", pd.Series(False, index=result.index)).eq(True)
    reference = pd.to_numeric(result.get("reference_price", pd.Series(float("nan"), index=result.index)),
                              errors="coerce")
    result["reference_verified"] = verified & reference.gt(0)
    result["pre_close"] = reference.where(result["reference_verified"])
    for side in ("limit_up", "limit_down"):
        if side not in result:
            result[side] = float("nan")
    result["raw_open"] = result["open"]
    result["raw_pre_close"] = result["pre_close"]
    result["adjustment_factor"] = result["technical_close"] / result["close"]
    return result


def apply_observed_references(frame, code, archive):
    if not archive.is_dir():
        raise ValueError("REFERENCE_ARCHIVE_UNAVAILABLE")
    symbol = MemoryLoader._cn_symbol(code)
    dates = {stamp.date().isoformat(): stamp for stamp in frame.index}
    result = frame.copy()
    used = []
    for path in sorted(archive.glob(f"{symbol}-*.json")):
        day = path.stem.removeprefix(f"{symbol}-")
        if day not in dates:
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("INVALID_REFERENCE_ARCHIVE_PATH")
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["symbol"] != symbol or record["session_date"] != day:
            raise ValueError("REFERENCE_ARCHIVE_SCOPE_MISMATCH")
        reference = validate_reference(record)
        at = dates[day]
        daily = result.loc[at]
        for quote in reference["observations"]:
            price = quote["price"]
            if not float(daily["low"]) <= price <= float(daily["high"]):
                raise ValueError("REFERENCE_QUOTE_OUTSIDE_DAILY_RANGE")
            if quote["mode"] == "close" and abs(float(daily["close"]) - price) >= 0.0005:
                raise ValueError("REFERENCE_QUOTE_DIFFERS_FROM_DAILY_CLOSE")
        verified = daily.get("reference_verified", False)
        if pd.notna(verified) and verified:
            prior = {"raw_pre_close": "reference_price", "limit_up": "limit_up", "limit_down": "limit_down"}
            if any(pd.notna(daily.get(column)) and float(daily[column]) != reference[key]
                   for column, key in prior.items()):
                raise ValueError("REFERENCE_CONFLICTS_WITH_VERIFIED_BAR")
        result.loc[at, ["pre_close", "raw_pre_close", "reference_verified", "limit_up", "limit_down"]] = [
            reference["reference_price"], reference["reference_price"], True, reference["limit_up"],
            reference["limit_down"],
        ]
        used.append(str(path))
    return result, used


def _hash_frame(frame: pd.DataFrame) -> str:
    return hashlib.sha256(frame.to_csv().encode()).hexdigest()


def _git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return None


def run_backtest(symbol: str, strategy_key: str, start: str = "2024-04-01", end: str = "2026-11-30",
                 cash: float = 100_000.0, out_root: Path | None = None, *,
                 loader: MemoryLoader | None = None, ma_days=200, evaluate_costs=True,
                 initial_etf_weight=1.0) -> dict[str, Any]:
    code, market, label = ETF_UNIVERSE[symbol]
    out = Path(out_root or ROOT / "work" / "v1_1_backtests") / f"{symbol}-{strategy_key}"
    out.mkdir(parents=True, exist_ok=True)
    base = {"symbol": symbol, "label": label, "code": code, "market": market, "strategy": strategy_key}
    if strategy_key in {"valuation_percentile", "valuation_trend"}:
        return base | {"status": "NOT_VERIFIED", "reason": "缺少 ETF 历史估值序列"}
    history_start = start
    if strategy_key == "ma200":
        if type(ma_days) is not int or ma_days < 2:
            raise ValueError("moving-average period must be an integer of at least 2")
        history_start = (date.fromisoformat(start) - timedelta(days=max(450, ma_days * 2 + 30))).isoformat()
    loader = loader or MemoryLoader(out / "data", {"start": history_start, "end": end})
    df = loader.fetch([code], history_start, end).get(code)
    if df is None or df.loc[start:end].empty:
        return base | {"status": "FAIL", "reason": loader.failures.get(code) or "回测区间无日线"}
    distributions, distribution_source = [], None
    declared_actions = os.getenv("VIBE_CASH_DISTRIBUTIONS")
    if declared_actions:
        directory = Path(declared_actions)
        if not directory.is_dir():
            raise ValueError("CASH_DISTRIBUTION_ARCHIVE_UNAVAILABLE")
        path = directory / f"{symbol}.json"
        if path.exists():
            if not path.is_file() or path.is_symlink():
                raise ValueError("CASH_DISTRIBUTION_ARCHIVE_PATH_INVALID")
            raw_actions = path.read_bytes()
            currency = "USD" if market == "US" else "CNY"
            distributions = parse_distributions(raw_actions, symbol, currency)
            distribution_source = {"path": str(path), "sha256": hashlib.sha256(raw_actions).hexdigest(),
                                   "declared_events": len(distributions), "currency": currency,
                                   "scope": "DECLARED_EVENTS_ONLY"}
    model = STRATEGY_MODELS[strategy_key]
    ledger = simulate_cash_flow_model(df, model, cash, market=market, symbol=symbol, start=start,
                                      distributions=distributions, ma_days=ma_days,
                                      initial_etf_weight=initial_etf_weight)
    cost_sensitivity = None
    sensitivity_path = os.getenv("VIBE_COST_SENSITIVITY")
    if evaluate_costs and sensitivity_path:
        path = Path(sensitivity_path)
        if path.is_symlink() or not path.is_file():
            raise ValueError("COST_SENSITIVITY_ARCHIVE_PATH_INVALID")
        raw_scenarios = path.read_bytes()
        scenarios = json.loads(raw_scenarios)
        if not isinstance(scenarios, list):
            raise ValueError("cost scenario file must contain a JSON array")
        cost_sensitivity = simulate_cost_sensitivity(
            df, model, cash, market=market, symbol=symbol, start=start,
            distributions=distributions, scenarios=scenarios, ma_days=ma_days,
            initial_etf_weight=initial_etf_weight,
        )
        cost_sensitivity["scenario_sha256"] = hashlib.sha256(raw_scenarios).hexdigest()
    metrics = ledger_metrics(ledger)
    metadata = loader.metadata[code]
    status = "PARTIAL" if ledger["status"] == "PASS" else ledger["status"]
    result = base | {
        "status": status, "reason": ledger.get("reason") or ("未核验历史实际参考价，无法撮合" if metrics is None else None),
        "metrics": metrics, "ledger": ledger, "provenance": asdict(loader.provenance[code]), "metadata": metadata,
        "cost_sensitivity": cost_sensitivity,
        "run_card": {"engine_version": "V1.2-ledger-6", "code_commit": _git_commit(), "data_hash": metadata["data_hash"],
                     "evaluation_data_hash": _hash_frame(df),
                     "execution_window_hash": _hash_frame(df.loc[start:end]),
                     "first_simulated_bar": ledger.get("equity", [{}])[0].get("date"),
                     "last_simulated_bar": ledger.get("equity", [{}])[-1].get("date"),
                     "start": start, "end": end, "amount": cash, "model": model,
                     "signal_price_basis": ledger.get("signal_price_basis"),
                     "ma_days": ma_days if model == "ma200" else None,
                     "initial_etf_weight": initial_etf_weight if model == "buy_hold" else None,
                     "risk_sessions_per_year": RISK_SESSIONS_PER_YEAR, "risk_target_return": 0.0,
                     "costs": asdict(trading_rules(market, "etf", symbol)),
                     "cash_distributions": distribution_source},
        "limitations": ["现金分红仅计入所附分派档案，拆合股、税费及分红再投资待核验", "佣金为示例费率",
                        "无队列和成交量冲击模型", "每月定投金额按每月计，其余模型为总资金"],
    }
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n",
                                     encoding="utf-8")
    return result


def run_matrix(symbols: list[str], strategies: list[str], out_root: Path | None = None) -> dict[str, Any]:
    results = []
    for symbol in symbols:
        loader = MemoryLoader(Path(out_root or ROOT / "work" / "v1_1_backtests") / "data" / symbol,
                              {"start": "2023-01-07" if "ma200" in strategies else "2024-04-01", "end": "2026-11-30"})
        for strategy in strategies:
            results.append(run_backtest(symbol, strategy, out_root=out_root, loader=loader))
    payload = {"generated_at": pd.Timestamp.utcnow().isoformat(), "results": results}
    path = Path(out_root or ROOT / "work" / "v1_1_backtests") / "matrix.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return payload


def usable_backtest(result):
    return result.get("metrics") is not None and result["ledger"]["status"] == "PASS"


def matching_backtest_inputs(strategy, benchmark):
    fields = ("execution_window_hash", "cash_distributions", "costs",
              "first_simulated_bar", "last_simulated_bar")
    return (
        (strategy["symbol"], strategy["market"]) == (benchmark["symbol"], benchmark["market"])
        and strategy["ledger"]["cash_flows"][:-1] == benchmark["ledger"]["cash_flows"][:-1]
        and all(strategy["run_card"][key] == benchmark["run_card"][key] for key in fields)
    )


def benchmark_differences(strategy, benchmark):
    left, right = strategy["metrics"], benchmark["metrics"]
    keys = {
        "final_value_difference": "final_value",
        "twr_difference": "time_weighted_return",
        "max_drawdown_difference": "max_drawdown",
        "average_exposure_difference": "average_capital_exposure",
        "annualized_volatility_difference": "annualized_volatility",
    }
    return {name: left[key] - right[key] if left[key] is not None and right[key] is not None else None
            for name, key in keys.items()}


def run_ma200_holdout(symbol, start, holdout_start, end, cash, out_root, *, loader=None):
    first, split, last = map(date.fromisoformat, (start, holdout_start, end))
    if not first < split <= last:
        raise ValueError("holdout must start after the first date and no later than the end date")
    if not math.isfinite(cash) or cash <= 0:
        raise ValueError("cash must be positive and finite")
    history_start = (pd.Timestamp(first) - pd.Timedelta(days=450)).date().isoformat()
    out = Path(out_root)
    loader = loader or MemoryLoader(out / "data", {"start": history_start, "end": str(last)})
    windows = {}
    for name, left, right in (
        ("in_sample", first, split - timedelta(days=1)),
        ("holdout", split, last),
    ):
        runs = {strategy: run_backtest(symbol, strategy, str(left), str(right), cash, out / name, loader=loader)
                for strategy in ("ma200", "buy_hold")}
        ma, passive = runs["ma200"], runs["buy_hold"]
        comparison_reason = None
        if not all(map(usable_backtest, runs.values())):
            comparison_reason = "UNVERIFIED_BACKTEST_EXECUTION"
        elif not matching_backtest_inputs(ma, passive):
            comparison_reason = "INCONSISTENT_BACKTEST_INPUTS"
        comparison = None if comparison_reason else benchmark_differences(ma, passive)
        with_distributions = comparison is not None and ma["run_card"]["cash_distributions"] is not None
        windows[name] = {
            "start": str(left), "end": str(right),
            "state": ("NOT_VERIFIED" if comparison is None else
                      "COMPARABLE_WITH_DECLARED_DISTRIBUTIONS" if with_distributions else "COMPARABLE_PRICE_MODEL"),
            "comparison_reason": comparison_reason,
            "buy_hold_comparison": comparison,
            "ma200_minus_buy_hold_value": comparison["final_value_difference"] if comparison else None,
            "strategies": {key: {field: run.get(field) for field in
                                 ("status", "reason", "metrics", "cost_sensitivity", "run_card")}
                           for key, run in runs.items()},
        }
    return {"symbol": symbol, "model": "FIXED_MA200", "capital_per_window": cash,
            "windows": windows, "limitations": [
                "每个窗口重新注资。MA200 使用窗口开始前的 200 日历史预热，策略参数固定。",
                "各策略投入相同资金，资本暴露分别报告。信号使用的价格口径见运行卡，分派覆盖以档案为准。",
                "基金总回报和等风险比较仍待验证。",
                "后段为事后指定的时间分段。前瞻样本外、滚动验证和完整公司行动仍待完成。",
            ]}


def run_walk_forward(symbol, start, end, cash, out_root, *, train_bars=252, test_bars=126,
                     candidates=(20, 60, 120, 200), loader=None):
    """Choose an MA period on each trailing window, then evaluate the next window."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if not first < last or not math.isfinite(cash) or cash <= 0:
        raise ValueError("walk-forward requires an ordered date range and positive capital")
    if any(type(n) is not int or n < 2 for n in (train_bars, test_bars)):
        raise ValueError("training and test windows must have at least two observations")
    candidates = tuple(candidates)
    if not candidates or any(type(n) is not int or n < 2 for n in candidates):
        raise ValueError("provide one or more MA periods of at least two observations")
    if len(set(candidates)) != len(candidates):
        raise ValueError("MA periods must be unique")
    candidates = tuple(sorted(candidates))
    code, _, _ = ETF_UNIVERSE[symbol]
    out = Path(out_root)
    warmup = (first - timedelta(days=max(450, max(candidates) * 2 + 30))).isoformat()
    loader = loader or MemoryLoader(out / "data", {"start": warmup, "end": end})
    frame = loader.fetch([code], warmup, end).get(code)
    if frame is None:
        raise ValueError(loader.failures.get(code) or "walk-forward prices unavailable")
    days = frame.loc[start:end].index
    if not days.is_monotonic_increasing or days.has_duplicates:
        raise ValueError("walk-forward requires strictly increasing trading dates")
    if len(days) < train_bars + test_bars:
        raise ValueError("not enough observations for a full training and test window")

    def run(folder, left, right, strategy, *, ma_days=200, evaluate_costs=True, initial_etf_weight=1.0):
        result = run_backtest(symbol, strategy, left, right, cash, folder, loader=loader,
                              ma_days=ma_days, evaluate_costs=evaluate_costs,
                              initial_etf_weight=initial_etf_weight)
        path = folder / f"{symbol}-{strategy}" / "result.json"
        summary = {key: result.get(key) for key in ("metrics", "status", "reason", "run_card", "cost_sensitivity")}
        summary["ledger_path"] = str(path.relative_to(out)) if "ledger" in result else None
        return result, summary

    windows = []
    for pivot in range(train_bars, len(days) - test_bars + 1, test_bars):
        train_start, train_end, test_start, test_end = (
            days[i].date().isoformat() for i in (pivot - train_bars, pivot - 1, pivot, pivot + test_bars - 1))
        folder = out / f"test-{test_start}"
        window = {"training": {"start": train_start, "end": train_end},
                  "test": {"start": test_start, "end": test_end, "strategies": {}},
                  "candidates": {}, "selected_ma_days": None, "status": "NOT_VERIFIED"}
        windows.append(window)
        scores = {}
        training_runs = []
        for period in candidates:
            result, summary = run(folder / "train" / str(period), train_start, train_end, "ma200",
                                  ma_days=period, evaluate_costs=False)
            window["candidates"][str(period)] = summary
            if usable_backtest(result):
                training_runs.append(result)
                score = result["metrics"]["time_weighted_return"]
                if math.isfinite(score):
                    scores[period] = score
        if len(scores) != len(candidates):
            window["reason"] = "INCOMPLETE_TRAINING_CANDIDATES"
            continue
        archive = window["candidates"][str(candidates[0])]["run_card"]["cash_distributions"]
        if any(not matching_backtest_inputs(result, training_runs[0]) for result in training_runs):
            window["reason"] = "INCONSISTENT_TRAINING_INPUTS"
            continue
        selected = min(scores, key=lambda period: (-scores[period], period))
        window["selected_ma_days"] = selected
        initial_weight = window["candidates"][str(selected)]["metrics"]["average_capital_exposure"]
        outcomes = {}
        for role, strategy, period in (("selected", "ma200", selected), ("fixed_ma200", "ma200", 200),
                                      ("buy_hold", "buy_hold", 200)):
            result, summary = run(folder / role, test_start, test_end, strategy, ma_days=period)
            outcomes[role] = result
            window["test"]["strategies"][role] = summary
        result, summary = run(folder / "exposure_benchmark", test_start, test_end, "buy_hold",
                              initial_etf_weight=initial_weight)
        outcomes["exposure_benchmark"] = result
        window["test"]["strategies"]["exposure_benchmark"] = summary
        benchmark = outcomes["buy_hold"]
        if not all(map(usable_backtest, outcomes.values())):
            window["reason"] = "UNVERIFIED_TEST_EXECUTION"
            continue
        if not all(
            matching_backtest_inputs(result, benchmark)
            and result["run_card"]["cash_distributions"] == archive
            and result["run_card"]["first_simulated_bar"] == test_start
            and result["run_card"]["last_simulated_bar"] == test_end
            for result in outcomes.values()
        ):
            window["reason"] = "INCONSISTENT_TEST_INPUTS"
            continue
        window["status"] = "EVALUATED"
        comparisons = {role: benchmark_differences(outcomes["selected"], outcomes[role])
                       for role in ("buy_hold", "fixed_ma200", "exposure_benchmark")}
        window["test"]["benchmark_comparisons"] = comparisons
        window["test"]["selected_minus_buy_hold"] = comparisons["buy_hold"]["final_value_difference"]
        window["test"]["exposure_comparison"] = {
            "initial_etf_weight": initial_weight,
            **{key: comparisons["exposure_benchmark"][key] for key in (
                "twr_difference", "average_exposure_difference", "annualized_volatility_difference")},
        }
    evaluated = sum(window["status"] == "EVALUATED" for window in windows)
    return {
        "symbol": symbol, "start": start, "end": end, "capital_per_window": cash,
        "train_bars": train_bars, "test_bars": test_bars, "candidate_ma_days": list(candidates),
        "selection": "MAX_TRAINING_TWR_THEN_SHORTEST_MA", "evaluated_windows": evaluated,
        "exposure_benchmark": "BUY_HOLD_WITH_INITIAL_WEIGHT_FROM_SELECTED_TRAINING_AVERAGE_EXPOSURE",
        "source_data_hash": loader.metadata[code]["data_hash"],
        "remaining_bars": (len(days) - train_bars) % test_bars, "windows": windows,
        "limitations": [
            "历史滚动样本外模拟。每个测试窗口从现金重新开始，窗口收益不连乘。",
            "测试组投入相同金额，各自报告暴露。分派覆盖以档案为准。",
            "部分仓位基准按训练期平均暴露设定初始配置，之后任其漂移。测试期暴露与波动可能不同。",
            "选参用基准成本。成本情景按已选参数在测试窗口独立重放。",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbols", nargs="?", default="159915,512480,VOO,QQQM")
    parser.add_argument("--start", default="2024-04-01")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--holdout-start")
    mode.add_argument("--walk-forward", action="store_true")
    parser.add_argument("--train-bars", type=int, default=252)
    parser.add_argument("--test-bars", type=int, default=126)
    parser.add_argument("--ma-days", type=int, nargs="+", default=[20, 60, 120, 200])
    parser.add_argument("--end", default="2026-11-30")
    parser.add_argument("--cash", type=float, default=100_000)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    symbols = args.symbols.split(",")
    if any(symbol not in ETF_UNIVERSE for symbol in symbols):
        parser.error("unknown ETF symbol")
    if args.walk_forward:
        if len(symbols) != 1 or args.output is None:
            parser.error("walk-forward requires one symbol and --output")
        try:
            report = run_walk_forward(symbols[0], args.start, args.end, args.cash, args.output,
                                      train_bars=args.train_bars, test_bars=args.test_bars,
                                      candidates=args.ma_days)
        except ValueError as exc:
            parser.error(str(exc))
        payload = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        (args.output / "walk-forward.json").write_text(payload, encoding="utf-8")
        print(payload, end="")
        return
    if args.holdout_start:
        if len(symbols) != 1 or args.output is None:
            parser.error("holdout requires one symbol and --output")
        try:
            report = run_ma200_holdout(symbols[0], args.start, args.holdout_start, args.end, args.cash, args.output)
        except ValueError as exc:
            parser.error(str(exc))
        payload = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        (args.output / "holdout.json").write_text(payload, encoding="utf-8")
        print(payload, end="")
        return
    if (args.start, args.end, args.cash) != ("2024-04-01", "2026-11-30", 100_000):
        parser.error("--start, --end and --cash require --holdout-start or --walk-forward")
    strategies = ["buy_hold", "monthly_dca", "staged", "prefunded", "ma200", "valuation_percentile", "valuation_trend"]
    print(json.dumps(run_matrix(symbols, strategies, args.output), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
