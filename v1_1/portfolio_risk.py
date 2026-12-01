"""参考组合风险穿透报告。

复用原版 risk_xray 的集中度、相关性、风险贡献、波动和回撤计算。
ETF 底层成分端点缺失时只输出直接持仓风险，并明确穿透缺口。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from v1_2.calendar import CN
from v1_2.exposure import REFERENCE as DISCLOSURE_REFERENCE, disclosure_report, normalize_weights

from .etf_backtest import MemoryLoader

ROOT = Path(__file__).resolve().parents[1]
from .runtime import PRODUCT_ROOT

sys.path.insert(0, str(PRODUCT_ROOT))
from backtest.risk_xray import compute_risk_xray  # noqa: E402


REFERENCE = {symbol: float(weight) for symbol, weight in DISCLOSURE_REFERENCE.items()}


def aggregate_risk_status(direct: str, lookthrough: str, overlap: str, currency: str) -> str:
    statuses = {direct, lookthrough, overlap, currency}
    if "FAIL" in statuses:
        return "FAIL"
    if statuses - {"PASS"}:
        return "PARTIAL"
    return "PASS"


def run_reference(weights: dict[str, float] | None = None, out_root: Path | None = None) -> dict:
    weights = weights or REFERENCE
    out_root = Path(out_root or ROOT / "work" / "v1_1_risk")
    loader = MemoryLoader(out_root / "data")
    closes: dict[str, pd.Series] = {}
    gaps: list[str] = []
    for symbol in weights:
        try:
            df = loader._load(symbol)
            closes[symbol] = df["close"].rename(symbol)
        except Exception as exc:
            gaps.append(f"{symbol}: {type(exc).__name__}: {exc}")
    panel = pd.concat(closes.values(), axis=1).sort_index() if closes else pd.DataFrame()
    if panel.empty:
        result = {"status": "FAIL", "gaps": gaps or ["没有任何可用价格序列"]}
    else:
        usable = {k: v for k, v in weights.items() if k in panel.columns}
        xray = compute_risk_xray(panel, usable, min_history=30)
        direct_status = "PASS" if not gaps else "PARTIAL"
        archive = os.getenv("VIBE_FUND_DISCLOSURES")
        portfolio_exposure = disclosure_report(normalize_weights(weights), datetime.now(CN).date(), Path(archive) if archive else None)
        lookthrough_status = portfolio_exposure["status"] if portfolio_exposure["identified_equity_weight"] else "NOT_VERIFIED"
        overlap_status = ("PARTIAL" if any(row["status"] == "DISCLOSED_MINIMUM" for row in portfolio_exposure["overlap"])
                          else "NOT_VERIFIED")
        currency_status = "PARTIAL"
        result = {
            "status": aggregate_risk_status(direct_status, lookthrough_status, overlap_status, currency_status),
            "direct_risk_status": direct_status,
            "reference_portfolio": "计划参考组合，非用户实际持仓",
            "weights": usable,
            "risk_xray": xray,
            "gaps": gaps,
            "lookthrough": {"status": lookthrough_status, "disclosures": portfolio_exposure},
            "etf_overlap": {"status": overlap_status, "pairs": portfolio_exposure["overlap"]},
            "currency": {"status": currency_status, "detail": "所有美股标的以 USD 价格序列计算，未接入多账户和汇率账本"},
            "provenance": {k: vars(v) for k, v in loader.provenance.items()},
            "limitations": ["参考组合", "穿透按已公开披露日期和可识别发行人计算", "Yahoo OHLC 不含现金分红总回报"],
        }
    result["generated_at"] = datetime.now(timezone.utc).isoformat()
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "reference-risk.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    print(json.dumps(run_reference(), ensure_ascii=False, indent=2, default=str))
