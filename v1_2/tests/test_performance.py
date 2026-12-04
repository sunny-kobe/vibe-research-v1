from datetime import datetime
from decimal import Decimal

import pytest

from v1_2.performance import Checkpoint, Flow, build_report


def dt(day):
    return datetime.fromisoformat(day + "T15:00:00+08:00")


def point(day, nav, **cash):
    return Checkpoint(dt(day), Decimal(nav), {
        (account, "CNY"): Decimal(value) for account, value in cash.items()
    }, {"CNY": Decimal(1)})


def flow(ident, day, kind, amount, account="broker", pair=None):
    return Flow(ident, dt(day), account, "CNY", kind, Decimal(amount), pair, Decimal(1))


def test_exact_twr_excludes_deposit_and_internal_transfers():
    points = [point("2025-01-01", "100", broker=10, bank=0),
              point("2025-07-01", "160", broker=40, bank=20),
              point("2026-01-01", "176", broker=40, bank=20)]
    flows = [flow("deposit", "2025-07-01", "deposit", "50"),
             flow("out", "2025-07-01", "transfer_out", "-20", pair="paired"),
             flow("in", "2025-07-01", "transfer_in", "20", account="bank", pair="paired")]
    report = build_report(points, flows, {"broker", "bank"})
    assert report["twr"] == Decimal("0.21")
    assert report["net_external_cny"] == 50
    assert report["gain_cny"] == 26
    assert report["xirr_annualized"] is not None


def test_off_checkpoint_flow_is_dietz_only_with_positive_weighted_capital():
    points = [point("2025-01-01", "100", broker=0), point("2025-01-03", "175", broker=50)]
    report = build_report(points, [flow("deposit", "2025-01-02", "deposit", "50")], {"broker"})
    assert report["twr"] is None
    assert report["linked_modified_dietz"] == Decimal("0.2")
    assert report["periods"][0]["method"] == "MODIFIED_DIETZ"


def test_one_year_xirr_without_investor_flows():
    points = [point("2025-01-01", "100", broker=0), point("2026-01-01", "110", broker=0)]
    report = build_report(points, [], {"broker"})
    assert report["twr"] == Decimal("0.10")
    assert report["xirr_annualized"] == pytest.approx(0.10)


def test_reconciliation_checks_native_cash_and_account_not_just_net():
    points = [point("2025-01-01", "100", broker=10, bank=0), point("2025-01-03", "100", broker=0, bank=10)]
    with pytest.raises(ValueError, match="CASH_RECONCILIATION_MISMATCH"):
        build_report(points, [], {"broker", "bank"})
    with pytest.raises(ValueError, match="CASH_MOVEMENT_UNPAIRED"):
        build_report(points, [flow("out", "2025-01-02", "transfer_out", "-10", pair="missing")],
                     {"broker", "bank"})


def test_fx_and_fee_are_internal_and_reconciled():
    start, end = dt("2025-01-01"), dt("2026-01-01")
    points = [
        Checkpoint(start, Decimal(100), {("broker", "USD"): Decimal(10)}, {"USD": Decimal(10), "CNY": Decimal(1)}),
        Checkpoint(end, Decimal(99), {("broker", "CNY"): Decimal(99)}, {"USD": Decimal(10), "CNY": Decimal(1)}),
    ]
    flows = [Flow("out", end, "broker", "USD", "fx_out", Decimal(-10), "conversion", None),
             Flow("in", end, "broker", "CNY", "fx_in", Decimal(100), "conversion", None),
             flow("expense", "2026-01-01", "fee", "-1")]
    report = build_report(points, flows, {"broker"})
    assert report["twr"] == Decimal("-0.01")
    assert report["net_external_cny"] == 0


