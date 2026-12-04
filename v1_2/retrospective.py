"""Reconcile explicitly linked fills to a private decision and marked account history."""
import argparse
from csv import Error as CashJournalCsvError
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from v1_1.runtime import PRODUCT_ROOT
from .accounts import AccountEvidenceError, amount, read_checkpoint, timestamp, unique_object
from .calendar import CN
from .decision import read_verified_revision
from .performance import load_reconciled_journal
from .portfolio import position_code
from .state import encode
from .strategy import DEFAULT_CONFIG, load_config


def text(value):
    return isinstance(value, str) and bool(value.strip())


def input_digest(document):
    body = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return sha256(body.encode()).hexdigest()


def checkpoint(path, window, now, symbol=None):
    entry = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    at, scope, values, evidence = read_checkpoint(entry, path.parent, window, now, proposed_symbol=symbol)
    raw_view = (path.parent / entry["holdings_view"]).read_bytes()
    if sha256(raw_view).hexdigest() != evidence["holdings_sha256"]:
        raise ValueError("HOLDINGS_VIEW_CHANGED_DURING_REVIEW")
    trades = {}
    for row in json.loads(raw_view, object_pairs_hook=unique_object)["trades"]:
        ident = row["id"]
        if not text(ident) or ident in trades:
            raise ValueError("UPSTREAM_TRADE_ID_INVALID")
        trades[ident] = row
    return at, scope, values, evidence | {"checkpoint_at": at.isoformat()}, trades


