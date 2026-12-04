from datetime import date
from decimal import Decimal

import pytest

from v1_2.exposure import analyze
from v1_2.fund_disclosures import FundHoldings, Holding
from v1_2.risk_policy import evaluate_policy, exact_drawdown


DAY = date(2026, 12, 1)
A = "LEI:5493006MHB84DD0ZWV18"
B = "LEI:549300S4KLFTLO7GSQ80"


@pytest.fixture
def report():
    fund = FundHoldings("VOO", DAY, DAY, "https://www.sec.gov/example", "synthetic", "NPORT_LONG_COMMON",
                        (Holding("A", A, "02079K305", Decimal(".4"), "US"),
                         Holding("B", B, "67066G104", Decimal(".4"), "US"),
                         Holding("Unknown", None, None, Decimal(".1"), "US")), {"DE": 1})
    return analyze({"VOO": ".5", "GOOGL": ".1", "__CASH__": ".4"},
                   {"VOO": fund}, DAY, 120, {A: "Communication Services"})


def test_policy_bounds_issuer_sector_and_equity_separately(report):
    policy = {"version": 1, "limits": {
        "max_issuer_weight": ".29", "min_cash_weight": ".35", "max_security_weight": ".55",
        "max_equity_weight": ".57", "sector_caps": {"Information Technology": ".31",
                                                    "Communication Services": ".31"},
    }}
    result = evaluate_policy(report, policy)
    checks = {entry["rule"]: entry for entry in result["checks"]}
    assert result["status"] == "BREACH"
    assert checks["max_issuer_weight"]["status"] == "BREACH"
    assert checks["max_issuer_weight"]["observed"] == Decimal(".30")
    assert checks["max_equity_weight"]["lower"] == Decimal(".55")
    assert checks["max_equity_weight"]["upper"] == Decimal(".60")
    assert checks["max_equity_weight"]["status"] == "UNKNOWN"
    assert checks["sector:Information Technology"]["status"] == "PASS"
    assert checks["sector:Communication Services"]["status"] == "UNKNOWN"
    assert checks["min_cash_weight"]["status"] == "PASS"
    assert checks["max_security_weight"]["observed"] == Decimal(".5")


def test_scenario_precedence_and_unknown_sector(report):
    policy = {"version": 1, "scenarios": {
        "world": {"equity": "-.2"},
        "overlap": {"equity": "-.2", "sectors": {"Communication Services": "-.3"},
                    "issuers": {A: "-.5"}},
    }}
    world, overlap = evaluate_policy(report, policy)["scenarios"]
    assert world["conditional_nav_move"] == {"lower": Decimal("-.120"), "upper": Decimal("-.110")}
    assert overlap["observed_contribution"] == Decimal("-.15")
    assert overlap["conditional_nav_move"] == {"lower": Decimal("-.26"), "upper": Decimal("-.20")}
    assert overlap["status"] == "PARTIAL"
    assert overlap["economic_nav_move"] is None


def test_confirmed_translation_uses_currency_totals_and_never_infers_manual_cash(report):
    scenario = {"version": 1, "scenarios": {"usd": {"fx": {"USD": "-.1"}}}}
    missing = evaluate_policy(report, scenario)["scenarios"][0]
    assert missing["status"] == "UNKNOWN"
    assert missing["conditional_nav_move"] is None
    confirmed = evaluate_policy(report, scenario, valuation_currency={"USD": ".7", "CNY": ".3"})["scenarios"][0]
    assert confirmed["observed_contribution"] == Decimal("-.07")
    assert confirmed["scope"] == "VALUATION_CURRENCY_TRANSLATION"
    assert confirmed["economic_nav_move"] is None


