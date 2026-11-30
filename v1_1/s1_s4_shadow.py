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


def evaluate(symbol: str, out_root: Path) -> dict[str, Any]:
    daily, daily_result = _daily(symbol, out_root)
    if daily.empty or len(daily) < 60:
        return {"symbol": symbol, "rule_version": "V3.2", "status": "UNKNOWN", "reason": "日 K 不足 60 根", "stages": {}}
    close = daily["close"]
    ma20 = close.rolling(20, min_periods=20).mean()
    ma60 = close.rolling(60, min_periods=60).mean()
    recent = daily.tail(20)
    higher_lows = bool(recent["low"].iloc[-1] > recent["low"].iloc[:10].min())
    higher_highs = bool(recent["high"].iloc[-1] > recent["high"].iloc[:10].max())
    ma20_improving = bool(ma20.iloc[-1] >= ma20.iloc[-6])
    close_last = float(close.iloc[-1])
    s2 = _condition(bool(close_last >= ma20.iloc[-1] and ma20_improving), "收盘站在 MA20 上方且 MA20 近 5 个交易日未走弱")
    s3 = _condition(bool(higher_lows and higher_highs and ma20.iloc[-1] >= ma20.iloc[-6] and close_last >= ma60.iloc[-1]), "高低点抬升、MA20 改善且收盘站上 MA60")
    ma60_up = bool(ma60.iloc[-1] >= ma60.iloc[-11])
    s4_core = bool(ma60_up and close_last >= ma60.iloc[-1] and higher_highs)
    s4 = _condition(s4_core, "MA60 趋平或向上、价格延续突破条件满足；盈利与估值反证尚未接入")
    s4["status"] = "PARTIAL" if s4_core else s4["status"]

    intraday, intraday_result = _intraday(symbol, out_root)
    if intraday.empty:
        s1 = {"status": "UNKNOWN", "detail": "分钟级端点没有返回数据，无法验证 S1-A / S1-B"}
    else:
        last = intraday.tail(32)
        support = float(last["low"].quantile(0.25))
        pressure = float(last["high"].quantile(0.75))
        current = float(last["close"].iloc[-1])
        reclaim = current >= pressure * 0.995
        pullback = current >= support and current <= pressure * 1.01
        s1 = {"status": "PARTIAL" if (reclaim or pullback) else "FAIL", "detail": "分钟结构已计算，但市场广度、行业与核心权重承接没有端点", "local_price_structure": {"support": support, "pressure": pressure, "current": current, "reclaim": reclaim, "pullback": pullback}, "missing": ["market_breadth", "industry_volume_confirmation", "core_weight_absorption"]}

    result = {
        "symbol": symbol, "rule_version": "V3.2", "mode": "shadow", "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PARTIAL", "stages": {"S1": s1, "S2": s2, "S3": s3, "S4": s4},
        "data": {"daily_rows": len(daily), "daily_source": daily_result.get("envelope", {}).get("primary_source"), "daily_fetched_at": daily_result.get("envelope", {}).get("fetched_at"), "intraday_rows": len(intraday), "intraday_source": intraday_result.get("envelope", {}).get("primary_source")},
        "legacy_v32": {"status": "NOT_VERIFIED", "detail": "审计未找到可机器读取的原正式 V3.2 判断快照，当前只记录扩展规则结果"},
        "notification": "suppressed_shadow_mode",
        "limits": ["S1-S4 不生成交易指令", "S2-S4 只使用已完成日 K", "S2-S4 的金额上限和跳级规则未在此模块自动执行", "旧 V3.2 结果没有可比快照，因此没有伪造差异"],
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
