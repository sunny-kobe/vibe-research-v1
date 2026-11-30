"""可审计投资决策记录的本地 JSON 结构。"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DECISION_ROOT = ROOT / "installed" / "VibeResearch-2.2.8-mac-arm64" / ".local" / "knowledge" / "decisions"
FACT_TYPES = {"FACT", "CONSENSUS", "MANAGEMENT", "ASSUMPTION", "MODEL RESULT", "INFERENCE"}


def new_record(symbol: str, thesis: str, *, review_date: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": "v1.1",
        "record_id": f"{symbol}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol,
        "thesis": thesis,
        "classification": [],
        "competitive_advantage": None,
        "normalized_earnings": None,
        "free_cash_flow": None,
        "scenarios": {"bear": None, "base": None, "bull": None},
        "reverse_valuation": None,
        "margin_of_safety": None,
        "expected_irr_3_5y": None,
        "long_return_5_10y": None,
        "comparison_to_voo_qqqm": None,
        "kill_criteria": [],
        "next_review_date": review_date or date.today().isoformat(),
        "source_refs": [],
        "status": "draft",
        "notes": [],
    }


def validate(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not record.get("symbol"):
        errors.append("缺少 symbol")
    if not record.get("thesis"):
        errors.append("缺少 thesis")
    for item in record.get("classification", []):
        if item.get("type") not in FACT_TYPES:
            errors.append(f"未知事实分类: {item.get('type')}")
        if not item.get("source_refs"):
            errors.append(f"分类项没有 source_refs: {item.get('type')}")
    if record.get("status") == "verified" and not record.get("source_refs"):
        errors.append("verified 记录必须有 source_refs")
    return errors


def save(record: dict[str, Any], root: Path | None = None) -> Path:
    errors = validate(record)
    if errors:
        raise ValueError("; ".join(errors))
    target_root = root or DECISION_ROOT
    target_root.mkdir(parents=True, exist_ok=True)
    path = target_root / f"{record['record_id']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


if __name__ == "__main__":
    symbol = sys.argv[1] if len(sys.argv) > 1 else "TEMPLATE"
    record = new_record(symbol, "请填写可证伪的投资逻辑")
    print(json.dumps(record, ensure_ascii=False, indent=2))
