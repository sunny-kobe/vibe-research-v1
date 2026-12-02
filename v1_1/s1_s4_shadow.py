"""V3.5 目标的收盘研究诊断，V1.2 Worker 负责实时 S1。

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
from v1_2.calendar import CN, completed_daily
from v1_2.daily_trend import evaluate_daily_trend
from v1_2.market import Bar, quote_quality, tencent_quotes
from v1_2.strategy import load_config


ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_config()
CANDIDATES = list(CONFIG["universe"])


def _daily(symbol: str, out_root: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    r = fetch_endpoint("tx_kline", symbol, {"period": "day", "count": 640, "adjust": ""}, out_root / symbol / "daily")
    rows = read_raw_rows(r)
    df = pd.DataFrame(rows)
    if df.empty:
        return df, r
    df["date"] = pd.to_datetime(df["date"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["close"]).sort_values("date").set_index("date"), r


def _intraday(symbol: str, out_root: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    r = fetch_endpoint("tx_kline", symbol, {"period": "m5", "count": 240}, out_root / symbol / "intraday")
    rows = read_raw_rows(r)
    df = pd.DataFrame(rows)
    if df.empty:
        return df, r
    field = "datetime" if "datetime" in df else "date"
    if field not in df:
        return pd.DataFrame(), r
    df["date"] = pd.to_datetime(df[field].astype(str), format="mixed", errors="coerce")
    compact = df[field].astype(str).str.fullmatch(r"\d{12}")
    df.loc[compact, "date"] = pd.to_datetime(df.loc[compact, field], format="%Y%m%d%H%M", errors="coerce")
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["date", "close"]).sort_values("date").set_index("date"), r


def _unknown_stage(detail: str, missing: list[str] | None = None) -> dict[str, Any]:
    return {"status": "UNKNOWN", "detail": detail, "conditions": [], "unmet_conditions": missing or [], "signal": "UNKNOWN", "risk_review": "UNKNOWN", "buy_permission": "UNKNOWN"}


def evaluate_daily_frame(symbol: str, daily: pd.DataFrame, intraday: pd.DataFrame, *,
                         as_of: pd.Timestamp | None = None, close_confirmed=False) -> dict[str, Any]:
    now = as_of if as_of is not None else pd.Timestamp.now(tz=CN)
    if now.tzinfo is None:
        now = now.tz_localize(CN)
    complete_columns = {"open", "high", "low", "close", "volume"} <= set(daily.columns)
    bars = [
        Bar(stamp.to_pydatetime() if stamp.tzinfo else stamp.tz_localize(CN).to_pydatetime(),
            float(row["open"]), float(row["close"]), float(row["high"]), float(row["low"]), float(row["volume"]))
        for stamp, row in daily.iterrows()
    ] if complete_columns else []
    required = CONFIG["universe"].get(symbol, {}).get("peers", [])
    diagnostics = evaluate_daily_trend(bars, {}, required, now.to_pydatetime(), closing_verified=close_confirmed)
    stages = diagnostics["stages"]
    for stage in stages.values():
        stage["detail"] = "收盘价格与同日参与度诊断"
        stage["conditions"] = list(stage["checks"])
        stage["unmet_conditions"] = stage["missing"]
        stage["signal"] = stage["status"]
        stage["risk_review"] = "UNKNOWN"
    s1 = {key: _unknown_stage("实时 S1 由 V1.2 Worker 处理", ["live_monitor"])
          for key in ("S1-A", "S1-B")}
    daily_complete = diagnostics["latest_completed_close"] is not None
    if not complete_columns and not daily.empty:
        stamp = daily.index.max()
        daily_complete = completed_daily(stamp.date(), now.to_pydatetime(), close_confirmed)
    return {"symbol": symbol, "rule_version": CONFIG["rule_version"], "stages": {**s1, **stages},
            "daily_complete": daily_complete,
            "latest_daily_date": diagnostics["session_date"], "daily_metrics": diagnostics["metrics"],
            "funding": {"S1": {"cap": CONFIG["stage_caps_cny"]["S1"], "status": "UNKNOWN"}},
            "mode": "shadow", "notification": "suppressed_shadow_mode"}


def evaluate(symbol: str, out_root: Path) -> dict[str, Any]:
    daily, daily_result = _daily(symbol, out_root)
    intraday, intraday_result = _intraday(symbol, out_root)
    confirmed = False
    now = datetime.now(timezone.utc)
    today = now.astimezone(CN).date()
    if not daily.empty and daily.index[-1].date() == today:
        key = CONFIG["universe"][symbol]["exchange"] + symbol
        try:
            snapshots, raw = tencent_quotes([key])
            quote = snapshots[key]
            confirmed = (quote_quality(quote, key, datetime.now(timezone.utc), 90, "close")["status"] == "PASS"
                         and abs(quote.price - daily.iloc[-1]["close"]) < 0.0005)
            (out_root / symbol / "closing-quote.txt").write_text(raw, encoding="utf-8")
        except (OSError, TypeError, KeyError, ValueError, AttributeError):
            pass
    evaluated = evaluate_daily_frame(symbol, daily, intraday, close_confirmed=confirmed)
    result = {
        "symbol": symbol, "rule_version": CONFIG["rule_version"], "mode": "shadow", "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PARTIAL", "stages": evaluated["stages"], "daily_complete": evaluated.get("daily_complete"), "latest_daily_date": evaluated.get("latest_daily_date"), "funding": evaluated.get("funding"),
        "data": {"daily_rows": len(daily), "daily_source": daily_result.get("envelope", {}).get("primary_source"), "daily_fetched_at": daily_result.get("envelope", {}).get("fetched_at"), "intraday_rows": len(intraday), "intraday_source": intraday_result.get("envelope", {}).get("primary_source")},
        "formal_rules": {"status": CONFIG["formal_rule_status"]},
        "notification": "suppressed_shadow_mode",
        "limits": ["S1-S4 不生成交易指令", "S2-S4 只使用已完成日 K", "金额仅做上限状态检查，不替用户确认 S2-S4 金额", "信号触发、风险审核和买入许可分开记录", "S2–S4 诊断阈值仍待正式验收，历史审计缺少同日参与度输入"],
    }
    return result


def run_shadow(symbols: list[str] | None = None, out_root: Path | None = None) -> dict[str, Any]:
    out_root = Path(out_root or ROOT / "work" / "v1_1_shadow")
    results = [evaluate(s, out_root) for s in (symbols or CANDIDATES)]
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "mode": "shadow", "rule_version": CONFIG["rule_version"], "results": results}
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "shadow-report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    print(json.dumps(run_shadow(sys.argv[1].split(",") if len(sys.argv) > 1 else None), ensure_ascii=False, indent=2, default=str))