def test_tactical_theme_and_leverage_checks_stay_explicit(report):
    policy = {"version": 1, "limits": {"theme_caps": {"A_only": ".29"}, "max_tactical_weight": ".45",
                                      "require_no_account_leverage": True},
              "themes": {"A_only": [A]}, "tactical_symbols": ["VOO"]}
    missing = evaluate_policy(report, policy)
    checks = {entry["rule"]: entry for entry in missing["checks"]}
    assert checks["theme:A_only"]["status"] == "BREACH"
    assert checks["max_tactical_weight"]["status"] == "BREACH"
    assert checks["require_no_account_leverage"]["status"] == "UNKNOWN"
    verified = evaluate_policy(report, policy, account_leverage_evidence=True)
    assert verified["checks"][-1]["status"] == "PASS"


def test_drawdown_uses_exact_time_weighted_path():
    path = {"periods": [{"method": "EXACT_TWR", "return": ".1"}, {"method": "EXACT_TWR", "return": "-.2"},
                        {"method": "EXACT_TWR", "return": ".4"}]}
    assert exact_drawdown(path) == Decimal(".2")
    path["periods"][1]["method"] = "MODIFIED_DIETZ"
    assert exact_drawdown(path) is None


def test_history_must_close_at_identical_checkpoint():
    from v1_2.risk_policy import matched_drawdown

    evidence = {"checkpoint_at": "2026-12-01T10:30:00+00:00", "accounts_sha256": "one", "holdings_sha256": "two"}
    point = {"at": evidence["checkpoint_at"], "accounts_sha256": "one", "holdings_sha256": "two"}
    history = {"checkpoints": [point], "periods": [{"method": "EXACT_TWR", "return": "-.10"}]}
    assert matched_drawdown(history, evidence) == Decimal(".1")
    point["accounts_sha256"] = "different"
    assert matched_drawdown(history, evidence) is None


def test_conflicting_theme_shocks_are_rejected(report):
    policy = {"version": 1, "themes": {"semiconductor": [B], "ai": [B]},
              "scenarios": {"same_company": {"themes": {"ai": "-.3", "semiconductor": "-.4"}}}}
    with pytest.raises(ValueError, match="CONFLICTING_THEME_SHOCKS"):
        evaluate_policy(report, policy)



def test_non_sec_archive_cannot_crash_disclosure_loading(tmp_path):
    from v1_2.exposure import read_disclosures

    (tmp_path / "159915.txt").write_text("this entry is handled by the reviewed quarterly catalog")
    (tmp_path / "VOO.txt").write_text("invalid SEC submission")
    funds, errors = read_disclosures(tmp_path, DAY)
    assert funds["159915"].coverage == "QUARTERLY_TOP10"
    assert errors == {"VOO": "DISCLOSURE_INVALID"}


def test_fund_sector_shocks_bound_unclassified_stocks_without_double_counting():
    from v1_2.exposure import disclosure_report

    exposures = disclosure_report({"563360": ".4", "159915": ".4", "520500": ".2"}, DAY)
    policy = {"version": 1, "scenarios": {
        "manufacturing": {"sectors": {"CSRC:C": "-.2"}},
        "conflict": {"sectors": {"CSRC:C": "-.2", "BICS:Health Care": "-.1"}},
        "issuer_conflict": {"sectors": {"CSRC:C": "-.2"}, "issuers": {A: "-.3"}},
    }}
    scenarios = evaluate_policy(exposures, policy)["scenarios"]
    weights = exposures["fund_sector_classifications"]["CSRC"]["weights"]
    manufacturing = scenarios[0]
    observed = weights["C"] * Decimal("-.2")
    assert manufacturing["status"] == "PARTIAL"
    assert manufacturing["observed_contribution"] == observed
    assert manufacturing["conditional_nav_move"]["upper"] == observed
    expected_lower = (weights["C"] + 1 - sum(weights.values())) * Decimal("-.2")
    assert abs(manufacturing["conditional_nav_move"]["lower"] - expected_lower) < Decimal("1e-25")
    assert all(row["reason"] == "SECTOR_SHOCK_OVERLAP_UNVERIFIED" for row in scenarios[1:])