def linked_trade_owners(archive, current_decision_id):
    """Return trade IDs already attributed to a different decision chain."""
    if archive is None:
        return {}
    root = Path(archive)
    if not root.is_dir():
        raise ValueError("DECISION_ARCHIVE_UNAVAILABLE")
    owners = {}
    for path in sorted(root.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("INVALID_DECISION_ARCHIVE_PATH")
        try:
            record = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
            decision_id = record["decision_id"]
            report = record.get("retrospective", {}).get("report", {})
            execution = report.get("execution", {})
            fills = [*execution.get("fills", []), *execution.get("exits", [])]
            if decision_id == current_decision_id:
                continue
            for fill in fills:
                trade_id = fill["trade_id"]
                if not text(trade_id):
                    raise ValueError("INVALID_RECORDED_TRADE_ID")
                prior = owners.get(trade_id)
                if prior is not None and prior != decision_id:
                    raise ValueError("TRADE_ID_HAS_MULTIPLE_DECISION_OWNERS")
                owners[trade_id] = decision_id
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            if str(exc) in {"INVALID_RECORDED_TRADE_ID", "TRADE_ID_HAS_MULTIPLE_DECISION_OWNERS"}:
                raise
            raise ValueError("INVALID_DECISION_ARCHIVE") from exc
    return owners


def link_fills(spec, candidates, after, through, *, sell=False):
    if (type(spec.get("version")) is not int or spec["version"] != 1
            or spec.get("status") not in {"PENDING", "CONFIRMED", "CONFIRMED_NO_FILL"}
            or not isinstance(spec.get("fills"), list)):
        raise ValueError("INVALID_EXECUTION_EVIDENCE")
    refs = spec.get("source_refs", [])
    confirmed = spec["status"] != "PENDING"
    if confirmed and (not isinstance(refs, list) or not refs or not all(map(text, refs))):
        raise ValueError("EXECUTION_STATEMENT_REFERENCE_REQUIRED")
    if bool(spec["fills"]) != (spec["status"] == "CONFIRMED"):
        raise ValueError("EXECUTION_STATUS_DOES_NOT_MATCH_FILLS")

    linked = {}
    for item in spec["fills"]:
        ident = item["trade_id"]
        if ident in linked:
            raise ValueError("DUPLICATE_EXECUTION_ID")
        if ident not in candidates:
            raise ValueError("EXECUTION_ID_NOT_IN_CONFIRMED_LEDGER")
        fill = candidates[ident]
        if not text(item.get("source_ref")):
            raise ValueError("EXECUTION_STATEMENT_REFERENCE_REQUIRED")
        at = timestamp(item["executed_at"])
        if not after < at <= through or fill["date"] != at.astimezone(CN).date().isoformat():
            raise ValueError("EXECUTION_TIME_MISMATCH")
        units, price = amount(fill["shares"]), amount(fill["price"])
        fee = amount(fill["fee"]) if fill["fee"] is not None else None
        if units <= 0 or price <= 0 or (fee is not None and fee < 0):
            raise ValueError("EXECUTION_NUMBERS_INVALID")
        linked[ident] = {"trade_id": ident, "executed_at": at.isoformat(), "units": units,
                         "price_cny": price, "fee_cny": fee, "source_ref": item["source_ref"]}
        if sell:
            if fee is not None and fee > units * price:
                raise ValueError("SALE_FEE_EXCEEDS_GROSS_PROCEEDS")
            linked[ident]["net_proceeds_cny"] = units * price - fee if fee is not None else None
        else:
            linked[ident]["debit_cny"] = units * price + fee if fee is not None else None
    return sorted(linked.values(), key=lambda fill: (fill["executed_at"], fill["trade_id"]))


def compare_benchmark(baseline, fills, close, pnl):
    if baseline is None:
        return {"status": "UNKNOWN", "reason": "BENCHMARK_EVIDENCE_REQUIRED"}
    try:
        if (baseline.get("confirmed") is not True or type(baseline.get("version")) is not int
                or baseline["version"] != 1 or baseline.get("basis") != "TOTAL_RETURN_CNY"):
            raise ValueError("benchmark basis not confirmed")
        weights = {key: amount(value) for key, value in baseline["weights"].items()}
        if set(weights) != {"VOO", "QQQM"} or sum(weights.values()) != 1 or not (
                Decimal(".6") <= weights["VOO"] <= Decimal(".8")):
            raise ValueError("benchmark outside mandate")
        quotes = {}
        for row in baseline["observations"]:
            at = timestamp(row["at"])
            if at in quotes or not text(row.get("source_ref")) or at > close:
                raise ValueError("invalid benchmark observation")
            levels = {key: amount(row[key]) for key in weights}
            if min(levels.values()) <= 0:
                raise ValueError("invalid benchmark levels")
            quotes[at] = (levels, row["source_ref"])
        ending, end_source = quotes[close]
        final_value = Decimal(0)
        used_sources = {end_source}
        for fill in fills:
            start, source = quotes[timestamp(fill["executed_at"])]
            final_value += fill["debit_cny"] * sum(weights[key] * ending[key] / start[key] for key in weights)
            used_sources.add(source)
        cost = sum(fill["debit_cny"] for fill in fills)
        benchmark_pnl = final_value - cost
        return {"status": "MODELED", "basis": "SAME_CNY_DEBIT_AT_EACH_FILL_TOTAL_RETURN",
                "weights": weights, "pnl_cny": benchmark_pnl, "return": benchmark_pnl / cost,
                "actual_minus_benchmark_cny": pnl - benchmark_pnl, "source_refs": sorted(used_sources)}
    except (AttributeError, KeyError, TypeError, ValueError, DecimalException):
        return {"status": "UNKNOWN", "reason": "BENCHMARK_OBSERVATIONS_OR_BASIS_UNVERIFIED"}


def exit_attribution(fills, exits, trades, opening, ending, account, symbol, debit):
    if opening["positions_by_account"].get((account, symbol), 0):
        return {"status": "UNKNOWN", "reason": "PREEXISTING_POSITION_REQUIRES_LOT_RECONCILIATION"}
    if {row["trade_id"] for row in (*fills, *exits)} != trades.keys():
        return {"status": "UNKNOWN", "reason": "UNLINKED_TRADE_OR_CORPORATE_ACTION"}
    if any(row["fee_cny"] is None for row in exits):
        return {"status": "UNKNOWN", "reason": "EXIT_FEE_EVIDENCE_REQUIRED"}
    buys = defaultdict(Decimal)
    for row in fills:
        buys[timestamp(row["executed_at"])] += row["units"]
    sales = defaultdict(Decimal)
    for row in exits:
        sales[timestamp(row["executed_at"])] += row["units"]
    if buys.keys() & sales.keys():
        return {"status": "UNKNOWN", "reason": "EXIT_EXECUTION_ORDER_UNVERIFIED"}
    remaining = Decimal(0)
    for at in sorted(buys.keys() | sales.keys()):
        remaining += buys.get(at, 0) - sales.get(at, 0)
        if remaining < 0:
            return {"status": "UNKNOWN", "reason": "SALE_PRECEDES_AVAILABLE_LOTS"}
    if remaining != ending["positions_by_account"].get((account, symbol), 0):
        return {"status": "UNKNOWN", "reason": "EXIT_QUANTITY_UNRECONCILED"}

    net = sum(row["net_proceeds_cny"] for row in exits)
    fees = sum(row["fee_cny"] for row in (*fills, *exits))
    marked = Decimal(0)
    mark_details = {}
    if remaining:
        mark = ending["marks_cny"].get(symbol)
        evidence = ending["mark_evidence"].get(symbol)
        latest_fill = max(timestamp(row["executed_at"]) for row in (*fills, *exits))
        if mark is None or not evidence or timestamp(evidence["as_of"]) < latest_fill:
            return {"status": "UNKNOWN", "reason": "CLOSING_MARK_MISSING_OR_PREDATES_EXECUTION"}
        marked = remaining * mark
        mark_details = {"closing_mark_cny": mark, "mark_evidence": evidence}
    pnl = net + marked - debit
    return {"status": "PARTIALLY_EXITED" if remaining else "REALIZED",
            "scope": "LINKED_BUY_AND_SELL_EXECUTION_CNY", "pnl_cny": pnl, "return": pnl / debit,
            "net_exit_proceeds_cny": net, "remaining_units": remaining, "remaining_value_cny": marked,
            "fees_cny": fees, "fundamental_or_valuation_attribution": "UNKNOWN"} | mark_details


def account_sale_costs(method, fills, ledger, account, symbol):
    if method not in {"fifo", "average"}:
        raise ValueError("INVALID_SALE_COST_METHOD")
    trades = [dict(row) for row in ledger.values() if row["account"] == account and row["symbol"] == symbol]
    numeric = {
        "opening": ("shares", "price"), "buy": ("shares", "price", "fee"), "sell": ("shares", "price", "fee"),
        "split": ("ratio",), "dividend": ("amount",),
    }
    try:
        for row in trades:
            for field in numeric[row["type"]]:
                if row.get(field) is None:
                    raise ValueError("SALE_COST_HISTORY_INCOMPLETE")
                row[field] = float(amount(row[field]))
        engine = PRODUCT_ROOT / "orchestrator" / "src" / "finance" / "holdings.ts"
        if not engine.is_file():
            raise ValueError("UPSTREAM_COST_ENGINE_UNAVAILABLE")
        engine_hash = sha256(engine.read_bytes()).hexdigest()
        command = ["node", "--experimental-strip-types", str(Path(__file__).with_name("replay_account_costs.mjs")),
                   str(engine)]
        completed = subprocess.run(command, input=encode({"method": method, "trades": trades}),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10, check=True)
        if sha256(engine.read_bytes()).hexdigest() != engine_hash:
            raise ValueError("UPSTREAM_COST_ENGINE_CHANGED")
        replay = json.loads(completed.stdout, object_pairs_hook=unique_object)
        if replay.get("method") != method or replay["issues"]:
            raise ValueError("UPSTREAM_COST_REPLAY_UNRECONCILED")
        realized = {row["trade_id"]: row for row in replay["realized"]}
        breakdown = []
        for sale in fills:
            item = realized[sale["trade_id"]]
            proceeds = sale["net_proceeds_cny"]
            cost = amount(item["cost"]).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            if (item["symbol"] != symbol or item["date"] != timestamp(sale["executed_at"]).astimezone(CN).date().isoformat()
                    or amount(item["shares"]) != sale["units"]
                    or abs(amount(item["proceeds"]) - proceeds) > Decimal(".005")
                    or abs(amount(item["pnl"]) - (proceeds - cost)) > Decimal(".00500001")):
                raise ValueError("UPSTREAM_SALE_COST_MISMATCH")
            breakdown.append({"trade_id": sale["trade_id"], "cost_cny": cost, "realized_pnl_cny": proceeds - cost})
    except (OSError, subprocess.SubprocessError, KeyError, AttributeError, TypeError, ValueError, DecimalException) as exc:
        reason = str(exc)
        return {"cost_basis_status": "UNKNOWN",
                "cost_basis_reason": reason if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", reason)
                else "UPSTREAM_COST_ENGINE_UNAVAILABLE"}
    return {"cost_basis_status": "MODELED_UPSTREAM_LEDGER", "cost_method": method,
            "cost_engine_sha256": engine_hash,
            "allocated_cost_cny": sum(row["cost_cny"] for row in breakdown),
            "realized_pnl_cny": sum(row["realized_pnl_cny"] for row in breakdown),
            "sale_costs": breakdown}


def sale_settlement(manifest, sales, account, opening, closing, window, now):
    try:
        report, flows = load_reconciled_journal(manifest, window, now, include_xirr=False)
        points = {row["at"]: row for row in report["checkpoints"]}
        for boundary in (opening, closing):
            point = points[boundary["checkpoint_at"]]
            if any(point.get(key) != value for key, value in boundary.items() if key != "checkpoint_at"):
                raise ValueError("SETTLEMENT_CHECKPOINT_FINGERPRINT_MISMATCH")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, DecimalException, CashJournalCsvError) as exc:
        reason = str(exc)
        return {"status": "UNKNOWN", "reason": reason if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", reason)
                else "SETTLEMENT_CASH_JOURNAL_UNVERIFIED"}

    through = timestamp(closing["checkpoint_at"])
    movements = {row.trade_id: row for row in flows if row.trade_id}
    matched, unresolved = [], {}
    for sale in sales:
        ident = sale["trade_id"]
        movement = movements.get(ident)
        if sale["net_proceeds_cny"] is None:
            unresolved[ident] = "SALE_FEE_EVIDENCE_REQUIRED"
        elif movement is None or movement.at > through:
            unresolved[ident] = "CASH_POSTING_UNAVAILABLE_AT_CLOSE"
        elif (movement.account != account or movement.currency != "CNY"
              or movement.amount != sale["net_proceeds_cny"] or movement.at < timestamp(sale["executed_at"])):
            unresolved[ident] = "CASH_POSTING_DOES_NOT_MATCH_SALE"
        else:
            matched.append({"trade_id": ident, "cash_movement_id": movement.id,
                            "posted_at": movement.at.isoformat(), "amount_cny": movement.amount,
                            "source_ref": movement.source_ref})
    return {"status": "RECONCILED" if not unresolved else "PARTIAL" if matched else "UNKNOWN",
            "cash_journal_sha256": report["cash_journal_sha256"], "postings": matched,
            "posted_cny": sum(row["amount_cny"] for row in matched), "unresolved": unresolved}


