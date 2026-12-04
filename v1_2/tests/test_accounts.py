from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from v1_2.accounts import value_snapshot
from v1_2.calendar import CN
from v1_2.strategy import funding, load_config


NOW = datetime(2026, 12, 1, 10, tzinfo=CN)
SCOPE = {"order": "broker", "hk": "broker", "savings": "bank"}
POSITIONS = {"VOO": 2.5, "00700.HK": 100}


def write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def book(tmp_path):
    record = {"as_of": NOW.isoformat(), "source_ref": "synthetic"}
    snapshot = {
        "version": 1,
        "accounts": {
            "order": {**record, "long_only": True, "cash": {"CNY": {"total": "25000", "available": "23000"}},
                      "positions": {"VOO": "2.5"}},
            "hk": {**record, "long_only": True, "cash": {"HKD": {"total": "2000", "available": "2000"}},
                   "positions": {"00700.HK": 100}},
            "savings": {**record, "long_only": True, "cash": {
                "CNY": {"total": "40000", "available": "40000"}, "USD": {"total": "1000", "available": "1000"}
            }, "positions": {}},
        },
        "marks": {"VOO": {**record, "price": "400", "currency": "USD"},
                  "00700.HK": {**record, "price": "30", "currency": "HKD"}},
        "fx_cny_per_unit": {"USD": {**record, "rate": "7"}, "HKD": {**record, "rate": "0.92"}},
    }
    view = {
        "today": NOW.date().isoformat(), "method": "average", "legacy": [], "issues": [],
        "holdings": [{"symbol": "VOO", "shares": 2.5}, {"symbol": "00700.HK", "shares": 100}],
        "trades": [
            {"id": "one", "account": "order", "symbol": "VOO", "type": "buy", "shares": 2.5},
            {"id": "two", "account": "hk", "symbol": "00700.HK", "type": "opening", "shares": 100},
        ],
    }
    for trade in view["trades"]:
        trade.update(date="2026-11-30", created_at="2026-11-30T10:00:00+08:00")
    return snapshot, view, tmp_path


def test_scoped_cny_values_derive_from_reconciled_positions(book):
    snap, view, root = book
    snap_path, view_path = root / "account.json", root / "view.json"
    write(snap_path, snap)
    evidence, values = value_snapshot(snap_path, view_path, write(view_path, view), SCOPE, "order", POSITIONS,
                                      NOW - timedelta(hours=24), NOW)
    assert evidence["status"] == "RECONCILED"
    assert values == {"available_cny": Decimal(23000), "cash_cny": Decimal(73840),
                      "securities_cny": Decimal(9760), "nav_cny": Decimal(83600)}
    assert "synthetic" not in str(evidence)


@pytest.mark.parametrize("section,key", [("accounts", "hk"), ("marks", "VOO"), ("fx_cny_per_unit", "USD")])
def test_snapshot_requires_one_common_evidence_time(book, section, key):
    snap, view, root = book
    snap[section][key]["as_of"] = (NOW + timedelta(seconds=1)).isoformat()
    snap_path, view_path = root / "account.json", root / "view.json"
    write(snap_path, snap)
    evidence, values = value_snapshot(snap_path, view_path, write(view_path, view), SCOPE, "order", POSITIONS,
                                      NOW - timedelta(hours=24), NOW + timedelta(seconds=1))
    assert values is None
    assert evidence["reason"] == "ACCOUNT_SNAPSHOT_TIME_MISMATCH"


@pytest.mark.parametrize(("alter", "reason"), [
    (lambda snap: snap["accounts"].pop("savings"), "ACCOUNT_COVERAGE_MISMATCH"),
    (lambda snap: snap["accounts"]["order"]["cash"].clear(), "FUNDING_ACCOUNT_CNY_CASH_MISSING"),
    (lambda snap: snap["accounts"]["order"]["positions"].clear(), "ACCOUNT_POSITIONS_MISMATCH"),
    (lambda snap: snap["fx_cny_per_unit"].pop("USD"), "ACCOUNT_FX_MISSING"),
    (lambda snap: snap["marks"].pop("VOO"), "ACCOUNT_MARK_MISSING"),
    (lambda snap: snap["accounts"]["hk"].update(as_of="2026-11-30T09:59:59+08:00"), "ACCOUNT_EVIDENCE_STALE_OR_FUTURE"),
    (lambda snap: snap["marks"]["VOO"].update(as_of="2026-12-01T10:00:01+08:00"), "ACCOUNT_EVIDENCE_STALE_OR_FUTURE"),
])
def test_account_evidence_gaps_are_not_zero_filled(book, alter, reason):
    snap, view, root = book
    alter(snap)
    write(root / "account.json", snap)
    evidence, values = value_snapshot(root / "account.json", root / "view.json", write(root / "view.json", view),
                                      SCOPE, "order", POSITIONS, NOW - timedelta(hours=24), NOW)
    assert values is None
    assert evidence["reason"] == reason


