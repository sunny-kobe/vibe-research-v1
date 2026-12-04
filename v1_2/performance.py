"""Reconcile a private cash journal to valued portfolio checkpoints."""
import argparse
from bisect import bisect_left
from collections import defaultdict
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from hashlib import sha256
from io import StringIO
from math import isfinite
import json
from pathlib import Path

from .accounts import AccountEvidenceError, CURRENCIES, amount, read_checkpoint, timestamp, unique_object
from .calendar import CN, previous_trading_day, sessions
from .state import encode

EXTERNAL = {"deposit", "withdraw"}
PAIR_TYPES = {"transfer_out", "transfer_in", "fx_out", "fx_in"}
SIGN = {"deposit": 1, "withdraw": -1, "income": 1, "fee": -1,
        "transfer_out": -1, "transfer_in": 1, "fx_out": -1, "fx_in": 1}
CSV_FIELDS = {"id", "at", "account", "currency", "kind", "amount", "pair", "source_ref",
              "fx_cny_per_unit", "fx_as_of", "fx_source_ref"}


class PerformanceEvidenceError(ValueError):
    """A reportable reason code without private data."""


@dataclass(frozen=True)
class Flow:
    id: str
    at: datetime
    account: str
    currency: str
    kind: str
    amount: Decimal
    pair: str | None
    fx: Decimal | None
    source_ref: str = ""
    trade_id: str | None = None


@dataclass(frozen=True)
class Checkpoint:
    at: datetime
    nav: Decimal
    cash: dict
    fx: dict
    evidence: dict = field(default_factory=dict)


def read_journal(raw, max_age):
    reader = csv.DictReader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    fields = reader.fieldnames or []
    if set(fields) not in (CSV_FIELDS, CSV_FIELDS | {"trade_id"}) or len(fields) != len(set(fields)):
        raise PerformanceEvidenceError("CASH_JOURNAL_HEADER_INVALID")
    for row in reader:
        if None in row or any(v is None for v in row.values()):
            raise PerformanceEvidenceError("CASH_JOURNAL_ROW_INVALID")
        row = {key: value.strip() for key, value in row.items()}
        if not row["source_ref"]:
            raise PerformanceEvidenceError("CASH_MOVEMENT_SOURCE_REQUIRED")
        at = timestamp(row["at"])
        fx = None
        if row["kind"] in EXTERNAL:
            if row["currency"] == "CNY":
                if row["fx_cny_per_unit"] or row["fx_as_of"] or row["fx_source_ref"]:
                    raise PerformanceEvidenceError("CNY_FLOW_FX_FIELDS_MUST_BE_EMPTY")
                fx = Decimal(1)
            else:
                if not row["fx_cny_per_unit"] or not row["fx_as_of"] or not row["fx_source_ref"]:
                    raise PerformanceEvidenceError("EXTERNAL_FLOW_FX_REQUIRED")
                measured_at = timestamp(row["fx_as_of"])
                if not at - max_age <= measured_at <= at:
                    raise PerformanceEvidenceError("EXTERNAL_FLOW_FX_STALE_OR_FUTURE")
                fx = amount(row["fx_cny_per_unit"])
        elif row["fx_cny_per_unit"] or row["fx_as_of"] or row["fx_source_ref"]:
            raise PerformanceEvidenceError("INTERNAL_MOVEMENT_FX_FIELDS_MUST_BE_EMPTY")
        trade_id = row.get("trade_id") or None
        if trade_id and row["kind"] != "trade":
            raise PerformanceEvidenceError("CASH_TRADE_ID_REQUIRES_TRADE_KIND")
        yield Flow(row["id"], at, row["account"], row["currency"], row["kind"],
                   amount(row["amount"]), row["pair"] or None, fx, row["source_ref"], trade_id)