def test_nonconventional_investor_flows_do_not_publish_an_arbitrary_xirr():
    points = [point("2025-01-01", "100", broker=100),
              point("2025-04-01", "50", broker=50),
              point("2025-09-01", "250", broker=250),
              point("2026-01-01", "250", broker=250)]
    flows = [flow("withdraw", "2025-04-01", "withdraw", "-150"),
             flow("deposit", "2025-09-01", "deposit", "200"),
             flow("profit", "2025-04-01", "income", "100")]
    report = build_report(points, flows, {"broker"})
    assert report["twr"] == Decimal("1.00")
    assert report["xirr_annualized"] is None
    assert report["xirr_status"] == "NONCONVENTIONAL_FLOWS"


def test_performance_cli_on_archived_account_evidence_and_bound_journal(tmp_path):
    import csv
    from hashlib import sha256
    import json
    import subprocess
    import sys

    def dump(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")
        return sha256(path.read_bytes()).hexdigest()

    rows = []
    for i, day in enumerate(("2025-01-01", "2026-01-01")):
        at = dt(day).isoformat()
        view, snapshot, ledger = (tmp_path / f"{name}-{i}.json" for name in ("view", "snapshot", "ledger"))
        view_sha = dump(view, {"today": day, "method": "average", "trades": [], "issues": [],
                               "legacy": [], "holdings": []})
        record = {"as_of": at, "source_ref": "synthetic-account-statement"}
        cash = {"HKD": {"total": 1000, "available": 1000}}
        if i == 0:
            cash["USD"] = {"total": 1000, "available": 1000}
        snapshot_sha = dump(snapshot, {
            "version": 1, "accounts": {"bank": {**record, "long_only": True, "cash": cash, "positions": {}}},
            "marks": {}, "fx_cny_per_unit": {"USD": {**record, "rate": 7}, "HKD": {**record, "rate": "0.9"}},
        })
        dump(ledger, {"confirmed": True, "confirmed_at": at, "currency": "CNY", "positions": {},
                      "global_book_complete": True, "leverage": False, "account_scope": {"bank": "bank"},
                      "account_snapshot_sha256": snapshot_sha, "upstream_holdings_sha256": view_sha})
        rows.append({"at": at, "ledger": ledger.name, "holdings_view": view.name, "accounts_snapshot": snapshot.name})

    journal = tmp_path / "cash.csv"
    fields = ["id", "at", "account", "currency", "kind", "amount", "pair", "source_ref",
              "fx_cny_per_unit", "fx_as_of", "fx_source_ref"]
    with journal.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(fields)
        writer.writerow(["one", rows[1]["at"], "bank", "USD", "withdraw", "-1000", "",
                         "synthetic-transfer", "7", rows[1]["at"], "synthetic-fx"])

    manifest = tmp_path / "history.json"
    payload = {"version": 1, "journal_confirmed": True, "cash_journal": journal.name,
               "cash_journal_sha256": sha256(journal.read_bytes()).hexdigest(), "checkpoints": rows}
    dump(manifest, payload)
    cmd = [sys.executable, "-m", "v1_2.performance", str(manifest)]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
    report = json.loads(result.stdout)
    assert report["status"] == "RECONCILED"
    assert Decimal(report["twr"]) == 0
    assert Decimal(report["net_external_cny"]) == -7000
    assert [Decimal(row["nav_cny"]) for row in report["checkpoints"]] == [7900, 900]
    assert report["xirr_annualized"] == pytest.approx(0)
    assert "synthetic-transfer" not in result.stdout

    point = tmp_path / "final-checkpoint.json"
    dump(point, rows[-1])
    risk_policy = tmp_path / "risk-policy.json"
    dump(risk_policy, {"version": 1, "limits": {"require_no_account_leverage": True, "max_drawdown": ".01"},
                       "scenarios": {"hkd": {"fx": {"HKD": "-.10"}}, "world": {"equity": "-.20"}}})
    risk_cmd = [sys.executable, "-m", "v1_2.exposure", "--checkpoint", str(point),
                "--risk-policy", str(risk_policy), "--performance-history", str(manifest)]
    risk_report = json.loads(subprocess.run(risk_cmd, capture_output=True, text=True,
                                           check=True, timeout=10).stdout)["risk_policy"]
    assert risk_report["status"] == "PASS"
    assert risk_report["drawdown_evidence"] == "VERIFIED"
    assert [row["status"] for row in risk_report["checks"]] == ["PASS", "PASS"]
    assert Decimal(risk_report["checks"][0]["observed"]) == 0
    assert Decimal(risk_report["scenarios"][0]["observed_contribution"]) == Decimal("-.10")
    assert Decimal(risk_report["scenarios"][1]["observed_contribution"]) == 0

    original = journal.read_text()
    journal.write_text(original.replace("-1000", "-999"))
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout)["reason"] == "CASH_JOURNAL_FINGERPRINT_MISMATCH"

    risk_report = json.loads(subprocess.run(risk_cmd, capture_output=True, text=True,
                                           check=True, timeout=10).stdout)["risk_policy"]
    assert risk_report["status"] == "UNKNOWN"
    assert risk_report["drawdown_evidence"] == "HISTORY_UNAVAILABLE_OR_UNRECONCILED"

    payload["cash_journal_sha256"] = sha256(journal.read_bytes()).hexdigest()
    dump(manifest, payload)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"status": "UNRECONCILED", "reason": "CASH_RECONCILIATION_MISMATCH"}


