"""Evidence-bound per-share valuation and explicit return scenarios."""
import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from hashlib import sha256
from math import isfinite
from pathlib import Path
import re
from urllib.parse import urlsplit

from .accounts import amount, timestamp
from .calendar import CN
from .issuer_cash_flow import OFFICIAL_HOSTS
from .research_snapshot import read_object, read_snapshot
from .state import encode

ONE = Decimal(1)
ZERO = Decimal(0)
MODEL_VERSION = "equity-valuation-1"
CUMULATIVE_MODEL_VERSION = "equity-valuation-2"
CUMULATIVE_BASIS = "ANNUAL_PLUS_CURRENT_YTD_LESS_PRIOR_YTD"
DCF_YEARS = 5
HORIZONS = (3, 5, 10)
CASES = ("bear", "base", "bull")
PER_SHARE = {
    "USD": {"美元/股", "USD/share"},
    "CNY": {"元/股", "人民币元/股", "CNY/share"},
    "HKD": {"港元/股", "港币/股", "HKD/share"},
}
PRICE_UNITS = {"USD": {"美元"}, "CNY": {"元", "人民币元"}, "HKD": {"港元", "港币"}}


def require_reason(item):
    if not isinstance(item.get("reason"), str) or not item["reason"].strip():
        raise ValueError("VALUATION_ASSUMPTION_REASON_REQUIRED")
    return amount(item["value"])


def selected_facts(snapshot, plan, at):
    metadata = snapshot["metadata"]
    if plan["symbol"] != metadata["symbol"]:
        raise ValueError("VALUATION_SUBJECT_MISMATCH")
    if timestamp(metadata["captured_at"]) > at:
        raise ValueError("VALUATION_SNAPSHOT_AFTER_CUTOFF")
    completed = timestamp(metadata["finished_at"])
    day = at.astimezone(CN).date()
    eps_ids = plan["earnings_evidence_ids"]
    basis = plan.get("earnings_basis", "SUM_OF_FOUR_QUARTERS")
    if basis not in {"SUM_OF_FOUR_QUARTERS", CUMULATIVE_BASIS}:
        raise ValueError("UNSUPPORTED_EARNINGS_BASIS")
    cumulative = basis == CUMULATIVE_BASIS
    required = 3 if cumulative else 4
    if (not isinstance(eps_ids, list) or len(eps_ids) != required
            or not all(isinstance(value, str) for value in eps_ids) or len(set(eps_ids)) != required):
        raise ValueError("THREE_UNIQUE_CUMULATIVE_EPS_IDS_REQUIRED" if cumulative
                         else "FOUR_UNIQUE_QUARTERLY_EPS_IDS_REQUIRED")
    if plan.get("share_basis_confirmed") is not True:
        raise ValueError("COMPARABLE_PER_SHARE_BASIS_REQUIRED")
    by_id = {}
    wanted = set(eps_ids) | {plan["price_evidence_id"]}
    for row in snapshot["evidence"]["items"]:
        ident = row.get("id")
        if ident not in wanted:
            continue
        if ident in by_id:
            raise ValueError("DUPLICATE_VALUATION_EVIDENCE_ID")
        by_id[ident] = row
    if by_id.keys() != wanted:
        raise ValueError("VALUATION_EVIDENCE_NOT_FOUND")
    price = by_id[plan["price_evidence_id"]]
    currency = price.get("currency")
    if currency not in PER_SHARE:
        raise ValueError("VALUATION_EVIDENCE_UNIT_OR_CURRENCY_MISMATCH")

    if cumulative and (metadata["market"] != "CN" or currency != "CNY"):
        raise ValueError("CUMULATIVE_EPS_REQUIRES_CNY_MAINLAND_EQUITY")
    markets = {metadata["market"]}
    if metadata["market"] == "CN" and re.fullmatch(r"[036]\d{5}", metadata["symbol"]):
        markets.add("SH" if metadata["symbol"].startswith("6") else "SZ")
    for ident, row in by_id.items():
        is_price = ident == plan["price_evidence_id"]
        expected_eps = "eps_basic_cum" if cumulative else "eps_basic_quarter"
        if row.get("field") != ("price" if is_price else expected_eps):
            raise ValueError("VALUATION_EVIDENCE_FIELD_MISMATCH")
        if row.get("symbol") not in {metadata["symbol"], snapshot["manifest"]["symbol"]} or (
            row.get("market") not in markets
        ):
            raise ValueError("VALUATION_EVIDENCE_SUBJECT_MISMATCH")
        units = PER_SHARE[currency] | PRICE_UNITS[currency] if is_price else PER_SHARE[currency]
        if row.get("currency") != currency or row.get("unit") not in units:
            raise ValueError("VALUATION_EVIDENCE_UNIT_OR_CURRENCY_MISMATCH")
        if not isinstance(row.get("source"), str) or not row["source"].strip():
            raise ValueError("VALUATION_EVIDENCE_SOURCE_REQUIRED")
        if timestamp(row["fetched_at"]) > min(at, completed) or date.fromisoformat(row["as_of"]) > day:
            raise ValueError("VALUATION_EVIDENCE_OUTSIDE_CUTOFF")

    quote_day = date.fromisoformat(price["period"])
    if quote_day > day:
        raise ValueError("VALUATION_EVIDENCE_OUTSIDE_CUTOFF")
    days_allowed = plan["max_quote_age_days"]
    if type(days_allowed) is not int or days_allowed < 0 or (day - quote_day).days > days_allowed:
        raise ValueError("VALUATION_PRICE_STALE")
    if amount(price["value"]) <= 0:
        raise ValueError("VALUATION_PRICE_INVALID")

    if cumulative:
        periods = sorted((date.fromisoformat(by_id[key]["period"]), key) for key in eps_ids)
        older, annual, latest = (period for period, _ in periods)
        if ((latest.month, latest.day) not in {(3, 31), (6, 30), (9, 30)}
                or older != latest.replace(year=latest.year - 1)
                or annual != date(older.year, 12, 31)
                or any(period > date.fromisoformat(by_id[key]["as_of"]) for period, key in periods)):
            raise ValueError("CUMULATIVE_EPS_PERIOD_MISMATCH")
        return price, [by_id[key] for _, key in periods]

    periods = []
    for ident in eps_ids:
        row = by_id[ident]
        start, end = map(date.fromisoformat, row["period"].split(".."))
        if not 75 <= (end - start).days <= 105 or end > date.fromisoformat(row["as_of"]):
            raise ValueError("INVALID_EARNINGS_QUARTER")
        periods.append((start, end, row))
    periods.sort(key=lambda item: item[0])
    if any(start != prior_end + timedelta(days=1) for (_, prior_end, _), (start, _, _) in zip(periods, periods[1:])):
        raise ValueError("NONCONTIGUOUS_EARNINGS_QUARTERS")
    return price, [row for _, _, row in periods]