def group_journal(points, flows, scope):
    times = [point.at for point in points]
    if len(times) < 2 or any(a >= b for a, b in zip(times, times[1:])):
        raise PerformanceEvidenceError("CHECKPOINTS_MUST_BE_STRICTLY_ORDERED")
    periods = [[] for _ in times[:-1]]
    seen, seen_trades, pairs = set(), set(), defaultdict(list)
    for entry in flows:
        kind = entry.kind
        if not entry.id or entry.id in seen:
            raise PerformanceEvidenceError("CASH_MOVEMENT_ID_MISSING_OR_DUPLICATE")
        seen.add(entry.id)
        if entry.account not in scope or entry.currency not in CURRENCIES:
            raise PerformanceEvidenceError("CASH_MOVEMENT_OUTSIDE_SCOPE")
        if kind not in SIGN and kind != "trade":
            raise PerformanceEvidenceError("CASH_MOVEMENT_KIND_INVALID")
        if entry.trade_id:
            if entry.trade_id in seen_trades or kind != "trade":
                raise PerformanceEvidenceError("CASH_TRADE_ID_DUPLICATE_OR_INVALID")
            seen_trades.add(entry.trade_id)
        if not entry.amount or (kind in SIGN and entry.amount * SIGN[kind] < 0):
            raise PerformanceEvidenceError("CASH_MOVEMENT_SIGN_INVALID")
        if kind in EXTERNAL and (entry.fx is None or entry.fx <= 0 or
                                (entry.currency == "CNY" and entry.fx != 1)):
            raise PerformanceEvidenceError("EXTERNAL_FLOW_FX_REQUIRED")
        index = bisect_left(times, entry.at) - 1
        if index < 0 or index >= len(periods):
            raise PerformanceEvidenceError("CASH_MOVEMENT_OUTSIDE_CHECKPOINTS")
        if kind in PAIR_TYPES:
            if not entry.pair:
                raise PerformanceEvidenceError("CASH_MOVEMENT_UNPAIRED")
            pairs[entry.pair].append((index, entry))
        elif entry.pair:
            raise PerformanceEvidenceError("UNEXPECTED_CASH_MOVEMENT_PAIR")
        periods[index].append(entry)
    for items in pairs.values():
        if len(items) != 2:
            raise PerformanceEvidenceError("CASH_MOVEMENT_UNPAIRED")
        first, second = sorted(items, key=lambda item: item[1].amount)
        (i, outgoing), (j, incoming) = first, second
        if i != j:
            raise PerformanceEvidenceError("CASH_PAIR_ACROSS_CHECKPOINTS")
        kinds = outgoing.kind, incoming.kind
        if kinds == ("transfer_out", "transfer_in"):
            valid = (outgoing.currency == incoming.currency and outgoing.account != incoming.account
                     and outgoing.amount + incoming.amount == 0)
        elif kinds == ("fx_out", "fx_in"):
            valid = outgoing.account == incoming.account and outgoing.currency != incoming.currency
        else:
            valid = False
        if not valid:
            raise PerformanceEvidenceError("CASH_MOVEMENT_PAIR_INVALID")
    return periods


def investment_xirr(points, invest_flows):
    day = lambda instant: instant.astimezone(CN).date()
    flows = defaultdict(Decimal)
    flows[day(points[0].at)] -= points[0].nav
    for timestamp, value in invest_flows:
        flows[day(timestamp)] -= value
    flows[day(points[-1].at)] += points[-1].nav
    series = [(date, float(value)) for date, value in sorted(flows.items()) if value]
    if day(points[0].at) == day(points[-1].at):
        return None, "NO_DATE_SPAN"
    signs = [value > 0 for _, value in series]
    if sum(first != second for first, second in zip(signs, signs[1:])) > 1:
        return None, "NONCONVENTIONAL_FLOWS"
    from v1_1.etf_backtest import calculate_xirr

    result = calculate_xirr(series)
    if result is None or not isfinite(result):
        return None, "UNSOLVED"
    return result, "SOLVED"


def exact_drawdown(performance):
    periods = performance.get("periods", [])
    value = peak = Decimal(1)
    drawdown = Decimal(0)
    if not periods:
        return None
    for row in periods:
        if row.get("method") != "EXACT_TWR" or row.get("return") is None:
            return None
        change = amount(row["return"])
        if change < -1:
            return None
        value *= 1 + change
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    return drawdown


def historical_risk(points, periods):
    drawdown = exact_drawdown({"periods": periods})
    result = {"max_drawdown": drawdown, "annualized_volatility": None,
              "observations": len(periods), "volatility_basis": None}
    if drawdown is None:
        return result | {"volatility_status": "EXACT_TWR_REQUIRED"}
    if len(periods) < 2:
        return result | {"volatility_status": "INSUFFICIENT_RETURNS"}
    times = [point.at.astimezone(CN) for point in points]
    try:
        consecutive = all(
            left.time() == right.time() and sessions(left.date()) and sessions(right.date())
            and previous_trading_day(right.date()) == left.date()
            for left, right in zip(times, times[1:])
        )
    except ValueError:
        consecutive = False
    if not consecutive:
        return result | {"volatility_status": "CONSECUTIVE_CN_SESSIONS_REQUIRED"}
    returns = [row["return"] for row in periods]
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    return result | {"annualized_volatility": (variance * 252).sqrt(),
                     "volatility_basis": "EXACT_TWR_CN_SESSION_SAMPLING_252",
                     "volatility_status": "MODELED"}