def test_in_transit_transfer_remains_unreconciled():
    start = point("2025-01-01", "100", broker=10, bank=0)
    middle = point("2025-01-02", "90", broker=0, bank=0)
    end = point("2025-01-03", "100", broker=0, bank=10)
    flows = [flow("out", "2025-01-02", "transfer_out", "-10", pair="transfer"),
             flow("in", "2025-01-03", "transfer_in", "10", account="bank", pair="transfer")]
    with pytest.raises(ValueError, match="CASH_PAIR_ACROSS_CHECKPOINTS"):
        build_report([start, middle, end], flows, {"broker", "bank"})


def test_foreign_flow_at_checkpoint_must_use_same_valuation_fx():
    start = point("2025-01-01", "100", broker=100)
    end = Checkpoint(dt("2026-01-01"), Decimal(170),
                     {("broker", "CNY"): Decimal(100), ("broker", "USD"): Decimal(10)},
                     {"CNY": Decimal(1), "USD": Decimal(7)})
    entry = Flow("one", end.at, "broker", "USD", "deposit", Decimal(10), None, Decimal(8))
    with pytest.raises(ValueError, match="EXTERNAL_FLOW_CHECKPOINT_FX_MISMATCH"):
        build_report([start, end], [entry], {"broker"})


def test_daily_risk_uses_checkpoint_returns_and_checks_trading_session_spacing():
    # Friday, Monday, Tuesday are consecutive sessions across a weekend.
    points = [point("2026-11-27", "100", broker=10),
              point("2026-11-30", "160", broker=60),
              point("2026-12-01", "128", broker=60)]
    deposit = flow("deposit", "2026-11-30", "deposit", "50")
    report = build_report(points, [deposit], {"broker"}, include_xirr=False)
    risk = report["historical_risk"]
    assert risk["max_drawdown"] == Decimal(".2")
    assert risk["observations"] == 2
    assert risk["annualized_volatility"] == (Decimal(".045") * 252).sqrt()
    assert risk["volatility_basis"] == "EXACT_TWR_CN_SESSION_SAMPLING_252"

    points[-1] = point("2026-12-02", "128", broker=60)
    sparse = build_report(points, [deposit], {"broker"}, include_xirr=False)["historical_risk"]
    assert sparse["max_drawdown"] == Decimal(".2")
    assert sparse["annualized_volatility"] is None
    assert sparse["volatility_status"] == "CONSECUTIVE_CN_SESSIONS_REQUIRED"
