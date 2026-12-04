from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest

from v1_2.research_snapshot import build_snapshot
from v1_2.valuation import dcf, implied_growth, value_company


CUTOFF = datetime.fromisoformat("2026-12-02T10:00:00+08:00")
PERIODS = ["2025-10-01..2025-12-31", "2026-01-01..2026-03-31", "2026-04-01..2026-06-30", "2026-07-01..2026-09-30"]
CAPTURED = datetime.fromisoformat("2026-12-01T09:30:00+08:00")


@pytest.fixture
def inputs():
    run = {"run_id": "synthetic", "symbol": "NVDA", "market": "US", "status": "complete", "finished_at": CAPTURED.isoformat(),
           "exit_code": 0, "gate": {"ok": True}, "test_scenario": False, "final_errors": []}
    report = {"run_id": "synthetic", "availability": "ready", "run_status": "complete", "report": "synthetic"}
    fields = [
        {"id": f"q{i}", "symbol": "NVDA", "market": "US", "field": "eps_basic_quarter",
         "currency": "USD", "unit": "美元/股", "source": "synthetic", "value": 2, "period": period,
         "as_of": "2026-11-15", "fetched_at": CAPTURED.isoformat()} for i, period in enumerate(PERIODS)
    ] + [{"id": "price", "field": "price", "symbol": "NVDA", "market": "US", "currency": "USD", "unit": "美元",
           "source": "synthetic", "period": "2026-11-30", "as_of": "2026-11-30",
           "fetched_at": CAPTURED.isoformat(), "value": 80}]
    evidence = {"run_id": "synthetic", "items": fields, "total": len(fields)}
    snapshot = build_snapshot(run, report, evidence, captured_at=CAPTURED)
    basic = {"earnings_growth": "0.1", "valuation_pe": "12", "exit_pe": "10", "payout_ratio": "0",
             "fcfe_growth": "0.1", "discount_rate": "0.1", "terminal_growth": "0"}
    plan = {"version": 1, "symbol": "NVDA", "valuation_at": CUTOFF.isoformat(), "price_evidence_id": "price",
            "earnings_evidence_ids": [f"q{i}" for i in range(4)], "share_basis_confirmed": True,
            "max_quote_age_days": 7, "eps_adjustment": {"value": 0, "reason": "Synthetic"},
            "fcfe_per_share": {"value": 5, "reason": "Synthetic"},
            "scenarios": {"bear": basic | {"earnings_growth": 0}, "base": basic,
                          "bull": basic | {"earnings_growth": "0.2"}},
            "benchmark": {"currency": "USD", "weights": {"VOO": ".7", "QQQM": ".3"},
                          "annual_returns": {"VOO": ".05", "QQQM": ".10"}},
            "permanent_earnings_impairment": ".5",
            "sensitivity": {"discount_rates": [".05", ".10"], "terminal_growth_rates": [".02", ".05"]}}
    return snapshot, plan


def test_model_uses_same_currency_earnings_and_timed_cashflows(inputs):
    result = value_company(*inputs, now=CUTOFF)
    assert result["observed"]["ttm_basic_eps"] == 8
    assert result["observed"]["quote"] == 80
    assert result["model"]["scenarios"]["base"]["pe_fair_value_per_share"] == 96
    assert result["model"]["scenarios"]["base"]["return_paths"]["5"]["irr"] == pytest.approx(0.1)
    assert result["model"]["scenarios"]["bear"]["return_paths"]["5"]["benchmark_annualized"] > Decimal(".05")
    assert result["model"]["permanent_loss_stress"]["price_loss_fraction"] == Decimal(".5")
    assert result["model"]["dcf_sensitivity"][0]["value_per_share"] is not None
    assert result["model"]["dcf_sensitivity"][1]["value_per_share"] is None


@pytest.mark.parametrize(("mutator", "error"), [
    (lambda rows: rows[0].update(field="eps_consensus_mean"), "VALUATION_EVIDENCE_FIELD_MISMATCH"),
    (lambda rows: rows[0].update(currency="HKD"), "VALUATION_EVIDENCE_UNIT_OR_CURRENCY_MISMATCH"),
    (lambda rows: rows[0].update(period="2025-09-01..2025-11-30"), "NONCONTIGUOUS_EARNINGS_QUARTERS"),
    (lambda rows: rows[0].update(fetched_at="2026-12-02T07:00:00+08:00"), "VALUATION_EVIDENCE_OUTSIDE_CUTOFF"),
    (lambda rows: rows[-1].update(period="2026-11-01"), "VALUATION_PRICE_STALE"),
])
def test_evidence_gates_prevent_silent_substitution(inputs, mutator, error):
    snapshot, plan = inputs
    mutator(snapshot["evidence"]["items"])
    with pytest.raises(ValueError, match=error):
        value_company(snapshot, plan, now=CUTOFF)


