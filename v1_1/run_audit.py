"""运行 V1.1 扩展审计并汇总本地报告。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .data_quality import fetch_endpoint, write_quality_report
from .etf_backtest import run_matrix
from .portfolio_risk import run_reference
from .s1_s4_shadow import run_shadow


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "v1_1"
WORK = ROOT / "work" / "v1_1"


def run_quality() -> dict:
    specs = [
        ("tx_quote", "sz159915", {}), ("tx_quote", "sz159819", {}),
        ("tx_quote", "sh512480", {}), ("tx_quote", "sh563360", {}),
        ("tx_quote", "sh515880", {}), ("tx_quote", "sh601899", {}),
        ("global_quote_ref", "VOO", {}), ("global_quote_ref", "QQQM", {}),
        ("global_quote_ref", "NVDA", {}), ("global_quote_ref", "GOOGL", {}),
        ("sec_filings", "NVDA", {"limit": 20}),
        ("sec_xbrl_facts", "NVDA", {"last_n": 8}),
    ]
    results = [fetch_endpoint(ep, symbol, args, WORK / "quality" / f"{ep}-{symbol}") for ep, symbol, args in specs]
    write_quality_report(OUT / "data-quality.json", results, {"scope": "V1.1 required reference securities", "source_policy": "original registry endpoints"})
    return {"results": results}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    quality = run_quality()
    backtests = run_matrix(["563360", "159915", "512480", "159819", "515880", "VOO", "QQQM"], ["buy_hold", "monthly_dca", "staged", "ma200", "valuation_percentile", "valuation_trend"], WORK / "backtests2")
    shadow = run_shadow(out_root=WORK / "shadow")
    risk = run_reference(out_root=WORK / "risk")
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PARTIAL",
        "quality": {"count": len(quality["results"]), "path": str(OUT / "data-quality.json")},
        "backtests": {"count": len(backtests["results"]), "path": str(WORK / "backtests2" / "matrix.json")},
        "shadow": {"count": len(shadow["results"]), "path": str(WORK / "shadow" / "shadow-report.json")},
        "risk": {"path": str(WORK / "risk" / "reference-risk.json"), "status": risk.get("status")},
        "limits": [
            "ETF 历史估值分位与估值+趋势策略没有真实数据端点",
            "ETF 成分权重与历史成分变化没有真实数据端点",
            "现金分红和现金收益未接入，回测为价格口径",
            "S1-S4 当前只运行 Shadow Mode，未创建通知任务",
        ],
    }
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