def cumulative_issuer_sources(financials, earnings, symbol, day):
    if (not isinstance(financials, dict) or type(financials.get("version")) is not int
            or financials["version"] != 1 or financials["symbol"] != symbol
            or financials["currency"] != "CNY" or financials["basis"] != "ISSUER_CUMULATIVE_BASIC_EPS"):
        raise ValueError("ISSUER_CUMULATIVE_EPS_EVIDENCE_REQUIRED")
    reports = financials["reports"]
    periods = {row["period"] for row in earnings}
    values = {row["period"]: row for row in reports}
    if len(reports) != len(periods) or values.keys() != periods:
        raise ValueError("ISSUER_FINANCIAL_PERIOD_MISMATCH")
    for row in earnings:
        report = values[row["period"]]
        published = date.fromisoformat(report["publication_date"])
        source = urlsplit(report["source"])
        if (not date.fromisoformat(row["period"]) <= published < day
                or source.scheme != "https" or source.netloc not in OFFICIAL_HOSTS
                or not source.path.endswith(".pdf") or not re.fullmatch("[0-9a-f]{64}", report["sha256"])
                or type(report["pdf_page"]) is not int or report["pdf_page"] < 1):
            raise ValueError("ISSUER_CUMULATIVE_EPS_PROVENANCE_INVALID")
        if amount(report["basic_eps_cum"]) != amount(row["value"]):
            raise ValueError("ISSUER_EPS_TIE_OUT_MISMATCH")
    return [values[row["period"]] for row in earnings]


