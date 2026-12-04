"""Combine direct equity and disclosed fund holdings by issuer."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations
import json
from pathlib import Path
import re
from xml.etree.ElementTree import ParseError

from .accounts import AccountEvidenceError, amount, currency_of, read_checkpoint, unique_object
from .calendar import CN
from .fund_disclosures import CATALOG, SEC_SERIES, load_reviewed_holdings, parse_nport
from .state import encode

CASH = "__CASH__"
REFERENCE = {"VOO": ".35", "QQQM": ".35", "NVDA": ".15", "GOOGL": ".15"}
KNOWN_FUNDS = set(SEC_SERIES) | {"159915", "159819", "515880", "512480", "520500", "563360"}
DIRECT_CUSIPS = {"NVDA": "67066G104", "GOOGL": "02079K305", "GOOG": "02079K107",
                 "AAPL": "037833100", "MSFT": "594918104", "AVGO": "11135F101"}


def reviewed_cross_listings(as_of):
    catalog = json.loads(CATALOG.read_bytes(), object_pairs_hook=unique_object)
    mappings = {}
    used_hk = set()
    for issuer, row in catalog.get("issuer_cross_listings", {}).items():
        hk = row["hk"]
        if (not re.fullmatch(r"CN:[0-9]{6}", issuer) or not re.fullmatch(r"HK:[0-9]{5}", hk)
                or hk in used_hk or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError("CROSS_LISTING_EVIDENCE_INVALID")
        used_hk.add(hk)
        if date.fromisoformat(row["published"]) <= as_of:
            mappings[issuer] = row
    return mappings


def analyze(weights, funds, as_of, max_age_days, sectors=None):
    portfolio = {symbol: amount(value) for symbol, value in weights.items()}
    if any(value <= 0 for value in portfolio.values()) or sum(portfolio.values()) != 1:
        raise ValueError("PORTFOLIO_WEIGHTS_MUST_SUM_TO_ONE")
    if max_age_days < 0:
        raise ValueError("DISCLOSURE_AGE_MUST_BE_NONNEGATIVE")
    active = {}
    fund_status = {}
    for symbol, disclosure in funds.items():
        if disclosure.filed > as_of or disclosure.as_of > as_of:
            status = "NOT_YET_PUBLISHED"
        elif (as_of - disclosure.as_of).days > max_age_days:
            status = "STALE"
        else:
            status = "AVAILABLE"
            active[symbol] = disclosure
        if symbol in portfolio:
            fund_status[symbol] = {
                "status": status, "as_of": disclosure.as_of.isoformat(), "published": disclosure.filed.isoformat(),
                "source": disclosure.source, "sha256": disclosure.sha256, "scope": disclosure.coverage,
                "excluded_rows_by_asset_type": disclosure.excluded,
            }

    cross_listings = reviewed_cross_listings(as_of)
    aliases = {row["hk"]: issuer for issuer, row in cross_listings.items()}
    identifiers = defaultdict(set)
    issuer_metadata = {issuer: row["name"] for issuer, row in cross_listings.items()}
    issuer_countries = defaultdict(set)
    for disclosure in active.values():
        for holding in disclosure.holdings:
            if holding.issuer:
                issuer = aliases.get(holding.issuer, holding.issuer)
                if holding.security:
                    identifiers[holding.security].add(issuer)
                issuer_metadata.setdefault(issuer, holding.name)
                if holding.country:
                    issuer_countries[holding.issuer].add(holding.country)
    security_to_issuer = {security: next(iter(issuers)) for security, issuers in identifiers.items()
                          if len(issuers) == 1}

    direct, indirect, country = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal)
    allocations = {}
    known_fund_equity = Decimal(0)
    classified_fund_sectors = defaultdict(lambda: defaultdict(Decimal))
    unclassified_positions = {}
    cash = portfolio.get(CASH, Decimal(0))
    for symbol, weight in portfolio.items():
        if symbol in active:
            disclosure = active[symbol]
            source_weights = defaultdict(Decimal)
            for holding in disclosure.holdings:
                issuer = holding.issuer or security_to_issuer.get(holding.security)
                if not issuer:
                    continue
                issuer = aliases.get(issuer, issuer)
                source_weights[issuer] += holding.weight
                indirect[issuer] += weight * holding.weight
                if holding.country:
                    country[holding.country] += weight * holding.weight
            allocations[symbol] = source_weights
            identified = sum(source_weights.values())
            disclosed = sum(holding.weight for holding in disclosure.holdings)
            known_stock = max(disclosed, disclosure.stock_weight) if disclosure.stock_weight is not None else disclosed
            known_fund_equity += weight * known_stock
            sector = disclosure.sector_totals
            if sector is not None:
                fund_status[symbol]["sector_totals"] = sector
                if sector["status"] == "RECONCILED":
                    totals = classified_fund_sectors[sector["taxonomy"]]
                    for industry, fraction in sector["weights"].items():
                        totals[industry] += weight * fraction
            fund_status[symbol].update(
                long_common_or_reviewed_weight=disclosed, identified_weight=identified,
                unidentified_in_disclosed_weight=disclosed - identified,
                outside_equity_scope_weight=1 - disclosed,
                known_stock_weight=known_stock, stock_weight_without_issuer_detail=known_stock - identified,
                stock_total_pages=disclosure.stock_total_pages,
            )
        elif symbol in fund_status or symbol in KNOWN_FUNDS:
            fund_status.setdefault(symbol, {"status": "DISCLOSURE_MISSING"})
        elif symbol != CASH:
            listed = f"HK:{symbol[:-3]}" if symbol.endswith(".HK") else f"CN:{symbol}"
            canonical = aliases.get(listed, listed)
            identifier = canonical if canonical in issuer_metadata else security_to_issuer.get(DIRECT_CUSIPS.get(symbol))
            if not identifier:
                unclassified_positions[symbol] = weight
                continue
            direct[identifier] += weight
            observed_countries = issuer_countries[listed if identifier in cross_listings else identifier]
            if len(observed_countries) == 1:
                country[next(iter(observed_countries))] += weight

    issuers = []
    sector_totals = defaultdict(Decimal)
    for issuer in direct.keys() | indirect.keys():
        weight = direct[issuer] + indirect[issuer]
        sector = (sectors or {}).get(issuer)
        if sector:
            sector_totals[sector] += weight
        issuers.append({"issuer": issuer, "name": issuer_metadata[issuer], "direct_weight": direct[issuer],
                        "indirect_weight": indirect[issuer], "total_weight": weight, "sector": sector})
    issuers.sort(key=lambda row: (-row["total_weight"], row["issuer"]))
    overlap = []
    for a, b in combinations(sorted(fund_status), 2):
        if a not in allocations or b not in allocations:
            overlap.append({"funds": [a, b], "status": "UNAVAILABLE", "known_overlap": None})
            continue
        x, y = allocations[a], allocations[b]
        shared = x.keys() & y.keys()
        overlap.append({
            "funds": [a, b], "status": "DISCLOSED_MINIMUM", "as_of": [active[a].as_of.isoformat(), active[b].as_of.isoformat()],
            "date_gap_days": abs((active[a].as_of - active[b].as_of).days),
            "common_issuers": len(shared), "known_overlap": sum(min(x[issuer], y[issuer]) for issuer in shared),
            "identified_weights": [sum(x.values()), sum(y.values())],
        })
    identified_weight = sum(r["total_weight"] for r in issuers)
    disclosed_equity = max(identified_weight, sum(direct.values()) + known_fund_equity)
    incomplete = (identified_weight + cash < 1 or sum(sector_totals.values()) < identified_weight
                  or sum(country.values()) < identified_weight)
    return {
        "as_of": as_of.isoformat(), "status": "PARTIAL" if incomplete else "PASS",
        "security_weights": {symbol: weight for symbol, weight in portfolio.items() if symbol != CASH},
        "known_equity_weight": disclosed_equity,
        "identified_equity_weight": identified_weight, "cash_weight": cash,
        "unallocated_weight": 1 - cash - identified_weight, "unclassified_positions": unclassified_positions,
        "issuers": issuers, "funds": fund_status, "overlap": overlap, "issuer_aliases": aliases,
        "issuer_cross_listing_sources": {issuer: cross_listings[issuer] for issuer in direct.keys() | indirect.keys()
                                         if issuer in cross_listings},
        "issuer_country_weights": dict(sorted(country.items())),
        "issuer_country_unclassified_weight": 1 - cash - sum(country.values()),
        "sector_weights": dict(sector_totals),
        "fund_sector_classifications": {
            taxonomy: {"weights": dict(totals), "unclassified_weight": 1 - cash - sum(totals.values())}
            for taxonomy, totals in classified_fund_sectors.items()
        },
        "sector_unclassified_weight": 1 - cash - sum(sector_totals.values()),
    }


def read_disclosures(directory, as_of):
    candidates = list(load_reviewed_holdings())
    errors = {}
    if directory is not None:
        for symbol in SEC_SERIES:
            path = directory / f"{symbol}.txt"
            if not path.exists():
                continue
            try:
                candidates.append(parse_nport(symbol, path.read_bytes()))
            except (OSError, ValueError, ParseError):
                errors[symbol] = "DISCLOSURE_INVALID"
    selected = {}
    for record in sorted(candidates, key=lambda item: (item.as_of, item.filed)):
        if record.filed <= as_of or record.symbol not in selected:
            selected[record.symbol] = record
    return selected, errors


def load_disclosure_evidence(directory, as_of):
    funds, errors = read_disclosures(directory, as_of)
    classifications = json.loads(CATALOG.read_bytes())["sector_classification"]
    available = date.fromisoformat(classifications["published"]) <= as_of
    return funds, classifications["sectors"] if available else None, {
        "source_errors": errors, "sector_source": classifications["source"] if available else None,
    }


def disclosure_report(weights, as_of, directory=None, max_age_days=120):
    funds, sectors, provenance = load_disclosure_evidence(directory, as_of)
    return analyze(weights, funds, as_of, max_age_days, sectors) | provenance


def normalize_weights(positions):
    values = {symbol: amount(value) for symbol, value in positions.items()}
    if not values or min(values.values()) <= 0:
        raise ValueError("PORTFOLIO_VALUES_MUST_BE_POSITIVE")
    total = sum(values.values())
    anchor = max(values, key=values.get)
    weights = {symbol: value / total for symbol, value in values.items() if symbol != anchor}
    # Absorb fractional division rounding in the largest position.
    weights[anchor] = 1 - sum(weights.values())
    return weights


def checkpoint_portfolio(path, config_path=None, *, now=None):
    from .strategy import DEFAULT_CONFIG, load_config

    cfg = load_config(config_path or DEFAULT_CONFIG)
    max_age = timedelta(seconds=cfg["engineering_assumptions"]["ledger_max_age_seconds"])
    at, _, values, evidence = read_checkpoint(
        json.loads(path.read_bytes(), object_pairs_hook=unique_object),
        path.parent, max_age, now or datetime.now(timezone.utc),
    )
    positions = dict(values["positions_cny"])
    if values["cash_cny"]:
        positions[CASH] = values["cash_cny"]
    evidence.update(checkpoint_at=at.isoformat(), valuation_currency_weights=normalize_weights(
        values_by_currency_cny(values)))
    return normalize_weights(positions), at.astimezone(CN).date(), evidence


def values_by_currency_cny(values):
    by_currency = defaultdict(Decimal)
    for (_, currency), value in values["native_cash"].items():
        if value:
            by_currency[currency] += value * values["fx_rates"][currency]
    for symbol, value in values["positions_cny"].items():
        by_currency[currency_of(symbol)] += value
    return by_currency


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disclosures", type=Path, help="folder with SEC complete submissions VOO.txt and QQQM.txt")
    portfolio = parser.add_mutually_exclusive_group()
    portfolio.add_argument("--portfolio", type=Path, help="private portfolio weights in JSON")
    portfolio.add_argument("--checkpoint", type=Path, help="use a confirmed local account checkpoint")
    parser.add_argument("--config", type=Path, help="account evidence settings when using --checkpoint")
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--max-age-days", type=int, default=120)
    parser.add_argument("--risk-policy", type=Path, help="local limits and shock scenarios")
    parser.add_argument("--performance-history", type=Path, help="recheck the history manifest for the drawdown limit")
    args = parser.parse_args()
    if args.performance_history and not (args.checkpoint and args.risk_policy):
        parser.error("--performance-history requires --checkpoint and --risk-policy")
    try:
        kind, evidence = "REFERENCE", None
        as_of = args.as_of or datetime.now(CN).date()
        weights = REFERENCE
        if args.checkpoint:
            weights, as_of, evidence = checkpoint_portfolio(args.checkpoint, args.config)
            if args.as_of and as_of != args.as_of:
                raise AccountEvidenceError("CHECKPOINT_DATE_MISMATCH")
            kind = "RECONCILED_ACCOUNTS"
        elif args.portfolio:
            weights = json.loads(args.portfolio.read_bytes(), object_pairs_hook=unique_object)
            kind = "PRIVATE_INPUT"
        report = disclosure_report(weights, as_of, args.disclosures, args.max_age_days)
        if args.risk_policy:
            from .risk_policy import evaluate_policy

            drawdown = None
            drawdown_status = "HISTORY_NOT_PROVIDED"
            if args.performance_history:
                from .risk_policy import review_drawdown
                from .strategy import DEFAULT_CONFIG, load_config

                config = load_config(args.config or DEFAULT_CONFIG)
                max_age = timedelta(seconds=config["engineering_assumptions"]["ledger_max_age_seconds"])
                drawdown, drawdown_status = review_drawdown(
                    args.performance_history, max_age, datetime.now(timezone.utc), evidence,
                )
            policy = json.loads(args.risk_policy.read_bytes(), object_pairs_hook=unique_object)
            report["risk_policy"] = evaluate_policy(
                report, policy, valuation_currency=evidence["valuation_currency_weights"] if evidence else None,
                account_leverage_evidence=evidence is not None, drawdown=drawdown,
            )
            if args.performance_history or "max_drawdown" in policy.get("limits", {}):
                report["risk_policy"]["drawdown_evidence"] = drawdown_status
    except AccountEvidenceError as exc:
        parser.exit(1, f"exposure report failed: {exc}\n")
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        parser.exit(1, "exposure report failed: check portfolio decimal weights, disclosure files and dates\n")
    report["portfolio_kind"] = kind
    if evidence:
        report["account_evidence"] = evidence
    print(encode(report))


if __name__ == "__main__":
    main()
