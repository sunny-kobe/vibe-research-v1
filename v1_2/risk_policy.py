"""Portfolio allocation limits and conditional shock scenarios."""
from csv import Error as CsvError
from decimal import Decimal, DecimalException

from .accounts import CURRENCIES, amount

ZERO = Decimal(0)
ONE = Decimal(1)
LIMITS = {
    "min_cash_weight", "max_equity_weight", "max_security_weight", "max_issuer_weight",
    "sector_caps", "theme_caps", "max_tactical_weight", "require_no_account_leverage", "max_drawdown",
}


def fraction(raw, low=ZERO, high=ONE):
    value = amount(raw)
    if not low <= value <= high:
        raise ValueError("RISK_FRACTION_OUT_OF_RANGE")
    return value


def weight_check(rule, raw_limit, lower=None, upper=None, *, floor=False):
    limit = fraction(raw_limit)
    if lower is None or upper is None:
        status = "UNKNOWN"
    elif (upper < limit if floor else lower > limit):
        status = "BREACH"
    elif (lower >= limit if floor else upper <= limit):
        status = "PASS"
    else:
        status = "UNKNOWN"
    return {"rule": rule, "status": status, "direction": "MIN" if floor else "MAX", "limit": limit,
            "observed": lower, "lower": lower, "upper": upper}


def exact_drawdown(performance):
    periods = performance.get("periods", [])
    value = peak = ONE
    drawdown = ZERO
    if not periods:
        return None
    for row in periods:
        if row.get("method") != "EXACT_TWR" or row.get("return") is None:
            return None
        change = amount(row["return"])
        if change < -ONE:
            return None
        value *= ONE + change
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    return drawdown


def matched_drawdown(performance, evidence):
    checkpoints = performance.get("checkpoints", [])
    if not checkpoints:
        return None
    final = checkpoints[-1]
    if final.get("at") != evidence.get("checkpoint_at") or any(
        not evidence.get(key) or final.get(key) != evidence[key]
        for key in ("accounts_sha256", "holdings_sha256")
    ):
        return None
    return exact_drawdown(performance)


def review_drawdown(history, max_age, now, evidence):
    if history is None:
        return None, "HISTORY_NOT_PROVIDED"

    from .performance import load_report

    try:
        drawdown = matched_drawdown(load_report(history, max_age, now), evidence)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, DecimalException, CsvError):
        return None, "HISTORY_UNAVAILABLE_OR_UNRECONCILED"
    return drawdown, "VERIFIED" if drawdown is not None else "MATCHED_EXACT_TWR_REQUIRED"


def equity_scenario(case, issuers, sector_shocks, issuer_shocks, unidentified_equity, unexplained_assets):
    default = fraction(case.get("equity", 0), -ONE)
    broad = [default, *sector_shocks.values()]
    all_shocks = [*broad, *issuer_shocks.values()]
    lower = upper = observed = ZERO
    for row in issuers:
        weight = amount(row["total_weight"])
        if row["issuer"] in issuer_shocks:
            lo = hi = issuer_shocks[row["issuer"]]
        elif row.get("sector"):
            lo = hi = sector_shocks.get(row["sector"], default)
        else:
            lo, hi = min(broad), max(broad)
        lower += weight * lo
        upper += weight * hi
        if lo == hi:
            observed += weight * lo
    for weight, shocks in ((unidentified_equity, all_shocks), (unexplained_assets, [ZERO, *all_shocks])):
        lo, hi = min(shocks), max(shocks)
        lower += weight * lo
        upper += weight * hi
        if lo == hi:
            observed += weight * lo
    return {"scope": "LONG_NAV_ALLOCATION", "status": "MODELED" if lower == upper else "PARTIAL",
            "observed_contribution": observed, "conditional_nav_move": {"lower": lower, "upper": upper},
            "economic_nav_move": None}


