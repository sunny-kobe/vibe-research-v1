"""运行 V1.1 扩展审计并汇总本地报告。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .data_quality import fetch_endpoint, write_quality_report
from .etf_backtest import run_matrix
from .portfolio_risk import run_reference
from .s1_s4_shadow import run_shadow


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "v1_1"
WORK = ROOT / "work" / "v1_1"


def run_quality(run_root: Path) -> dict:
    specs = [
        ("tx_quote", "sz159915", {}), ("tx_quote", "sz159819", {}),
        ("tx_quote", "sh512480", {}), ("tx_quote", "sh563360", {}),
        ("tx_quote", "sh515880", {}), ("tx_quote", "sh601899", {}),
        ("fetch_trade_calendar", "601899", {}), ("fetch_pe_history", "601899", {}),
        ("global_quote_ref", "VOO", {}), ("global_quote_ref", "QQQM", {}),
        ("global_quote_ref", "NVDA", {}), ("global_quote_ref", "GOOGL", {}),
        ("sec_filings", "NVDA", {"limit": 20}),
        ("sec_xbrl_facts", "NVDA", {"last_n": 8}),
    ]
    results = [fetch_endpoint(ep, symbol, args, run_root / "quality" / f"{ep}-{symbol}") for ep, symbol, args in specs]
    path = run_root / "data-quality.json"
    write_quality_report(path, results, {"scope": "V1.1.1 required reference securities", "source_policy": "original registry endpoints"})
    return {"results": results, "path": path}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    run_root = OUT / "runs" / run_id
    run_root.mkdir(parents=True, exist_ok=True)
    quality = run_quality(run_root)
    backtests = run_matrix(["563360", "159915", "512480", "159819", "515880", "VOO", "QQQM"], ["buy_hold", "monthly_dca", "staged", "prefunded", "ma200", "valuation_percentile", "valuation_trend"], run_root / "backtests")
    shadow = run_shadow(out_root=run_root / "shadow")
    risk = run_reference(out_root=run_root / "risk")
    rel = lambda p: str(Path(p).relative_to(OUT))
    summary = {
        "run_id": run_id,
        "report_version": "1.2",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PARTIAL",
        "data_query_time": max((str(r.get("envelope", {}).get("fetched_at", "")) for r in quality["results"]), default=None),
        "quality": {"count": len(quality["results"]), "path": rel(quality["path"])},
        "backtests": {"count": len(backtests["results"]), "path": rel(run_root / "backtests" / "matrix.json")},
        "shadow": {"count": len(shadow["results"]), "path": rel(run_root / "shadow" / "shadow-report.json")},
        "risk": {"path": rel(run_root / "risk" / "reference-risk.json"), "status": risk.get("status")},
        "limits": [
            "ETF 历史估值分位与估值+趋势策略没有真实数据端点",
            "ETF 穿透依赖已接入的公开申报，历史持仓演变与完整行业敞口仍待核验",
            "现金分红和现金收益未接入，回测为价格口径",
            "实时 S1 由独立 V1.2 Worker 负责，收盘价格诊断为 NOT_VERIFIED",
        ],
    }
    summary_path = run_root / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pointer = OUT / f".latest-{run_id}.json"
    pointer.write_text(json.dumps({"run_id": run_id, "report_version": summary["report_version"],
                                  "summary_path": rel(summary_path), "generated_at": summary["generated_at"]},
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pointer.replace(OUT / "latest.json")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