def reported_cash_flow(financials, earnings, symbol, currency, day):
    if financials is None:
        return {"status": "NOT_PROVIDED"}
    if (type(financials.get("version")) is not int or financials["version"] != 1 or financials["symbol"] != symbol
            or financials["currency"] != currency or financials["basis"] != "ISSUER_NON_GAAP_FCF"):
        raise ValueError("ISSUER_FINANCIALS_BASIS_MISMATCH")
    quarters = financials["quarters"]
    by_period = {quarter["period"]: quarter for quarter in quarters}
    periods = {row["period"] for row in earnings}
    if len(quarters) != 4 or by_period.keys() != periods:
        raise ValueError("ISSUER_FINANCIAL_PERIOD_MISMATCH")
    values = []
    for row in earnings:
        reported = by_period[row["period"]]
        published = date.fromisoformat(reported["publication_date"])
        if published < date.fromisoformat(row["period"].split("..")[1]):
            raise ValueError("ISSUER_DISCLOSURE_PRECEDES_QUARTER_END")
        if published >= day:
            raise ValueError("ISSUER_DISCLOSURE_NOT_AVAILABLE_BEFORE_VALUATION_DAY")
        if not isinstance(reported.get("source"), str) or not reported["source"].startswith("https://"):
            raise ValueError("ISSUER_DISCLOSURE_SOURCE_REQUIRED")
        if amount(reported["basic_eps"]) != amount(row["value"]):
            raise ValueError("ISSUER_EPS_TIE_OUT_MISMATCH")
        values.append(amount(reported["free_cash_flow_millions"]))
    return {"status": "TRANSCRIBED_EPS_TIED_TO_SNAPSHOT", "valuation_use": "HISTORICAL_REFERENCE",
            "source_validation": "DECLARED_URL_NOT_RETRIEVED", "basis": financials["basis"], "value_millions": sum(values), "quarters": quarters}


def dcf(base, growth, discount, terminal_growth):
    if base <= 0 or growth <= -ONE or terminal_growth <= -ONE or discount <= max(terminal_growth, ZERO):
        raise ValueError("INVALID_EQUITY_DCF_ASSUMPTIONS")
    ending = base * (ONE + growth) ** DCF_YEARS
    terminal = ending * (ONE + terminal_growth) / (discount - terminal_growth)
    distributed = sum(base * ((ONE + growth) / (ONE + discount)) ** year for year in range(1, DCF_YEARS + 1))
    return distributed + terminal / (ONE + discount) ** DCF_YEARS


def implied_growth(price, base, discount, terminal_growth):
    lower, upper = Decimal("-.99"), Decimal("2")
    if not dcf(base, lower, discount, terminal_growth) <= price <= dcf(base, upper, discount, terminal_growth):
        return None
    for _ in range(80):
        middle = (lower + upper) / 2
        if dcf(base, middle, discount, terminal_growth) < price:
            lower = middle
        else:
            upper = middle
    return (lower + upper) / 2


def benchmark_path(benchmark, currency):
    if benchmark["currency"] != currency:
        raise ValueError("BENCHMARK_ASSUMPTION_CURRENCY_MISMATCH")
    weights = {key: amount(value) for key, value in benchmark["weights"].items()}
    returns = {key: amount(value) for key, value in benchmark["annual_returns"].items()}
    if (set(weights) != {"VOO", "QQQM"} or weights.keys() != returns.keys() or sum(weights.values()) != ONE
            or not Decimal(".6") <= weights["VOO"] <= Decimal(".8") or min(returns.values()) <= -ONE):
        raise ValueError("INVALID_BENCHMARK_ASSUMPTIONS")
    return {year: sum(weights[key] * (ONE + returns[key]) ** year for key in weights) ** (ONE / year) - ONE
            for year in HORIZONS}