def fund_sector_scenario(case, report, sector_shocks):
    taxonomies = {key.partition(":")[0] for key in sector_shocks}
    if (len(taxonomies) != 1 or case.get("issuers") or case.get("themes")
            or any(not key.partition(":")[2].strip() for key in sector_shocks)):
        return {"scope": "FUND_SECTOR_NAV_ALLOCATION", "status": "UNKNOWN",
                "reason": "SECTOR_SHOCK_OVERLAP_UNVERIFIED", "observed_contribution": None,
                "conditional_nav_move": None, "economic_nav_move": None}
    taxonomy, = taxonomies
    classification = report.get("fund_sector_classifications", {}).get(taxonomy, {})
    weights = {key: amount(value) for key, value in classification.get("weights", {}).items()}
    default = fraction(case.get("equity", 0), -ONE)
    observed = sum(weight * sector_shocks.get(f"{taxonomy}:{name}", default) for name, weight in weights.items())
    classified = sum(weights.values())
    known_equity = amount(report["known_equity_weight"])
    unclassified_equity = max(ZERO, known_equity - classified)
    residual = max(ZERO, ONE - amount(report["cash_weight"]) - max(known_equity, classified))
    shocks = [default, *sector_shocks.values()]
    lower = observed + unclassified_equity * min(shocks) + residual * min(ZERO, *shocks)
    upper = observed + unclassified_equity * max(shocks) + residual * max(ZERO, *shocks)
    return {"scope": "FUND_SECTOR_NAV_ALLOCATION", "taxonomy": taxonomy,
            "status": "MODELED" if lower == upper else "PARTIAL",
            "observed_contribution": observed, "classified_weight": classified,
            "conditional_nav_move": {"lower": lower, "upper": upper}, "economic_nav_move": None}


def scenario_result(case, themes, report, valuation_currency, unidentified_equity, unexplained_assets):
    if not isinstance(case, dict) or not case or set(case) - {"equity", "sectors", "issuers", "themes", "fx"}:
        raise ValueError("INVALID_RISK_SCENARIO")
    if "fx" in case:
        if set(case) != {"fx"} or not isinstance(case["fx"], dict) or not case["fx"] or (
            set(case["fx"]) - (CURRENCIES - {"CNY"})
        ):
            raise ValueError("INVALID_FX_TRANSLATION_SCENARIO")
        shocks = {key: fraction(raw, -ONE) for key, raw in case["fx"].items()}
        if valuation_currency is None:
            return {"scope": "VALUATION_CURRENCY_TRANSLATION", "status": "UNKNOWN",
                    "reason": "VALUATION_CURRENCY_EVIDENCE_REQUIRED", "observed_contribution": None,
                    "conditional_nav_move": None, "economic_nav_move": None}
        move = sum(weight * shocks.get(currency, ZERO) for currency, weight in valuation_currency.items())
        return {"scope": "VALUATION_CURRENCY_TRANSLATION", "status": "MODELED", "observed_contribution": move,
                "conditional_nav_move": {"lower": move, "upper": move}, "economic_nav_move": None}

    # A specific issuer replaces the general or sector shock. Theme rules
    # contribute issuer shocks, with conflicts surfaced before calculation.
    sector_shocks = {key: fraction(raw, -ONE) for key, raw in case.get("sectors", {}).items()}
    if any(key.partition(":")[0] in {"CSRC", "BICS"} for key in sector_shocks):
        return fund_sector_scenario(case, report, sector_shocks)
    issuer_shocks = {}
    for name, raw in case.get("themes", {}).items():
        if name not in themes:
            raise ValueError("UNKNOWN_RISK_THEME")
        shock = fraction(raw, -ONE)
        for issuer in themes[name]:
            if issuer in issuer_shocks and issuer_shocks[issuer] != shock:
                raise ValueError("CONFLICTING_THEME_SHOCKS")
            issuer_shocks[issuer] = shock
    aliases = report.get("issuer_aliases", {})
    explicit = {}
    for key, raw in case.get("issuers", {}).items():
        issuer = aliases.get(key, key)
        shock = fraction(raw, -ONE)
        if issuer in explicit and explicit[issuer] != shock:
            raise ValueError("CONFLICTING_ISSUER_SHOCKS")
        explicit[issuer] = shock
    issuer_shocks.update(explicit)
    return equity_scenario(case, report["issuers"], sector_shocks, issuer_shocks,
                           unidentified_equity, unexplained_assets)


