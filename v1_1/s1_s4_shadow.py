"""V3.2 进场规则的只读 Shadow Mode 评估。

S2-S4 使用完整日 K。S1 需要分钟量价、市场广度和核心权重承接，
缺任一项就保留缺口，不生成确定提醒。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from .data_quality import fetch_endpoint, read_raw_rows


ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = ["563360", "159915", "512480", "159819", "515880", "601899"]


def _daily(symbol: str, out_root: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    r = fetch_endpoint("tx_kline", symbol, {"period": "day", "count": 640}, out_root / symbol / "daily")
    rows = read_raw_rows(r)
    df = pd.DataFrame(rows)
    if df.empty:
        return df, r
    df["date"] = pd.to_datetime(df["date"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["close"]).sort_values("date").set_index("date"), r


def _intraday(symbol: str, out_root: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    r = fetch_endpoint("tx_kline", symbol, {"period": "m15", "count": 640}, out_root / symbol / "intraday")
    rows = read_raw_rows(r)
    df = pd.DataFrame(rows)
    if df.empty:
        return df, r
    df["date"] = pd.to_datetime(df["date"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["close"]).sort_values("date").set_index("date"), r


def _condition(ok: bool | None, detail: str) -> dict[str, Any]:
    return {"status": "PASS" if ok is True else "FAIL" if ok is False else "UNKNOWN", "detail": detail}


def _unknown_stage(detail: str, missing: list[str] | None = None) -> dict[str, Any]:
    return {"status": "UNKNOWN", "detail": detail, "conditions": [], "unmet_conditions": missing or [], "signal": "UNKNOWN", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN"}


def evaluate_daily_frame(symbol: str, daily: pd.DataFrame, intraday: pd.DataFrame, *, as_of: pd.Timestamp | None = None) -> dict[str, Any]:
    now = as_of or pd.Timestamp.now(tz="Asia/Shanghai")
    if getattr(now, "tzinfo", None) is not None:
        now_date = now.tz_convert("Asia/Shanghai").date()
    else:
        now_date = now.date()
    if daily.empty:
        unknown = {key: _unknown_stage("没有日 K 数据", ["daily_kline"]) for key in ("S2", "S3", "S4")}
        return {"symbol": symbol, "rule_version": "V3.2", "stages": {**unknown, "S1": {"status": "UNKNOWN", "detail": "没有分钟 K 数据", "conditions": [], "unmet_conditions": ["minute_price", "minute_volume", "market_breadth"], "signal": "UNKNOWN", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN"}}}
    last_date = pd.Timestamp(daily.index[-1]).date()
    complete = last_date < now_date
    if not complete:
        stages = {key: _unknown_stage("最新日 K 与当前日期相同，尚未确认收盘", ["completed_daily_kline"]) for key in ("S2", "S3", "S4")}
    elif len(daily) < 60:
        stages = {key: _unknown_stage(f"完整日 K 只有 {len(daily)} 根", ["minimum_daily_history"]) for key in ("S2", "S3", "S4")}
    else:
        stages = {}
        close = daily["close"]
        ma20 = close.rolling(20, min_periods=20).mean()
        ma60 = close.rolling(60, min_periods=60).mean()
        recent = daily.tail(20)
        higher_lows = bool(recent["low"].iloc[-1] > recent["low"].iloc[:10].min())
        higher_highs = bool(recent["high"].iloc[-1] > recent["high"].iloc[:10].max())
        ma20_improving = bool(ma20.iloc[-1] >= ma20.iloc[-6])
        close_last = float(close.iloc[-1])
        s2_ok = bool(close_last >= ma20.iloc[-1] and ma20_improving)
        stages["S2"] = {"status": "PASS" if s2_ok else "FAIL", "detail": "完整日 K 站稳 MA20 且 MA20 趋平或改善", "conditions": ["completed_daily_kline", "close_above_ma20", "ma20_not_worsening"], "unmet_conditions": [] if s2_ok else ["close_above_ma20_or_ma20_not_worsening"], "signal": "TRIGGERED" if s2_ok else "NO_SIGNAL", "risk_review": "PENDING", "buy_permission": "UNKNOWN"}
        s3_ok = bool(higher_lows and higher_highs and ma20_improving and close_last >= ma60.iloc[-1])
        stages["S3"] = {"status": "PASS" if s3_ok else "FAIL", "detail": "高低点抬升、MA20 改善且收盘站上 MA60", "conditions": ["completed_daily_kline", "higher_highs", "higher_lows", "ma20_improving", "close_above_ma60"], "unmet_conditions": [] if s3_ok else ["higher_highs_or_higher_lows_or_ma60"], "signal": "TRIGGERED" if s3_ok else "NO_SIGNAL", "risk_review": "PENDING", "buy_permission": "UNKNOWN"}
        ma60_up = bool(ma60.iloc[-1] >= ma60.iloc[-11])
        s4_core = bool(ma60_up and close_last >= ma60.iloc[-1] and higher_highs)
        stages["S4"] = {"status": "PARTIAL" if s4_core else "FAIL", "detail": "价格条件通过，但盈利与估值反证缺失", "conditions": ["completed_daily_kline", "ma60_not_worsening", "breakout_continuation", "earnings_counter_evidence", "valuation_counter_evidence"], "unmet_conditions": [] if s4_core else ["ma60_or_breakout"], "signal": "TRIGGERED" if s4_core else "NO_SIGNAL", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN"}
    if intraday.empty:
        s1a = {"status": "UNKNOWN", "detail": "分钟级数据缺失", "conditions": ["minute_price", "minute_volume", "market_breadth", "industry_volume_confirmation", "core_weight_absorption"], "unmet_conditions": ["minute_price", "minute_volume", "market_breadth", "industry_volume_confirmation", "core_weight_absorption"], "signal": "UNKNOWN", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN"}
        s1b = dict(s1a)
    else:
        last = intraday.tail(32)
        support = float(last["low"].quantile(0.25))
        pressure = float(last["high"].quantile(0.75))
        current = float(last["close"].iloc[-1])
        reclaim = current >= pressure * 0.995
        pullback = current >= support and current <= pressure * 1.01
        missing = ["market_breadth", "industry_volume_confirmation", "core_weight_absorption"]
        common = {"conditions": ["minute_price", "minute_volume", *missing], "unmet_conditions": missing, "signal": "UNKNOWN", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN", "local_price_structure": {"support": support, "pressure": pressure, "current": current}}
        s1a = {"status": "UNKNOWN", "detail": "S1-A 价格结构满足候选条件，但承接数据缺失", "price_path": "S1-A 缩量回踩支撑并形成更高低点或收复分时压力", **common}
        s1b = {"status": "UNKNOWN", "detail": "S1-B 价格结构满足候选条件，但承接数据缺失", "price_path": "S1-B 突破压力后窄幅整理或浅回踩再走强", **common}
        s1a["price_condition"] = pullback
        s1b["price_condition"] = reclaim
    return {"symbol": symbol, "rule_version": "V3.2", "stages": {"S1-A": s1a, "S1-B": s1b, **stages}, "daily_complete": complete, "latest_daily_date": str(last_date), "funding": {"S1": {"cap": 5000, "planned_amount": None, "status": "UNKNOWN"}, "S2-S4": {"planned_amount": None, "status": "UNKNOWN"}}, "mode": "shadow", "notification": "suppressed_shadow_mode"}


def evaluate(symbol: str, out_root: Path) -> dict[str, Any]:
    daily, daily_result = _daily(symbol, out_root)
    intraday, intraday_result = _intraday(symbol, out_root)
    evaluated = evaluate_daily_frame(symbol, daily, intraday)
    result = {
        "symbol": symbol, "rule_version": "V3.2", "mode": "shadow", "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PARTIAL", "stages": evaluated["stages"], "daily_complete": evaluated.get("daily_complete"), "latest_daily_date": evaluated.get("latest_daily_date"), "funding": evaluated.get("funding"),
        "data": {"daily_rows": len(daily), "daily_source": daily_result.get("envelope", {}).get("primary_source"), "daily_fetched_at": daily_result.get("envelope", {}).get("fetched_at"), "intraday_rows": len(intraday), "intraday_source": intraday_result.get("envelope", {}).get("primary_source")},
        "legacy_v32": {"status": "NOT_VERIFIED", "detail": "审计未找到可机器读取的原正式 V3.2 判断快照，当前只记录扩展规则结果"},
        "notification": "suppressed_shadow_mode",
        "limits": ["S1-S4 不生成交易指令", "S2-S4 只使用已完成日 K", "金额仅做上限状态检查，不替用户确认 S2-S4 金额", "信号触发、风险审核和买入许可分开记录", "旧 V3.2 结果没有可比快照，因此没有伪造差异"],
    }
    return result


def run_shadow(symbols: list[str] | None = None, out_root: Path | None = None) -> dict[str, Any]:
    out_root = Path(out_root or ROOT / "work" / "v1_1_shadow")
    results = [evaluate(s, out_root) for s in (symbols or CANDIDATES)]
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "mode": "shadow", "rule_version": "V3.2", "results": results}
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "shadow-report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    print(json.dumps(run_shadow(sys.argv[1].split(",") if len(sys.argv) > 1 else None), ensure_ascii=False, indent=2, default=str))