def modeled_case(case, eps, quote, base_fcfe, comparison):
    from v1_1.etf_backtest import calculate_xirr

    growth, valuation_pe, exit_pe, payout = map(amount, (case["earnings_growth"], case["valuation_pe"],
                                                        case["exit_pe"], case["payout_ratio"]))
    if growth <= -ONE or min(valuation_pe, exit_pe) <= 0 or not ZERO <= payout <= ONE:
        raise ValueError("INVALID_EARNINGS_SCENARIO")
    paths = {}
    origin = date(2001, 1, 1)
    for horizon in HORIZONS:
        terminal = eps * (ONE + growth) ** horizon * exit_pe
        flows = [(origin, -float(quote))]
        for year in range(1, horizon + 1):
            dividend = eps * (ONE + growth) ** year * payout
            flows.append((origin + timedelta(days=365 * year), float(dividend + (terminal if year == horizon else 0))))
        irr = calculate_xirr(flows)
        if irr is not None and not isfinite(irr):
            irr = None
        relative = Decimal(str(irr)) - comparison[horizon] if irr is not None else None
        paths[str(horizon)] = {"exit_price_per_share": terminal, "irr": irr,
                               "benchmark_annualized": comparison[horizon], "irr_minus_benchmark": relative}
    fair = eps * valuation_pe
    discounted = {"status": "ASSUMPTION_REQUIRED", "value_per_share": None}
    if base_fcfe is not None:
        expected_growth, discount, terminal_growth = (amount(case[key]) for key in ("fcfe_growth", "discount_rate",
                                                                                    "terminal_growth"))
        dcf_value = dcf(base_fcfe, expected_growth, discount, terminal_growth)
        implied = implied_growth(quote, base_fcfe, discount, terminal_growth)
        discounted = {"status": "MODELED_ASSUMPTION", "value_per_share": dcf_value,
                      "margin_of_safety": ONE - quote / dcf_value,
                      "implied_five_year_growth_at_quote": implied,
                      "implied_growth_status": "SOLVED" if implied is not None else "OUTSIDE_SEARCH_RANGE"}
    return {"pe_fair_value_per_share": fair, "pe_margin_of_safety": ONE - quote / fair, "dcf": discounted,
            "return_paths": paths}


def sensitivity_grid(grid, base_fcfe, growth):
    if grid is None or base_fcfe is None:
        return []
    discounts, terminals = grid["discount_rates"], grid["terminal_growth_rates"]
    if not isinstance(discounts, list) or not isinstance(terminals, list) or not (
        1 <= len(discounts) <= 12 and 1 <= len(terminals) <= 12
    ):
        raise ValueError("INVALID_DCF_SENSITIVITY_GRID")
    rows = []
    for discount in map(amount, discounts):
        for terminal in map(amount, terminals):
            valid = terminal > -ONE and discount > max(terminal, ZERO)
            rows.append({"discount": discount, "terminal_growth": terminal,
                         "value_per_share": dcf(base_fcfe, growth, discount, terminal) if valid else None,
                         "status": "MODELED" if valid else "INVALID_DISCOUNT_TERMINAL_PAIR"})
    return rows