def build_report(points, flows, scope, *, include_xirr=True):
    periods = group_journal(points, flows, scope)
    periods_out, investor_flows = [], []
    chain = Decimal(1)
    chain_valid, exact = True, True
    for left, right, rows in zip(points, points[1:], periods):
        native = defaultdict(Decimal)
        external = []
        for row in rows:
            native[row.account, row.currency] += row.amount
            if row.kind in EXTERNAL:
                if row.at == right.at and row.fx != right.fx.get(row.currency):
                    raise PerformanceEvidenceError("EXTERNAL_FLOW_CHECKPOINT_FX_MISMATCH")
                external.append((row.at, row.amount * row.fx))
        for key in left.cash.keys() | right.cash.keys() | native.keys():
            if right.cash.get(key, 0) != left.cash.get(key, 0) + native[key]:
                raise PerformanceEvidenceError("CASH_RECONCILIATION_MISMATCH")
        investor_flows.extend(external)
        net_flow = sum(value for _, value in external)
        approximate = any(at != right.at for at, _ in external)
        capital = left.nav
        if approximate:
            span = (right.at - left.at) // timedelta(microseconds=1)
            capital += sum(value * Decimal((right.at - at) // timedelta(microseconds=1)) / span
                           for at, value in external)
        result = (right.nav - left.nav - net_flow) / capital if capital > 0 else None
        if result is not None and result < -1:
            result = None
        exact &= not approximate
        if result is None:
            chain_valid = False
        else:
            chain *= 1 + result
        periods_out.append({"from": left.at.isoformat(), "to": right.at.isoformat(),
                            "start_nav_cny": left.nav, "end_nav_cny": right.nav, "net_external_cny": net_flow,
                            "return": result, "method": "MODIFIED_DIETZ" if approximate else "EXACT_TWR"})
    annualized, xirr_status = investment_xirr(points, investor_flows) if include_xirr else (None, "NOT_REQUESTED")
    net = sum(value for _, value in investor_flows)
    return {
        "status": "RECONCILED",
        "net_external_cny": net,
        "gain_cny": points[-1].nav - points[0].nav - net,
        "twr": chain - 1 if exact and chain_valid else None,
        "linked_modified_dietz": chain - 1 if not exact and chain_valid else None,
        "xirr_annualized": annualized, "xirr_status": xirr_status,
        "checkpoints": [{"at": p.at.isoformat(), "nav_cny": p.nav, **p.evidence} for p in points],
        "periods": periods_out,
        "historical_risk": historical_risk(points, periods_out),
    }


def load_reconciled_journal(manifest_path, max_age, now, *, include_xirr=True):
    root = manifest_path.parent
    manifest = json.loads(manifest_path.read_bytes(), object_pairs_hook=unique_object)
    if type(manifest["version"]) is not int or manifest["version"] != 1 or manifest["journal_confirmed"] is not True:
        raise PerformanceEvidenceError("COMPLETE_CASH_JOURNAL_CONFIRMATION_REQUIRED")
    journal = (root / manifest["cash_journal"]).read_bytes()
    journal_hash = sha256(journal).hexdigest()
    if journal_hash != manifest["cash_journal_sha256"]:
        raise PerformanceEvidenceError("CASH_JOURNAL_FINGERPRINT_MISMATCH")

    points, scope = [], None
    for entry in manifest["checkpoints"]:
        at, point_scope, values, evidence = read_checkpoint(entry, root, max_age, now)
        if scope is not None and point_scope != scope:
            raise PerformanceEvidenceError("CHECKPOINT_ACCOUNT_SCOPE_CHANGED")
        scope = point_scope
        points.append(Checkpoint(at, values["nav_cny"], values["native_cash"], values["fx_rates"], evidence))
    flows = list(read_journal(journal, max_age))
    report = build_report(points, flows, scope, include_xirr=include_xirr)
    return {**report, "cash_journal_sha256": journal_hash}, flows


def load_report(manifest_path, max_age, now, *, include_xirr=True):
    report, _ = load_reconciled_journal(manifest_path, max_age, now, include_xirr=include_xirr)
    return report


def main():
    from .strategy import DEFAULT_CONFIG, load_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    try:
        max_age = timedelta(seconds=load_config(args.config)["engineering_assumptions"]["ledger_max_age_seconds"])
        print(encode(load_report(args.manifest, max_age, datetime.now(timezone.utc))))
    except (OSError, TypeError, KeyError, ValueError, AttributeError, DecimalException, OverflowError, csv.Error) as exc:
        reason = str(exc) if isinstance(exc, (PerformanceEvidenceError, AccountEvidenceError)) else "PERFORMANCE_INPUT_INVALID_OR_UNAVAILABLE"
        print(encode({"status": "UNRECONCILED", "reason": reason}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