def test_aggregate_holdings_cannot_hide_wrong_account(book):
    snap, view, root = book
    view["trades"][0]["account"] = "hk"
    write(root / "account.json", snap)
    evidence, values = value_snapshot(root / "account.json", root / "view.json", write(root / "view.json", view),
                                      SCOPE, "order", POSITIONS, NOW - timedelta(hours=24), NOW)
    assert values is None
    assert evidence["reason"] == "ACCOUNT_POSITIONS_MISMATCH"


def test_funding_uses_order_account_and_exact_reviewed_snapshot(book):
    snap, view, root = book
    snap_path, view_path, ledger_path = root / "account.json", root / "view.json", root / "confirmed.json"
    ledger = {"confirmed": True, "confirmed_at": NOW.isoformat(), "currency": "CNY", "pending_cny": 0,
              "remaining_loss_budget_cny": 500, "open_risk_cny": 0, "remaining_theme_budget_cny": 10000,
              "global_book_complete": True, "leverage": False, "fills": [], "positions": {"VOO": 2.5, "00700.HK": 100},
              "upstream_holdings_sha256": write(view_path, view), "account_snapshot_sha256": write(snap_path, snap),
              "account_scope": SCOPE, "funding_account": "order",
              "cash_cny": 999999, "global_nav_cny": 1, "global_equity_cny": 1}
    write(ledger_path, ledger)
    config = load_config()
    config["mode"] = "enabled"
    args = (ledger_path, "159915", config, NOW, 4000, 150, view_path, snap_path)
    result = funding(*args)
    assert (result["status"], result["reasons"]) == ("REJECTED", ["CASH_RESERVE"])
    assert "available_cny" not in str(result)
    snap["accounts"]["order"]["cash"]["CNY"]["available"] = "24000"
    fingerprint = write(snap_path, snap)
    assert funding(*args)["reasons"] == ["ACCOUNT_SNAPSHOT_NOT_CONFIRMED"]
    ledger["account_snapshot_sha256"] = fingerprint
    write(ledger_path, ledger)
    assert funding(*args)["status"] == "PASS"


def test_accounts_and_upstream_aggregate_must_agree(book):
    snap, view, root = book
    write(root / "account.json", snap)
    evidence, values = value_snapshot(root / "account.json", root / "view.json", write(root / "view.json", view),
                                      SCOPE, "order", {"VOO": 2.5, "00700.HK": 200},
                                      NOW - timedelta(hours=24), NOW)
    assert values is None
    assert evidence["reason"] == "ACCOUNT_AGGREGATE_POSITIONS_MISMATCH"


def test_broker_reserved_orders_consume_stage_and_replacement_budget_without_double_charging_cash(book):
    snap, view, root = book
    view_path, snap_path = root / "view.json", root / "accounts.json"
    snap["accounts"]["order"]["cash"]["CNY"]["available"] = "22500"
    ledger = {
        "confirmed": True, "confirmed_at": NOW.isoformat(), "currency": "CNY", "pending_cny": 0,
        "remaining_loss_budget_cny": 500, "open_risk_cny": 0, "remaining_theme_budget_cny": 10000,
        "global_book_complete": True, "leverage": False, "fills": [], "positions": POSITIONS,
        "upstream_holdings_sha256": write(view_path, view), "account_snapshot_sha256": write(snap_path, snap),
        "account_scope": SCOPE, "funding_account": "order",
    }
    order = {"order_id": "fixture-order", "symbol": "512480", "remaining_cny": 3000,
             "cash_already_reserved": True}
    ledger["pending_orders"] = [order]
    cfg = load_config()
    cfg["mode"] = "enabled"

    def check(value):
        return funding(root / "unused.json", "159915", cfg, NOW, value, 50, view_path, snap_path,
                       ledger_data=ledger)

    result = check(2500)
    assert set(result["reasons"]) == {"SHARED_STAGE_BUDGET", "COMPETING_GROWTH_ALLOCATION"}
    assert "available_cny" not in str(result)
    order["symbol"] = "563360"
    assert check(2000)["status"] == "PASS"
    cfg["category_caps_cny"]["growth"] = 2500
    assert check(2000)["status"] == "PASS"
    order["cash_already_reserved"] = False
    assert check(2000)["status"] == "PENDING_VERIFICATION"
    ledger["pending_cny"] = 3000
    assert set(check(2000)["reasons"]) == {"CASH_RESERVE"}
    ledger["pending_orders"] = [order, order.copy()]
    assert check(2000)["status"] == "PENDING_VERIFICATION"
    del ledger["pending_orders"]
    assert check(2000)["reasons"] == ["PENDING_ORDER_SCOPE_REQUIRED"]