def value_company(snapshot, plan, *, financials=None, now=None):
    now = now or datetime.now(timezone.utc)
    if type(plan.get("version")) is not int or plan["version"] != 1 or (
        not isinstance(plan.get("scenarios"), dict) or set(plan["scenarios"]) != set(CASES)
    ):
        raise ValueError("VALUATION_PLAN_AND_THREE_SCENARIOS_REQUIRED")
    at = timestamp(plan["valuation_at"])
    if at > now:
        raise ValueError("VALUATION_CUTOFF_IN_FUTURE")
    price, quarters = selected_facts(snapshot, plan, at)
    quote, currency = amount(price["value"]), price["currency"]
    cumulative = plan.get("earnings_basis") == CUMULATIVE_BASIS
    if cumulative:
        sources = cumulative_issuer_sources(financials, quarters, plan["symbol"], at.astimezone(CN).date())
        previous, annual, current = (amount(row["value"]) for row in quarters)
        ttm = annual + current - previous
        observed_earnings = {"ttm_basic_eps_proxy": ttm, "earnings_basis": CUMULATIVE_BASIS,
                             "issuer_eps_reports": sources, "source_validation": "TRANSCRIBED_EPS_TIED_TO_SNAPSHOT",
                             "earnings_period_end": quarters[-1]["period"]}
        historical = {"status": "NOT_PROVIDED"}
    else:
        ttm = sum(amount(row["value"]) for row in quarters)
        observed_earnings = {"ttm_basic_eps": ttm, "earnings_period_end": quarters[-1]["period"].split("..")[1]}
        historical = reported_cash_flow(financials, quarters, plan["symbol"], currency, at.astimezone(CN).date())
    eps = ttm + require_reason(plan["eps_adjustment"])
    base_fcfe = require_reason(plan["fcfe_per_share"]) if "fcfe_per_share" in plan else None
    if eps <= 0 or (base_fcfe is not None and base_fcfe <= 0):
        raise ValueError("POSITIVE_NORMALIZED_EARNINGS_AND_ASSUMED_FCFE_REQUIRED")
    comparison = benchmark_path(plan["benchmark"], currency)
    cases = {name: modeled_case(plan["scenarios"][name], eps, quote, base_fcfe, comparison) for name in CASES}
    impairment = amount(plan["permanent_earnings_impairment"])
    if not ZERO <= impairment <= ONE:
        raise ValueError("INVALID_PERMANENT_EARNINGS_IMPAIRMENT")
    stressed_price = cases["bear"]["return_paths"]["5"]["exit_price_per_share"] * (ONE - impairment)
    grid_growth = amount(plan["scenarios"]["base"]["fcfe_growth"]) if base_fcfe is not None else ZERO
    multiples = [case["pe_fair_value_per_share"] for case in cases.values()]
    dcfs = [case["dcf"]["value_per_share"] for case in cases.values() if case["dcf"]["value_per_share"] is not None]
    return {"version": 1, "model_version": CUMULATIVE_MODEL_VERSION if cumulative else MODEL_VERSION,
            "status": "ASSUMPTION_SCENARIOS",
            "symbol": plan["symbol"], "currency": currency, "valuation_at": at.isoformat(),
            "observed": {"quote": quote, "quote_evidence": price, "earnings_evidence": quarters,
                         "issuer_fcf_ttm": historical} | observed_earnings,
            "assumptions": plan, "model": {
                "normalized_eps": eps, "pe_on_normalized_eps": quote / eps,
                "pe_range_per_share": [min(multiples), max(multiples)],
                "dcf_range_per_share": [min(dcfs), max(dcfs)] if dcfs else None,
                "scenarios": cases,
                "dcf_sensitivity": sensitivity_grid(plan.get("sensitivity"), base_fcfe, grid_growth),
                "permanent_loss_stress": {"basis": "BEAR_YEAR_5_EXIT_EARNINGS_HAIRCUT_NO_PAYOUTS",
                                          "price_per_share": stressed_price,
                                          "price_loss_fraction": max(ZERO, ONE - stressed_price / quote)},
                "irr_timing": "365_DAY_ANNUAL_INTERVALS", "reverse_dcf_growth_search_range": ["-.99", "2"],
                "benchmark_basis": "ASSUMED_SAME_CURRENCY_BUY_AND_HOLD_TOTAL_RETURNS",
            }}


def report_from_sources(plan_raw, snapshot, metadata, financial_raw=None, *, now=None):
    financials = read_object(financial_raw) if financial_raw is not None else None
    report = value_company(snapshot, read_object(plan_raw), financials=financials, now=now)
    report["provenance"] = {
        "research": metadata, "plan_sha256": sha256(plan_raw).hexdigest(),
        "reported_financials_sha256": sha256(financial_raw).hexdigest() if financial_raw is not None else None,
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--research", type=Path, required=True)
    parser.add_argument("--reported-financials", type=Path)
    args = parser.parse_args()
    try:
        raw = args.plan.read_bytes()
        snapshot, metadata = read_snapshot(args.research)
        financial_raw = args.reported_financials.read_bytes() if args.reported_financials else None
        print(encode(report_from_sources(raw, snapshot, metadata, financial_raw)))
    except (OSError, TypeError, KeyError, ValueError, AttributeError, DecimalException, OverflowError) as exc:
        detail = str(exc)
        reason = detail if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", detail) else type(exc).__name__
        parser.exit(1, f"valuation failed: {reason}\n")


if __name__ == "__main__":
    main()