def evaluate_policy(report, policy, *, valuation_currency=None, account_leverage_evidence=False, drawdown=None,
                    tactical_weight=None):
    if not isinstance(policy, dict) or type(policy.get("version")) is not int or policy["version"] != 1 or (
        set(policy) - {"version", "limits", "themes", "tactical_symbols", "scenarios"}
    ):
        raise ValueError("INVALID_RISK_POLICY")
    limits, themes, scenarios = (policy.get(key, {}) for key in ("limits", "themes", "scenarios"))
    if not all(isinstance(item, dict) for item in (limits, themes, scenarios)) or set(limits) - LIMITS:
        raise ValueError("INVALID_RISK_POLICY_FIELDS")
    for members in themes.values():
        if not isinstance(members, list) or not members or any(not isinstance(member, str) or not member
                                                               for member in members):
            raise ValueError("INVALID_RISK_THEME")
    aliases = report.get("issuer_aliases", {})
    themes = {name: sorted({aliases.get(member, member) for member in members}) for name, members in themes.items()}
    if valuation_currency is not None:
        valuation_currency = {name: fraction(weight) for name, weight in valuation_currency.items()}
        if sum(valuation_currency.values()) != ONE or set(valuation_currency) - CURRENCIES:
            raise ValueError("INVALID_VALUATION_CURRENCY_WEIGHTS")

    positions = {symbol: amount(weight) for symbol, weight in report["security_weights"].items()}
    issuers = {row["issuer"]: amount(row["total_weight"]) for row in report["issuers"]}
    equity = amount(report["known_equity_weight"])
    cash = amount(report["cash_weight"])
    unexplained_assets = max(ZERO, ONE - cash - equity)
    unidentified_equity = max(ZERO, equity - sum(issuers.values()))
    unallocated = unexplained_assets + unidentified_equity
    sector_unknown = max(ZERO, amount(report["sector_unclassified_weight"]))
    max_issuer = max(issuers.values(), default=ZERO)
    max_security = max(positions.values(), default=ZERO)
    bounds = {
        "min_cash_weight": (cash, cash), "max_equity_weight": (equity, equity + unexplained_assets),
        "max_security_weight": (max_security, max_security),
        "max_issuer_weight": (max_issuer, max_issuer + unallocated),
        "max_drawdown": (drawdown, drawdown),
    }
    checks = [weight_check(key, limits[key], *pair, floor=key == "min_cash_weight")
              for key, pair in bounds.items() if key in limits]
    for kind in ("sector", "theme"):
        for name, limit in limits.get(f"{kind}_caps", {}).items():
            if kind == "sector":
                taxonomy, _, industry = name.partition(":")
                if taxonomy in {"CSRC", "BICS"} and industry:
                    scoped = report.get("fund_sector_classifications", {}).get(taxonomy, {})
                    lower = amount(scoped.get("weights", {}).get(industry, 0))
                    upper = lower + amount(scoped.get("unclassified_weight", ONE - cash))
                else:
                    lower = amount(report["sector_weights"].get(name, 0))
                    upper = lower + sector_unknown
            else:
                if name not in themes:
                    raise ValueError("UNKNOWN_RISK_THEME")
                lower = sum(issuers.get(issuer, ZERO) for issuer in set(themes[name]))
                upper = lower + unallocated
            checks.append(weight_check(f"{kind}:{name}", limit, lower, upper))

    if "max_tactical_weight" in limits:
        tactical = policy.get("tactical_symbols")
        if tactical is not None and (not isinstance(tactical, list)
                                     or any(not isinstance(symbol, str) or symbol not in positions for symbol in tactical)):
            raise ValueError("INVALID_TACTICAL_SYMBOLS")
        used = sum(positions[symbol] for symbol in set(tactical)) if tactical is not None else None
        if tactical_weight is not None:
            used = fraction(tactical_weight)
        checks.append(weight_check("max_tactical_weight", limits["max_tactical_weight"], used, used))
    if "require_no_account_leverage" in limits:
        if limits["require_no_account_leverage"] is not True:
            raise ValueError("OMIT_DISABLED_ACCOUNT_LEVERAGE_LIMIT")
        checks.append({"rule": "require_no_account_leverage", "scope": "RECONCILED_ACCOUNTS_ONLY",
                       "status": "PASS" if account_leverage_evidence else "UNKNOWN"})

    scenario_rows = [{"name": name, **scenario_result(case, themes, report, valuation_currency,
                                                       unidentified_equity, unexplained_assets)}
                     for name, case in scenarios.items()]
    statuses = {row["status"] for row in checks}
    status = ("BREACH" if "BREACH" in statuses else "UNKNOWN" if "UNKNOWN" in statuses
              else "PASS" if checks else "NOT_CONFIGURED")
    return {"status": status, "scope": "AS_OF_NAV_ALLOCATION", "checks": checks, "scenarios": scenario_rows,
            "unidentified_equity_weight": unidentified_equity, "unexplained_asset_weight": unexplained_assets,
            "embedded_economic_exposure": "UNMODELED"}
