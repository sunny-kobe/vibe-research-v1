"""参考组合风险穿透报告。

复用原版 risk_xray 的集中度、相关性、风险贡献、波动和回撤计算。
ETF 底层成分端点缺失时只输出直接持仓风险，并明确穿透缺口。
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from v1_2.calendar import CN, sessions
from v1_2.cash_distributions import parse_distributions
from v1_2.exposure import REFERENCE as DISCLOSURE_REFERENCE, disclosure_report, normalize_weights

from .etf_backtest import MemoryLoader

ROOT = Path(__file__).resolve().parents[1]
from .runtime import PRODUCT_ROOT

sys.path.insert(0, str(PRODUCT_ROOT))
from backtest.risk_xray import compute_risk_xray  # noqa: E402


REFERENCE = {symbol: float(weight) for symbol, weight in DISCLOSURE_REFERENCE.items()}


CORE_REFERENCE = {"563360.SH": 0.40, "159915.SZ": 0.40, "520500.SH": 0.20}


def reviewed_actions(path, start, end):
    raw = path.read_bytes()
    manifest = json.loads(raw)
    if (type(manifest.get("version")) is not int or manifest["version"] != 1
            or not date.fromisoformat(manifest["start"]) <= start <= end <= date.fromisoformat(manifest["end"])
            or set(manifest["funds"]) != set(CORE_REFERENCE)):
        raise ValueError("CORE_RISK_ACTION_COVERAGE_UNVERIFIED")
    funds = {}
    for symbol, row in manifest["funds"].items():
        if (row.get("cash_and_units_reviewed") is not True or row.get("no_unit_changes") is not True
                or not isinstance(row.get("sources"), list)
                or not row["sources"] or any(not isinstance(ref, str) or not ref.strip() for ref in row["sources"])):
            raise ValueError("CORE_RISK_ACTION_COVERAGE_UNVERIFIED")
        funds[symbol] = parse_distributions(json.dumps({
            "version": 1, "symbol": symbol, "currency": "CNY", "events": row["events"],
        }), symbol)
    return funds, sha256(raw).hexdigest()


def total_return_series(close, events):
    cash = pd.Series(0.0, index=close.index)
    dates = {stamp.date(): stamp for stamp in close.index}
    seen = set()
    for event in events:
        if event.ex_date in seen:
            raise ValueError("DUPLICATE_CASH_DISTRIBUTION")
        seen.add(event.ex_date)
        if close.index[0].date() < event.ex_date <= close.index[-1].date():
            if event.ex_date not in dates:
                raise ValueError("DISTRIBUTION_EX_BAR_MISSING")
            cash.loc[dates[event.ex_date]] = event.cash_per_share
    ratios = (close + cash) / close.shift(1)
    ratios.iloc[0] = 1.0
    return ratios.cumprod()


def run_core_reference(start, end, out_root, *, loader=None, now=None, actions=None):
    """Compute risk for a fixed-weight CNY ETF example on verified shared sessions."""
    today = (now or datetime.now(timezone.utc)).astimezone(CN).date()
    if start > end or end >= today:
        raise ValueError("CORE_RISK_REQUIRES_COMPLETED_HISTORICAL_DATES")
    expected = pd.DatetimeIndex([stamp for stamp in pd.date_range(start, end)
                                if sessions(stamp.date())])
    if len(expected) < 30:
        raise ValueError("CORE_RISK_REQUIRES_30_SESSIONS")
    distributions, action_hash = reviewed_actions(actions, start, end) if actions is not None else (None, None)
    loader = loader or MemoryLoader(out_root / "data", {"start": str(start), "end": str(end)})
    closes = {}
    provenance = {}
    for symbol in CORE_REFERENCE:
        frame = loader._load(symbol).loc[str(start):str(end)]
        history = frame["close" if distributions is not None else "technical_close"]
        if not history.index.equals(expected) or not history.between(0, float("inf"), inclusive="neither").all():
            raise ValueError(f"CORE_RISK_INCOMPLETE_SESSION_COVERAGE:{symbol}")
        metadata = loader.metadata[symbol]
        if distributions is not None:
            closes[symbol] = total_return_series(history, distributions[symbol])
            provenance[symbol] = {
                **metadata, "price_basis": "UNADJUSTED_CLOSE_AND_REVIEWED_CASH_ACTIONS",
                "cash_events": sum(start < event.ex_date <= end for event in distributions[symbol]),
            }
            continue
        closes[symbol] = history
        source_dir = loader.out_dir / symbol.replace(".", "_") / "qfq"
        refs = {Path(ref).name for ref in metadata["raw_refs"]}
        documents = [path for path in source_dir.glob("*/raw/*")
                     if path.name in refs and path.name.startswith("tencent_")]
        if len(documents) != 1:
            raise ValueError(f"CORE_RISK_PRICE_BASIS_UNVERIFIED:{symbol}")
        source = documents[0].read_bytes()
        provider_symbol = MemoryLoader._cn_symbol(symbol)
        series = json.loads(source)["data"][provider_symbol]
        if series.get("qfqday"):
            basis = "TENCENT_QFQ_DAY"
        elif series.get("day") and history.eq(frame["close"]).all():
            basis = "TENCENT_DAY_FALLBACK"
        else:
            raise ValueError(f"CORE_RISK_PRICE_BASIS_UNVERIFIED:{symbol}")
        provenance[symbol] = {**metadata, "price_basis": basis, "raw_response_sha256": sha256(source).hexdigest()}

    result = {
        "status": "PASS", "portfolio_kind": "FIXED_WEIGHT_REFERENCE", "currency": "CNY",
        "price_basis": "TENCENT_ETF_PRICE_RETURNS_WITH_PER_SYMBOL_ADJUSTMENT",
        "risk_xray": compute_risk_xray(pd.DataFrame(closes), CORE_REFERENCE),
        "provenance": provenance,
    }
    if distributions is not None:
        result["price_basis"] = "UNADJUSTED_CLOSE_DIVIDENDS_REINVESTED_AT_EX_CLOSE"
        result["reviewed_actions_sha256"] = action_hash
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "core-reference-risk.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", action="store_true", help="analyze the CNY core ETF example")
    parser.add_argument("--reviewed-actions", type=Path, help="cash distribution review for the core ETF window")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--out", type=Path, default=ROOT / "work" / "v1_1_risk")
    args = parser.parse_args()
    if args.core:
        if args.start is None or args.end is None:
            parser.error("--core requires --start and --end")
        result = run_core_reference(args.start, args.end, args.out, actions=args.reviewed_actions)
    else:
        result = run_reference(out_root=args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
