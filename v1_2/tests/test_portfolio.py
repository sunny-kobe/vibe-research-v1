from datetime import datetime
import json

from v1_2.calendar import CN
from v1_2.portfolio import reconcile
from v1_2.strategy import funding, load_config


def dump(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def holdings():
    return {"today": "2026-12-01", "method": "average", "issues": [], "legacy": [],
            "holdings": [{"symbol": "VOO", "shares": 2.5}, {"symbol": "00700.HK", "shares": 100}],
            "trades": [{"date": "2026-11-30"}]}


def test_upstream_aggregate_checks_snapshot_date_and_incomplete_rows(tmp_path):
    path = tmp_path / "synthetic-holdings.json"
    view = holdings()
    dump(path, view)
    positions = {"VOO": "2.5000000001", "00700.HK": 100, "159915": 0}
    as_of = datetime(2026, 12, 1, 10, tzinfo=CN).date()
    assert reconcile(path, positions, as_of)["status"] == "MATCHED"
    assert reconcile(path, {"VOO": 2.5}, as_of)["reasons"] == ["HOLDINGS_QUANTITIES_MISMATCH"]
    view["today"] = "2026-11-29"
    view["legacy"] = [{"state": "conflict"}]
    dump(path, view)
    assert reconcile(path, positions, as_of)["reasons"] == [
        "HOLDINGS_VIEW_DATE_MISMATCH", "FUTURE_TRADE_IN_HOLDINGS", "UPSTREAM_HOLDINGS_UNRESOLVED"]
    view["holdings"].append(view["holdings"][0])
    dump(path, view)
    assert reconcile(path, positions, as_of)["status"] == "UNKNOWN"


def test_funding_requires_exact_holdings_snapshot_and_separate_cash_evidence(tmp_path):
    holdings_path = tmp_path / "synthetic-holdings.json"
    ledger_path = tmp_path / "synthetic-ledger.json"
    view = holdings()
    dump(holdings_path, view)
    now = datetime(2026, 12, 1, 10, tzinfo=CN)
    cfg = load_config()
    cfg["mode"] = "enabled"
    data = {"confirmed": True, "confirmed_at": now.isoformat(), "currency": "CNY",
            "cash_cny": 100_000, "pending_cny": 0, "remaining_loss_budget_cny": 500,
            "global_nav_cny": 200_000, "global_equity_cny": 40_000, "open_risk_cny": 0,
            "remaining_theme_budget_cny": 10_000, "global_book_complete": True, "leverage": False,
            "fills": [], "positions": {"VOO": 2.5, "00700.HK": 100}}
    dump(ledger_path, data)
    args = (ledger_path, "159915", cfg, now, 4000, 150)
    assert funding(*args)["reasons"] == ["UPSTREAM_HOLDINGS_VIEW_REQUIRED"]
    result = funding(*args, holdings_path)
    assert result["reasons"] == ["HOLDINGS_SNAPSHOT_NOT_CONFIRMED"]
    data["upstream_holdings_sha256"] = result["positions_evidence"]["holdings_sha256"]
    dump(ledger_path, data)
    assert funding(*args, holdings_path)["reasons"] == ["ACCOUNT_SNAPSHOT_REQUIRED"]
    cfg["mode"] = "shadow"
    assert funding(*args, holdings_path)["account_evidence"]["status"] == "MANUAL_ONLY"
    cfg["mode"] = "enabled"
    view["trades"].append({"date": "2026-12-01"})
    dump(holdings_path, view)
    assert funding(*args, holdings_path)["reasons"] == ["HOLDINGS_SNAPSHOT_NOT_CONFIRMED"]
    del data["pending_cny"]
    dump(ledger_path, data)
    assert funding(*args, holdings_path)["status"] == "PENDING_VERIFICATION"
