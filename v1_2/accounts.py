"""Value a confirmed account snapshot and match account positions to upstream trades."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from .calendar import CN
from .portfolio import EPSILON, position_code, quantity, reconcile
from .state import encode

CURRENCIES = {"CNY", "HKD", "USD"}


class AccountEvidenceError(ValueError):
    """A public reason code, with private inputs excluded."""


def unique_object(pairs):
    entry = dict(pairs)
    if len(entry) != len(pairs):
        raise ValueError("duplicate snapshot field")
    return entry


def amount(raw):
    if isinstance(raw, bool):
        raise ValueError("boolean amount")
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError("invalid amount") from exc
    if not value.is_finite() or not isfinite(float(value)):
        raise ValueError("invalid amount")
    return value


def evidence_time(row, start, end):
    source = row["source_ref"]
    measured_at = datetime.fromisoformat(row["as_of"])
    if not isinstance(source, str) or not source.strip() or measured_at.utcoffset() is None:
        raise ValueError("missing evidence provenance")
    if not start <= measured_at <= end:
        raise AccountEvidenceError("ACCOUNT_EVIDENCE_STALE_OR_FUTURE")
    return measured_at


def trade_positions(view_path, expected_hash, scope, account_times):
    raw = Path(view_path).read_bytes()
    if sha256(raw).hexdigest() != expected_hash:
        raise AccountEvidenceError("HOLDINGS_VIEW_CHANGED")
    trades = json.loads(raw)["trades"]
    brokers = {account for account, kind in scope.items() if kind == "broker"}
    if any(trade.get("account") not in brokers for trade in trades):
        raise AccountEvidenceError("UPSTREAM_TRADE_ACCOUNT_UNRECONCILED")
    balances = defaultdict(Decimal)
    marked = set()
    if len({trade["id"] for trade in trades}) != len(trades):
        raise ValueError("duplicate upstream trade")
    for row in sorted(trades, key=lambda t: (t["date"], t["type"] != "split", t["created_at"], t["id"])):
        account, kind = row["account"], row["type"]
        if date.fromisoformat(row["date"]) > account_times[account].astimezone(CN).date():
            raise AccountEvidenceError("UPSTREAM_TRADE_AFTER_ACCOUNT_SNAPSHOT")
        if kind == "dividend":
            continue
        key = account, position_code(row["symbol"])
        # A daily ledger cannot order a split against other same-day flows
        # from a broker that uses a different booking convention.
        day_key = key, row["date"]
        if kind == "split":
            ratio = amount(row["ratio"])
            if ratio <= 0 or day_key in marked:
                raise ValueError("invalid or duplicate same-day split")
            marked.add(day_key)
            balances[key] *= ratio
        elif kind in {"opening", "buy", "sell"}:
            units = quantity(row["shares"])
            if not units:
                raise ValueError("invalid trade quantity")
            balances[key] += units if kind != "sell" else -units
            if balances[key] < -EPSILON:
                raise AccountEvidenceError("UPSTREAM_ACCOUNT_NEGATIVE_POSITION")
        else:
            raise ValueError("invalid trade type")
    return {key: units for key, units in balances.items() if units > EPSILON}


def currency_of(symbol):
    if symbol.isdigit():
        return "CNY"
    return "HKD" if symbol[:5].isdigit() and symbol[5:] == ".HK" else "USD"


def value_snapshot(path, view_path, view_hash, scope, funding_account, positions, start, end, confirmed_hash=None, *, historical_checkpoint=False, proposed_symbol=None):
    """Derive long-only CNY totals from timestamped, identified account evidence."""
    try:
        require_funding_account = not historical_checkpoint or proposed_symbol is not None
        if not isinstance(scope, dict) or not scope or any(
            not key or kind not in {"broker", "bank"} for key, kind in scope.items()
        ) or (require_funding_account and scope.get(funding_account) != "broker"):
            raise AccountEvidenceError("ACCOUNT_SCOPE_UNCONFIRMED")
        raw = Path(path).read_bytes()
        fingerprint = sha256(raw).hexdigest()
        if confirmed_hash is not None and fingerprint != confirmed_hash:
            raise AccountEvidenceError("ACCOUNT_SNAPSHOT_NOT_CONFIRMED")
        snap = json.loads(raw, object_pairs_hook=unique_object)
        if type(snap["version"]) is not int or snap["version"] != 1 or not isinstance(snap["accounts"], dict):
            raise ValueError("invalid snapshot version")
        if set(snap["accounts"]) != set(scope):
            raise AccountEvidenceError("ACCOUNT_COVERAGE_MISMATCH")
        if not all(isinstance(snap[field], dict) for field in ("marks", "fx_cny_per_unit")):
            raise ValueError("invalid quote maps")

        cash_by_currency = defaultdict(Decimal)
        native_cash = {}
        reported_positions = {}
        sellable_positions = {}
        account_times = {}
        usable_cny = None
        snapshot_time = None

        def require_common_time(observed):
            nonlocal snapshot_time
            if snapshot_time is None:
                snapshot_time = observed
            elif observed != snapshot_time:
                raise AccountEvidenceError("ACCOUNT_SNAPSHOT_TIME_MISMATCH")
            return observed

        for account, record in snap["accounts"].items():
            account_times[account] = require_common_time(evidence_time(record, start, end))
            if historical_checkpoint and account_times[account] != end:
                raise AccountEvidenceError("ACCOUNT_CHECKPOINT_TIME_MISMATCH")
            if not isinstance(record["cash"], dict) or not isinstance(record["positions"], dict):
                raise ValueError("invalid account row")
            if record["long_only"] is not True or (scope[account] == "bank" and record["positions"]):
                raise AccountEvidenceError("ACCOUNT_ASSETS_UNSUPPORTED")
            for currency, balance in record["cash"].items():
                total, available = amount(balance["total"]), amount(balance["available"])
                if currency not in CURRENCIES or not 0 <= available <= total:
                    raise ValueError("invalid cash balance")
                cash_by_currency[currency] += total
                native_cash[account, currency] = total
                if account == funding_account and currency == "CNY":
                    usable_cny = available
            for symbol, raw_units in record["positions"].items():
                units = quantity(raw_units)
                if units:
                    reported_positions[account, position_code(symbol)] = units
            sellable = record.get("sellable_positions", {})
            if not isinstance(sellable, dict) or (sellable and scope[account] != "broker"):
                raise ValueError("invalid sellable positions")
            for symbol, raw_units in sellable.items():
                key = account, position_code(symbol)
                units = quantity(raw_units)
                if units > reported_positions.get(key, 0) or key in sellable_positions:
                    raise AccountEvidenceError("SELLABLE_QUANTITY_UNRECONCILED")
                sellable_positions[key] = units

        if usable_cny is None and require_funding_account:
            raise AccountEvidenceError("FUNDING_ACCOUNT_CNY_CASH_MISSING")
        booked = trade_positions(view_path, view_hash, scope, account_times)
        if any(abs(booked.get(key, 0) - reported_positions.get(key, 0)) > EPSILON
               for key in booked.keys() | reported_positions.keys()):
            raise AccountEvidenceError("ACCOUNT_POSITIONS_MISMATCH")

        totals_by_symbol = defaultdict(Decimal)
        for (_, symbol), units in reported_positions.items():
            totals_by_symbol[symbol] += units
        if any(abs(totals_by_symbol.get(symbol, 0) - quantity(positions.get(symbol, 0))) > EPSILON
               for symbol in totals_by_symbol.keys() | positions.keys()):
            raise AccountEvidenceError("ACCOUNT_AGGREGATE_POSITIONS_MISMATCH")

        quotes = {}
        quote_evidence = {}
        valued_symbols = set(totals_by_symbol)
        if proposed_symbol:
            valued_symbols.add(proposed_symbol)
        securities_by_currency = defaultdict(Decimal)
        for symbol in sorted(valued_symbols):
            mark = snap["marks"].get(symbol)
            if mark is None:
                raise AccountEvidenceError("ACCOUNT_MARK_MISSING")
            observed_mark_at = require_common_time(evidence_time(mark, start, end))
            price, currency = amount(mark["price"]), currency_of(symbol)
            if price <= 0 or mark["currency"] != currency:
                raise ValueError("invalid security mark")
            quotes[symbol] = price, currency
            quote_evidence[symbol] = {"as_of": observed_mark_at.isoformat(), "source_ref": mark["source_ref"]}
            securities_by_currency[currency] += price * totals_by_symbol.get(symbol, 0)

        rates = {"CNY": Decimal(1)}
        currencies = {currency for currency in cash_by_currency.keys() | securities_by_currency.keys()
                      if cash_by_currency[currency] or securities_by_currency[currency]}
        if historical_checkpoint:
            currencies.update(snap["fx_cny_per_unit"])
        for currency in currencies - {"CNY"}:
            if currency not in CURRENCIES:
                raise ValueError("unsupported FX currency")
            quote = snap["fx_cny_per_unit"].get(currency)
            if quote is None:
                raise AccountEvidenceError("ACCOUNT_FX_MISSING")
            require_common_time(evidence_time(quote, start, end))
            rate = amount(quote["rate"])
            if rate <= 0:
                raise ValueError("invalid FX rate")
            rates[currency] = rate

        cash_cny = sum(cash_by_currency[currency] * rates.get(currency, 0) for currency in cash_by_currency)
        securities_cny = sum(value * rates[currency] for currency, value in securities_by_currency.items())
        nav_cny = cash_cny + securities_cny
        if nav_cny <= 0 or not all(isfinite(float(value)) for value in (cash_cny, securities_cny, nav_cny)):
            raise ValueError("invalid derived NAV")
        values = {"available_cny": usable_cny, "cash_cny": cash_cny, "nav_cny": nav_cny, "securities_cny": securities_cny}
        if historical_checkpoint:
            by_account = {account: {"cash_cny": Decimal(0), "securities_cny": Decimal(0)} for account in scope}
            by_currency = {}
            for (account, currency), value in native_cash.items():
                by_account[account]["cash_cny"] += value * rates.get(currency, 0)
            for (account, symbol), units in reported_positions.items():
                price, currency = quotes[symbol]
                by_account[account]["securities_cny"] += units * price * rates[currency]
            for currency in sorted(rates):
                native = cash_by_currency.get(currency, 0) + securities_by_currency.get(currency, 0)
                if native:
                    by_currency[currency] = native * rates[currency]
            values.update(
                native_cash=native_cash, fx_rates=rates, mark_evidence=quote_evidence,
                positions_by_account=reported_positions, sellable_units_by_account=sellable_positions,
                by_account=by_account, by_currency=by_currency,
                marks_cny={symbol: price * rates[currency] for symbol, (price, currency) in quotes.items()
                           if currency in rates},
                positions_cny={symbol: units * quotes[symbol][0] * rates[quotes[symbol][1]]
                               for symbol, units in totals_by_symbol.items()},
            )
        if proposed_symbol:
            values["proposed_mark_cny"] = quotes[proposed_symbol][0]
        return {"status": "RECONCILED", "snapshot_sha256": fingerprint, "account_count": len(scope),
                "as_of": snapshot_time.isoformat()}, values
    except AccountEvidenceError as exc:
        return {"status": "UNRECONCILED", "reason": str(exc)}, None
    except (OSError, KeyError, TypeError, ValueError, AttributeError, DecimalException, OverflowError):
        return {"status": "UNKNOWN", "reason": "ACCOUNT_SNAPSHOT_INVALID_OR_UNAVAILABLE"}, None


def timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise AccountEvidenceError("TIMEZONE_REQUIRED")
    return instant.astimezone(timezone.utc)


def read_checkpoint(entry, root, max_age, now, *, proposed_symbol=None):
    """Revalue an archived, manually confirmed account checkpoint."""
    at = timestamp(entry["at"])
    ledger_raw = (root / entry["ledger"]).read_bytes()
    ledger = json.loads(ledger_raw, object_pairs_hook=unique_object)
    if ledger["confirmed"] is not True or not at <= timestamp(ledger["confirmed_at"]) <= now:
        raise AccountEvidenceError("CHECKPOINT_LEDGER_CONFIRMATION_REQUIRED")
    if ledger["currency"] != "CNY" or ledger["global_book_complete"] is not True or ledger["leverage"] is not False:
        raise AccountEvidenceError("CHECKPOINT_SCOPE_UNCONFIRMED")
    scope = ledger["account_scope"]
    view = root / entry["holdings_view"]
    review = reconcile(view, ledger["positions"], at.astimezone(CN).date())
    if review["status"] != "MATCHED" or review["holdings_sha256"] != ledger["upstream_holdings_sha256"]:
        raise AccountEvidenceError("CHECKPOINT_HOLDINGS_UNRECONCILED")
    fingerprint = ledger["account_snapshot_sha256"]
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        raise AccountEvidenceError("CHECKPOINT_ACCOUNT_SNAPSHOT_UNCONFIRMED")
    status, values = value_snapshot(
        root / entry["accounts_snapshot"], view, review["holdings_sha256"], scope,
        ledger.get("funding_account") if proposed_symbol else None,
        ledger["positions"], at - max_age, at, fingerprint,
        historical_checkpoint=True, proposed_symbol=proposed_symbol,
    )
    if values is None:
        raise AccountEvidenceError(status["reason"])
    evidence = {"holdings_sha256": review["holdings_sha256"], "accounts_sha256": fingerprint,
                "ledger_sha256": sha256(ledger_raw).hexdigest()}
    if proposed_symbol:
        values["confirmed_ledger"] = ledger
    return at, scope, values, evidence


def main():
    # Read-only workflow for comparing the result before binding the digest.
    from .strategy import DEFAULT_CONFIG, load_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("holdings_view", type=Path)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)
        start = now - timedelta(seconds=cfg["engineering_assumptions"]["ledger_max_age_seconds"])
        confirmed = datetime.fromisoformat(ledger["confirmed_at"])
        if ledger["confirmed"] is not True or not start <= confirmed <= now:
            raise ValueError("confirmed ledger absent, stale or future-dated")
        holdings = reconcile(args.holdings_view, ledger["positions"], confirmed.astimezone(CN).date())
        if holdings["status"] != "MATCHED":
            print(encode(holdings))
            raise SystemExit(1)
        result, totals = value_snapshot(
            args.snapshot, args.holdings_view, holdings["holdings_sha256"],
            ledger.get("account_scope"), ledger.get("funding_account"), ledger["positions"], start, confirmed,
        )
        print(encode({"evidence": result, "totals": totals}))
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(1, "account review failed: check the local ledger, configuration and confirmation time\n")
    if totals is None:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