def test_dcf_and_reverse_dcf_tie_out():
    args = tuple(map(Decimal, ("5", ".10", ".12", ".03")))
    value = dcf(*args)
    assert abs(implied_growth(value, args[0], args[2], args[3]) - args[1]) < Decimal(".00000001")
    assert implied_growth(Decimal("1000000"), args[0], args[2], args[3]) is None


def test_reported_fcf_is_a_reference_not_automatically_the_model_base(inputs):
    snapshot, plan = inputs
    issuer = {"version": 1, "symbol": "NVDA", "currency": "USD", "basis": "ISSUER_NON_GAAP_FCF",
              "quarters": [{"period": period, "publication_date": "2026-11-15", "source": "https://example.org/filing",
                            "basic_eps": 2, "free_cash_flow_millions": 100} for period in PERIODS]}
    result = value_company(snapshot, plan, financials=issuer, now=CUTOFF)
    assert result["observed"]["issuer_fcf_ttm"]["value_millions"] == 400
    other = deepcopy(plan)
    del other["fcfe_per_share"]
    result = value_company(snapshot, other, financials=issuer, now=CUTOFF)
    assert result["model"]["scenarios"]["base"]["dcf"]["status"] == "ASSUMPTION_REQUIRED"
    assert result["model"]["scenarios"]["base"]["dcf"]["value_per_share"] is None
    issuer["quarters"][0]["basic_eps"] = 3
    with pytest.raises(ValueError, match="ISSUER_EPS_TIE_OUT_MISMATCH"):
        value_company(snapshot, plan, financials=issuer, now=CUTOFF)


def test_irr_includes_shareholder_payout_in_each_year(inputs):
    snapshot, plan = inputs
    plan["scenarios"]["base"].update(earnings_growth=0, payout_ratio=".125")
    result = value_company(snapshot, plan, now=CUTOFF)
    returns = result["model"]["scenarios"]["base"]["return_paths"]
    assert all(path["irr"] == pytest.approx(0.0125) for path in returns.values())


def test_cumulative_eps_is_a_separate_proxy_with_issuer_and_period_tie_out(inputs):
    from v1_2.valuation import CUMULATIVE_BASIS

    snapshot, plan = inputs
    symbol = "601899"
    snapshot["manifest"].update(symbol=symbol, market="CN")
    snapshot["metadata"].update(symbol=symbol, market="CN")
    periods = ("2025-09-30", "2025-12-31", "2026-09-30")
    values = ("1.425", "1.95", "2.163")
    for row in snapshot["evidence"]["items"]:
        row.update(symbol=symbol, market="SH", currency="CNY", unit="元/股")
    for row, period, value in zip(snapshot["evidence"]["items"], periods, values):
        row.update(field="eps_basic_cum", period=period, value=value)
    plan.update(symbol=symbol, earnings_basis=CUMULATIVE_BASIS, earnings_evidence_ids=["q2", "q0", "q1"])
    plan["benchmark"]["currency"] = "CNY"
    documents = [
        {"period": period, "publication_date": publication, "basic_eps_cum": value,
         "pdf_page": 2, "source": f"https://www1.hkexnews.hk/{period}.pdf", "sha256": "a" * 64}
        for period, publication, value in zip(periods, ("2025-10-17", "2026-04-27", "2026-10-23"), values)
    ]
    issuer = {"version": 1, "symbol": symbol, "currency": "CNY", "basis": "ISSUER_CUMULATIVE_BASIC_EPS",
              "reports": documents}

    result = value_company(snapshot, plan, financials=issuer, now=CUTOFF)
    assert result["model_version"] == "equity-valuation-2"
    assert result["observed"]["ttm_basic_eps_proxy"] == Decimal("2.688")
    assert "ttm_basic_eps" not in result["observed"]
    assert result["observed"]["issuer_eps_reports"] == documents
    with pytest.raises(ValueError, match="ISSUER_CUMULATIVE_EPS_EVIDENCE_REQUIRED"):
        value_company(snapshot, plan, now=CUTOFF)
    with pytest.raises(ValueError, match="ISSUER_EPS_TIE_OUT_MISMATCH"):
        incorrect = issuer | {"reports": documents[:-1] + [documents[-1] | {"basic_eps_cum": 2}]}
        value_company(snapshot, plan, financials=incorrect, now=CUTOFF)
    snapshot["evidence"]["items"][0]["period"] = "2025-06-30"
    with pytest.raises(ValueError, match="CUMULATIVE_EPS_PERIOD_MISMATCH"):
        value_company(snapshot, plan, financials=issuer, now=CUTOFF)