def review_execution(decision_path, opening, closing, spec, *, config_path=DEFAULT_CONFIG, benchmark=None,
                     decision_archive=None, settlement_history=None, now=None):
    now = now or datetime.now(timezone.utc)
    archived, decision_hash = read_verified_revision(decision_path)
    symbol = position_code(archived["symbol"])
    review = archived["review"]
    side = review.get("side", "BUY")
    if (not symbol.isdecimal() or review["symbol"] != symbol or review["execution"] != "HYPOTHETICAL"
            or side not in {"BUY", "SELL"}):
        raise ValueError("CNY_TRADE_REVIEW_REQUIRED")
    selling = side == "SELL"
    cfg = load_config(config_path)
    config_digest = sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    window = timedelta(seconds=cfg["engineering_assumptions"]["ledger_max_age_seconds"])
    start_at, scope, old, start_evidence, opening_trades = checkpoint(opening, window, now, symbol)
    end_at, end_scope, ending, end_evidence, closing_trades = checkpoint(closing, window, now)
    if scope != end_scope:
        raise ValueError("RETROSPECTIVE_SCOPE_CHANGED")
    if any(review["evidence"].get(key) != value for key, value in start_evidence.items()) or (
            review["evidence"].get("strategy_config_sha256") != config_digest):
        raise ValueError("OPENING_CHECKPOINT_DOES_NOT_MATCH_DECISION_REVIEW")
    after = timestamp(archived["recorded_at"])
    if not start_at <= after < end_at:
        raise ValueError("RETROSPECTIVE_TIME_WINDOW_INVALID")
    if any(closing_trades.get(ident) != trade for ident, trade in opening_trades.items()):
        raise ValueError("CONFIRMED_UPSTREAM_TRADE_HISTORY_CHANGED")

    account = old["confirmed_ledger"]["funding_account"]
    after_day = after.astimezone(CN).date().isoformat()
    scope_trades = {ident: row for ident, row in closing_trades.items() if ident not in opening_trades
                    and row["account"] == account and row["symbol"] == symbol}
    new_rows = {ident: row for ident, row in scope_trades.items() if row["date"] >= after_day}
    candidates = {ident: row for ident, row in new_rows.items() if row["type"] == side.lower()}
    fills = link_fills(spec, candidates, after, end_at, sell=selling)
    exit_spec = spec.get("exits", [])
    if not isinstance(exit_spec, list) or (exit_spec and (selling or not fills)):
        raise ValueError("EXIT_LINKS_REQUIRE_CONFIRMED_BUYS")
    sales = {ident: row for ident, row in new_rows.items() if row["type"] == "sell"}
    exits = link_fills(spec | {"fills": exit_spec}, sales, after, end_at, sell=True) if exit_spec else []
    out = {"version": 1, "decision_id": archived["decision_id"], "decision_revision": archived["revision"],
           "decision_sha256": decision_hash, "symbol": symbol, "track": archived["track"],
           "action": archived["decision"]["action"], "close_at": end_at.isoformat(),
           "evidence": {"opening": start_evidence, "closing": end_evidence,
                        "statement_refs": spec.get("source_refs", []), "execution_evidence_sha256": input_digest(spec)},
           "execution": {"status": "PENDING_VERIFICATION",
                         "unlinked_sale_count" if selling else "unlinked_buy_count": len(candidates) - len(fills)},
           "attribution": {"status": "UNKNOWN", "reason": "NO_RECONCILED_FILLS"},
           "benchmark": {"status": "UNKNOWN", "reason": "NO_COMPARABLE_POSITION_OUTCOME"}}
    if selling:
        out["side"] = side
    if not fills:
        if spec["status"] == "CONFIRMED_NO_FILL" and not candidates:
            out["execution"]["status"] = "CONFIRMED_NO_FILL"
        elif spec["status"] == "CONFIRMED_NO_FILL":
            out["execution"]["reason"] = "UNRESOLVED_SAME_ACCOUNT_TRADES"
        return out

    owners = linked_trade_owners(decision_archive, archived["decision_id"])
    duplicate_trade_ids = sorted({fill["trade_id"] for fill in (*fills, *exits) if fill["trade_id"] in owners})
    if duplicate_trade_ids:
        out["execution"].update(status="PENDING_VERIFICATION", duplicate_trade_ids=duplicate_trade_ids,
                                 reason="TRADE_ID_ALREADY_LINKED_TO_OTHER_DECISION")
        out["attribution"]["reason"] = "TRADE_ID_ALREADY_LINKED_TO_OTHER_DECISION"
        return out

    sale_fills = fills if selling else exits
    if sale_fills and settlement_history is not None:
        out["settlement"] = sale_settlement(settlement_history, sale_fills, account, start_evidence, end_evidence,
                                            window, now)
    units = sum(row["units"] for row in fills)
    gross = sum(row["units"] * row["price_cny"] for row in fills)
    fees_known = all(row["fee_cny"] is not None for row in fills)
    fees = sum(row["fee_cny"] for row in fills) if fees_known else None
    debit = gross + fees if fees_known else None
    proposal = review["proposal"]
    plan_units = amount(proposal["units"])
    planned_fill = amount(proposal["fill_price_cny"])
    mark_at_decision = old["proposed_mark_cny"]
    if units <= 0 or plan_units <= 0 or planned_fill <= 0 or mark_at_decision != amount(proposal["marked_price_cny"]):
        raise ValueError("ARCHIVED_PROPOSAL_DOES_NOT_RECONCILE")
    if selling:
        reconcile_sale_execution(out, review, fills, scope_trades, old, ending, account, symbol,
                                 units, gross, fees, plan_units, planned_fill, mark_at_decision)
        method = spec.get("cost_basis_method")
        if method is not None and out["attribution"]["status"] == "SALE_EXECUTION_RECONCILED":
            costs = account_sale_costs(method, fills, closing_trades, account, symbol)
            out["attribution"].update(costs)
        return out

    flags = []
    if archived["decision"]["action"] != "BUY":
        flags.append("FILLED_WITHOUT_BUY_DECISION")
    if review["status"] != "REVIEW_READY":
        flags.append("FILLED_WITH_REVIEW_LIMITATION")
    if units > plan_units:
        flags.append("OVER_PLANNED_QUANTITY")
    if any(fill["price_cny"] > planned_fill for fill in fills):
        flags.append("FILL_ABOVE_MODELED_PRICE")
    out["execution"].update(
        status="PARTIAL" if units < plan_units else "COMPLETE" if units == plan_units else "OVER_PLANNED",
        fills=fills, units=units, proposed_units=plan_units, actual_debit_cny=debit,
        average_fill_cny=gross / units,
        slippage_to_assumed_price_cny=gross - planned_fill * units, review_flags=flags,
    )
    if exits:
        out["execution"]["exits"] = exits
    if not fees_known:
        out["attribution"]["reason"] = "EXECUTION_FEE_EVIDENCE_REQUIRED"
        return out
    if len(scope_trades) != len(new_rows):
        out["attribution"]["reason"] = "PRIOR_TRADE_BACKFILLED_AFTER_DECISION"
        return out
    if exits:
        attribution = exit_attribution(fills, exits, new_rows, old, ending, account, symbol, debit)
        out["attribution"] = attribution
        if attribution["status"] != "UNKNOWN":
            out["benchmark"] = compare_benchmark(benchmark, fills, end_at, attribution["pnl_cny"])
            if benchmark is not None:
                out["evidence"]["benchmark_input_sha256"] = input_digest(benchmark)
                if out["benchmark"]["status"] == "MODELED":
                    out["benchmark"]["actual_basis"] = "NET_SALE_PROCEEDS_HELD_AS_CASH_TO_CHECKPOINT"
        return out
    first_day = timestamp(fills[0]["executed_at"]).astimezone(CN).date().isoformat()
    if any(row["type"] in {"sell", "dividend", "split", "opening"} and row["date"] >= first_day
           for row in new_rows.values()):
        out["attribution"]["reason"] = "SALE_OR_CORPORATE_ACTION_REQUIRES_LOT_RECONCILIATION"
        return out
    close_mark = ending["marks_cny"].get(symbol)
    if close_mark is None:
        out["attribution"]["reason"] = "CLOSING_MARK_REQUIRED"
        return out
    mark_evidence = ending["mark_evidence"][symbol]
    if timestamp(mark_evidence["as_of"]) < timestamp(fills[-1]["executed_at"]):
        out["attribution"]["reason"] = "CLOSING_MARK_PREDATES_LAST_FILL"
        return out
    move = (close_mark - mark_at_decision) * units
    execution_difference = gross - mark_at_decision * units
    pnl = move - execution_difference - fees
    out["attribution"] = {"status": "MARK_TO_MARKET", "scope": "LINKED_OPEN_BUY_LOTS_CNY",
                          "closing_mark_cny": close_mark, "mark_evidence": mark_evidence,
                          "pnl_cny": pnl, "return": pnl / debit,
                          "move_from_decision_mark_cny": move, "fill_vs_decision_mark_cny": execution_difference,
                          "fees_cny": fees, "fundamental_or_valuation_attribution": "UNKNOWN"}
    out["benchmark"] = compare_benchmark(benchmark, fills, end_at, pnl)
    if benchmark is not None:
        out["evidence"]["benchmark_input_sha256"] = input_digest(benchmark)
    return out


