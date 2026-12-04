"""Screen reviewed A-share codes against their own BaoStock PE history."""
import argparse
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re

from v1_1.data_quality import fetch_endpoint

from .accounts import amount, timestamp, unique_object
from .calendar import CN, previous_trading_day, sessions
from .issuer_cash_flow import tie_issuer_reports
from .opportunities import validate_item, write_pool
from .research_snapshot import read_snapshot
from .state import encode

CN_STOCK = re.compile(r"(?:00|30|60|68)\d{4}")
MIN_HISTORY = 252
EARNINGS_FIELDS = ("revenue_cum", "net_profit_parent_cum", "net_profit_deducted_cum")
QUARTER_ENDS = {(3, 31), (6, 30), (9, 30), (12, 31)}


def complete_session(now):
    local = now.astimezone(CN)
    day = local.date()
    periods = sessions(day)
    if periods and local.time() >= periods[-1][1]:
        return day
    return previous_trading_day(day)


def validate_history(result, symbol, now):
    envelope = result["envelope"]
    market = "SH" if symbol.startswith("6") else "SZ"
    if (envelope.get("status") != "ok" or envelope.get("symbol") != symbol
            or envelope.get("market") != market or envelope.get("primary_source") != "baostock"):
        raise ValueError("PE_SOURCE_UNAVAILABLE")
    evidence = envelope["evidence"]
    latest, = (item for item in evidence if item.get("field") == "pe_ttm_latest")
    count, = (item for item in evidence if item.get("field") == "pe_ttm_traded_history_points")
    fetched = timestamp(latest["fetched_at"])
    expected_day = complete_session(now)
    if (fetched > now or complete_session(fetched) != expected_day
            or latest["period"] != expected_day.isoformat()):
        raise ValueError("PE_EVIDENCE_NOT_CURRENT")
    if (latest["source"] != "baostock" or count["source"] != "baostock"
            or latest["symbol"] != symbol or count["symbol"] != symbol
            or latest["raw_ref"] != count["raw_ref"] or latest["unit"] != "倍"):
        raise ValueError("PE_EVIDENCE_REFERENCE_MISMATCH")
    root = Path(result["out_dir"]).resolve()
    path = (root / latest["raw_ref"]).resolve()
    if not path.is_relative_to(root / "raw") or path.suffix != ".csv":
        raise ValueError("PE_ARCHIVE_PATH_INVALID")
    raw = path.read_bytes()
    table = csv.DictReader(StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if not {"date", "code", "tradestatus", "peTTM"} <= set(table.fieldnames or ()):
        raise ValueError("PE_ARCHIVE_COLUMNS_INVALID")
    trading = []
    previous = None
    for row in table:
        day = date.fromisoformat(row["date"])
        if row["code"] != market.lower() + "." + symbol or (previous is not None and day <= previous) or day > expected_day:
            raise ValueError("PE_ARCHIVE_IDENTITY_OR_DATES_INVALID")
        previous = day
        if row["tradestatus"] == "1":
            trading.append((day, amount(row["peTTM"]) if row["peTTM"] else None))
    if not trading or trading[-1] != (expected_day, amount(latest["value"])) or len(trading) != amount(count["value"]):
        raise ValueError("PE_ARCHIVE_EVIDENCE_MISMATCH")
    current = trading[-1][1]
    positive = [value for _, value in trading[:-1] if value is not None and value > 0]
    if current is None or current <= 0 or len(positive) < MIN_HISTORY:
        raise ValueError("PE_POSITIVE_HISTORY_INSUFFICIENT")
    percentile = Decimal(100) * sum(value <= current for value in positive) / len(positive)
    return {"period": expected_day.isoformat(), "pe": current, "percentile": percentile,
            "observations": len(positive), "evidence_id": latest["id"], "source": "BaoStock",
            "raw_sha256": sha256(raw).hexdigest(), "raw_path": str(path)}


def earnings_summary(snapshot, metadata, symbol, now):
    if (metadata["symbol"] != symbol or metadata["market"] not in {"CN", "SH", "SZ"}
            or metadata["evidence_scope"] != "COMPLETE" or timestamp(metadata["captured_at"]) > now):
        raise ValueError("FINANCIAL_SNAPSHOT_UNVERIFIED")
    finished = timestamp(metadata["finished_at"])
    by_period = {}
    for row in snapshot["evidence"]["items"]:
        if row.get("field") not in EARNINGS_FIELDS or row.get("source") != "sina_abstract":
            continue
        period = date.fromisoformat(row["period"])
        fetched_at = timestamp(row["fetched_at"])
        if ((period.month, period.day) not in QUARTER_ENDS or period > finished.astimezone(CN).date()
                or period > fetched_at.astimezone(CN).date()
                or fetched_at > finished or row.get("currency") != "CNY"
                or row.get("unit") != "元" or row.get("symbol") != symbol
                or row.get("endpoint") != "akshare.stock_financial_abstract"
                or not row.get("id") or not row.get("raw_ref")):
            raise ValueError("FINANCIAL_EVIDENCE_SCOPE_MISMATCH")
        fields = by_period.setdefault(period, {})
        field = row["field"]
        if field in fields:
            raise ValueError("DUPLICATE_FINANCIAL_EVIDENCE")
        fields[field] = row
    if not by_period:
        raise ValueError("MISSING_FINANCIAL_EVIDENCE")
    latest = max(by_period)
    prior = latest.replace(year=latest.year - 1)
    current, previous = by_period[latest], by_period.get(prior, {})
    if set(current) != set(EARNINGS_FIELDS) or set(previous) != set(EARNINGS_FIELDS):
        raise ValueError("SAME_PERIOD_FINANCIALS_INCOMPLETE")
    rows = [current[field] for field in EARNINGS_FIELDS] + [previous[field] for field in EARNINGS_FIELDS]
    if len({row["raw_ref"] for row in rows}) != 1:
        raise ValueError("FINANCIAL_EVIDENCE_REFERENCE_MISMATCH")

    current_values = {field: amount(current[field]["value"]) for field in EARNINGS_FIELDS}
    previous_values = {field: amount(previous[field]["value"]) for field in EARNINGS_FIELDS}
    if min(current_values["revenue_cum"], previous_values["revenue_cum"]) <= 0:
        raise ValueError("FINANCIAL_REVENUE_MUST_BE_POSITIVE")
    growth = {
        field: (current_values[field] / previous_values[field] - 1
                if previous_values[field] > 0 else None)
        for field in EARNINGS_FIELDS
    }
    margin = current_values["net_profit_deducted_cum"] / current_values["revenue_cum"]
    prior_margin = previous_values["net_profit_deducted_cum"] / previous_values["revenue_cum"]
    return {"period": latest.isoformat(), "prior_period": prior.isoformat(), "growth": growth,
            "deducted_margin_change": margin - prior_margin,
            "earnings": (current_values, previous_values),
            "source_ref": f"新浪财务摘要 SHA-256 {metadata['sha256']} 证据 " + ", ".join(row["id"] for row in rows)}


def screen_symbol(symbol, threshold, evidence_root, *, financial_snapshot=None, issuer_report=None):
    if not CN_STOCK.fullmatch(symbol):
        raise ValueError("ONLY_CN_MAINLAND_STOCKS_SUPPORTED")
    result = fetch_endpoint("fetch_pe_history", symbol, out_root=evidence_root / symbol)
    now = datetime.now(timezone.utc)
    item = {"symbol": symbol, "discovered_at": now.isoformat(), "priority": 3, "source_refs": [],
            "classification": "INSUFFICIENT_DATA"}
    try:
        signal = validate_history(result, symbol, now)
    except (OSError, TypeError, ValueError, KeyError, csv.Error):
        envelope_path = Path(result["out_dir"]) / "fetch" / "fetch_pe_history.json"
        if envelope_path.is_file():
            item["source_refs"] = [f"取数回执 SHA-256 {sha256(envelope_path.read_bytes()).hexdigest()} {envelope_path}"]
        item.update(basis="历史市盈率、原始文件或最新已收盘交易日待核验。",
                    next_task="检查原始取数记录后重新筛选。")
    else:
        eligible = signal["percentile"] <= threshold
        item.update(
            classification="WATCH" if eligible else "VALUATION_NOT_MET", priority=2 if eligible else 3,
            basis=f"{signal['period']} PE TTM {signal['pe']} 倍，近 {signal['observations']} 个有效历史观测中的分位为 "
                  f"{signal['percentile']:.2f}%，筛选上限为 {threshold}%。",
            thesis="当前估值与该公司的自身历史可比较。",
            counterevidence="单次收益、高周期利润或结构性盈利变化可能使历史市盈率失去可比性。",
            next_task="用发行人披露复核扣非利润、现金流和盈利持续性。",
            entry_condition="市盈率分位达到设定区间后，复核财报与估值口径。",
            exit_condition="若正常化盈利显著低于已报告利润，复核估值假设。",
            source_refs=[f"{signal['source']} {signal['evidence_id']} SHA-256 {signal['raw_sha256']} {signal['raw_path']}"],
        )
    if financial_snapshot is not None:
        try:
            finances = earnings_summary(*financial_snapshot, symbol, now)
        except (ValueError, KeyError, TypeError, AttributeError):
            item["basis"] += " 同期财务证据待核验。"
            if issuer_report is not None:
                item["basis"] += " 发行人季报待核验。"
        else:
            growth = finances["growth"]
            labels = ("营收", "归母净利润", "扣非净利润")
            observations = [
                f"{label} {growth[field]:+.2%}" if growth[field] is not None else f"{label} 同期基数非正"
                for field, label in zip(EARNINGS_FIELDS, labels, strict=True)
            ]
            points = finances["deducted_margin_change"] * 100
            item["basis"] += (f" 新浪财务摘要累计口径 {finances['period']} 对 {finances['prior_period']}，"
                              + "、".join(observations) + f"，扣非净利率变化 {points:+.2f} 个百分点。")
            item["source_refs"].append(finances["source_ref"])
            if issuer_report is not None:
                try:
                    cash_flow = tie_issuer_reports(issuer_report, symbol,
                                                   (finances["period"], finances["prior_period"]),
                                                   finances["earnings"], now.astimezone(CN).date())
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    item["basis"] += " 发行人季报待核验。"
                else:
                    change = cash_flow["growth"]
                    growth_text = f"，同比 {change:+.2%}" if change is not None else "，同期基数非正"
                    item["basis"] += (
                        f" 两期发行人季报的营收、归母和扣非均与摘要一致。"
                        f"经营现金流净额由 {cash_flow['previous'] / 100_000_000:,.2f} 亿元"
                        f"变为 {cash_flow['current'] / 100_000_000:,.2f} 亿元{growth_text}。"
                    )
                    if "cash_after_capex" in cash_flow:
                        after_capex = cash_flow["cash_after_capex"]
                        if after_capex is None:
                            item["basis"] += " 两期资本开支证据待核验。"
                        else:
                            change = after_capex["growth"]
                            growth_text = f"，同比 {change:+.2%}" if change is not None else "，同期基数非正"
                            item["basis"] += (
                                " 资本开支为购建固定资产、无形资产和其他长期资产支付的现金，"
                                f"由 {after_capex['previous_capex'] / 100_000_000:,.2f} 亿元"
                                f"变为 {after_capex['current_capex'] / 100_000_000:,.2f} 亿元。"
                                f"经营现金流净额减该项支出由 {after_capex['previous'] / 100_000_000:,.2f} 亿元"
                                f"变为 {after_capex['current'] / 100_000_000:,.2f} 亿元{growth_text}。"
                            )
                    item["source_refs"].extend(cash_flow["sources"])
    return validate_item(item, now)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("symbols", nargs="+")
    parser.add_argument("--max-percentile", required=True)
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--financial-snapshot", action="append", type=Path, default=[])
    parser.add_argument("--issuer-report", action="append", type=Path, default=[])
    args = parser.parse_args()
    try:
        threshold = amount(args.max_percentile)
        if not 0 <= threshold <= 100 or len(set(args.symbols)) != len(args.symbols):
            raise ValueError("INVALID_SCREEN_PARAMETERS")
        if args.output.exists():
            raise FileExistsError()
        if any(not CN_STOCK.fullmatch(symbol) for symbol in args.symbols):
            raise ValueError("ONLY_CN_MAINLAND_STOCKS_SUPPORTED")
        snapshots = {}
        for path in args.financial_snapshot:
            snapshot, metadata = read_snapshot(path)
            symbol = metadata["symbol"]
            if symbol not in args.symbols or symbol in snapshots:
                raise ValueError("FINANCIAL_SNAPSHOT_SCOPE_MISMATCH")
            snapshots[symbol] = snapshot, metadata
        reports = {}
        for path in args.issuer_report:
            data = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
            symbol = data["symbol"]
            if symbol not in snapshots or symbol in reports:
                raise ValueError("ISSUER_REPORT_SCOPE_MISMATCH")
            reports[symbol] = path
        items = [screen_symbol(symbol, threshold, args.evidence_root,
                               financial_snapshot=snapshots.get(symbol), issuer_report=reports.get(symbol))
                 for symbol in args.symbols]
        write_pool(args.output, items)
        print(encode({"items": [{"symbol": row["symbol"], "classification": row["classification"]}
                               for row in items]}))
    except FileExistsError:
        parser.exit(1, "opportunity file already exists\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        parser.exit(1, "could not run valuation screen\n")


if __name__ == "__main__":
    main()