def reconcile_sale_execution(report, review, fills, trades, opening, ending, account, symbol,
                             units, gross, fees, plan_units, planned_price, decision_mark):
    key = account, symbol
    held = opening["positions_by_account"].get(key, 0)
    remaining = ending["positions_by_account"].get(key, 0)
    sellable = opening["sellable_units_by_account"].get(key)
    sale = review["sale"]
    archived_sellable = amount(sale["sellable_units"]) if sale["sellable_units"] is not None else None
    if sale["account"] != account or amount(sale["held_units"]) != held or archived_sellable != sellable:
        raise ValueError("ARCHIVED_SALE_POSITION_DOES_NOT_RECONCILE")

    flags = []
    if report["action"] not in {"REDUCE", "SELL"}:
        flags.append("FILLED_WITHOUT_SALE_DECISION")
    if review["status"] != "REVIEW_READY":
        flags.append("FILLED_WITH_REVIEW_LIMITATION")
    if units > plan_units:
        flags.append("OVER_PLANNED_QUANTITY")
    if sellable is not None and units > sellable:
        flags.append("OVER_DECISION_TIME_SELLABLE_QUANTITY")
    if any(fill["price_cny"] < planned_price for fill in fills):
        flags.append("FILL_BELOW_MODELED_PRICE")

    execution = report["execution"]
    execution.update(
        status="PARTIAL" if units < plan_units else "COMPLETE" if units == plan_units else "OVER_PLANNED",
        fills=fills, units=units, proposed_units=plan_units, actual_net_proceeds_cny=gross - fees if fees is not None else None,
        average_fill_cny=gross / units, slippage_to_assumed_price_cny=planned_price * units - gross,
        review_flags=flags,
    )
    if fees is None:
        report["attribution"]["reason"] = "EXIT_FEE_EVIDENCE_REQUIRED"
    elif {row["trade_id"] for row in fills} != trades.keys() or held - units != remaining:
        report["attribution"]["reason"] = "SALE_POSITION_RECONCILIATION_REQUIRED"
    else:
        report["attribution"] = {
            "status": "SALE_EXECUTION_RECONCILED", "scope": "LINKED_SALE_EXECUTION_CNY",
            "starting_units": held, "sold_units": units, "remaining_units": remaining,
            "gross_proceeds_cny": gross, "fees_cny": fees, "net_proceeds_cny": gross - fees,
            "net_proceeds_vs_decision_mark_cny": gross - fees - decision_mark * units,
            "cost_basis_status": "UNKNOWN",
        }


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("decision", type=Path)
    parser.add_argument("execution", type=Path)
    parser.add_argument("--opening", type=Path, required=True)
    parser.add_argument("--closing", type=Path, required=True)
    parser.add_argument("--benchmark", type=Path)
    parser.add_argument("--settlement-history", type=Path)
    parser.add_argument("--decision-archive", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    try:
        report = review_execution(args.decision, args.opening, args.closing, read_json(args.execution),
                                  config_path=args.config, benchmark=read_json(args.benchmark) if args.benchmark else None,
                                  decision_archive=args.decision_archive, settlement_history=args.settlement_history)
        print(encode(report))
    except AccountEvidenceError as exc:
        parser.exit(1, f"account evidence unavailable: {exc}\n")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, DecimalException, OverflowError) as exc:
        reason = str(exc)
        parser.exit(1, f"execution review failed: {reason if re.fullmatch(r'[A-Z][A-Z0-9_]{2,80}', reason) else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
