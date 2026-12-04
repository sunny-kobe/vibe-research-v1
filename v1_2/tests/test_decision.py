from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import subprocess
import sys

import pytest

from v1_2.calendar import CN
from v1_2.decision import build_review, record_decision, verify_revisions


AT = "2026-12-01T10:00:00+08:00"
NOW = datetime.fromisoformat(AT)


def dump(root, name, value):
    path = root / name
    path.write_text(json.dumps(value, default=str), encoding="utf-8")
    return sha256(path.read_bytes()).hexdigest()


def build_inputs(tmp_path, at, symbol="159915"):
    ref = {"as_of": at, "source_ref": "synthetic"}
    day = datetime.fromisoformat(at).astimezone(CN).date().isoformat()
    view_hash = dump(tmp_path, "view.json", {"today": day, "method": "average", "issues": [],
                                           "legacy": [], "holdings": [], "trades": []})
    snapshot_hash = dump(tmp_path, "snapshot.json", {
        "version": 1, "accounts": {
            "broker": {**ref, "long_only": True, "positions": {},
                       "cash": {"CNY": {"total": 24900, "available": 24000}}},
            "bank": {**ref, "long_only": True, "positions": {},
                     "cash": {"CNY": {"total": 15100, "available": 15100}}},
        },
        "marks": {symbol: {**ref, "currency": "CNY", "price": "5"}},
        "fx_cny_per_unit": {},
    })
    dump(tmp_path, "ledger.json", {
        "confirmed": True, "confirmed_at": at, "currency": "CNY", "global_book_complete": True,
        "leverage": False, "account_scope": {"broker": "broker", "bank": "bank"}, "funding_account": "broker",
        "positions": {}, "fills": [], "pending_cny": 1000, "open_risk_cny": 0,
        "remaining_loss_budget_cny": 500, "remaining_theme_budget_cny": 10000,
        "account_snapshot_sha256": snapshot_hash, "upstream_holdings_sha256": view_hash,
    })
    dump(tmp_path, "point.json", {"at": at, "ledger": "ledger.json", "holdings_view": "view.json",
                                 "accounts_snapshot": "snapshot.json"})
    dump(tmp_path, "policy.json", {"version": 1, "limits": {"max_security_weight": ".3"}})
    return tmp_path


@pytest.fixture
def files(tmp_path):
    return build_inputs(tmp_path, AT)


def test_strategic_projection_uses_confirmed_mark_and_deducts_fees(files):
    review = build_review(files / "point.json", files / "policy.json",
                          {"symbol": "159915", "track": "strategic", "units": "1000",
                           "fill_price_cny": "5.01", "fee_cny": "10"}, now=NOW)
    assert review["cash"]["after_pending_and_trade_cny"] == Decimal(17980)
    assert review["projection"]["projected_nav_cny"] == Decimal(39980)
    assert review["projection"]["position_after_cny"] == 5000
    assert review["status"] == "REVIEW_READY"
    assert review["policy"]["before"]["status"] == "PASS"
    assert review["policy"]["after"]["checks"][0]["observed"] == Decimal(5000) / Decimal(39980)
    assert review["execution"] == "HYPOTHETICAL"


def test_bank_cash_cannot_clear_broker_deduction_and_unknown_policy_stays_open(files):
    scenario = {"symbol": "159915", "track": "strategic", "units": "5000",
                "fill_price_cny": "5", "fee_cny": "5"}
    review = build_review(files / "point.json", files / "policy.json", scenario, now=NOW)
    assert review["cash"]["status"] == "BREACH"
    assert review["status"] == "BLOCKED"
    dump(files, "policy.json", {"version": 1, "limits": {"max_issuer_weight": ".02"}})
    scenario["units"] = "1000"
    review = build_review(files / "point.json", files / "policy.json", scenario, now=NOW)
    assert review["cash"]["status"] == "PASS"
    assert review["policy"]["after"]["status"] == "UNKNOWN"
    assert review["status"] == "PENDING_VERIFICATION"


def test_tactical_reuses_cash_floor_and_tracks_gap_loss(files):
    review = build_review(files / "point.json", files / "policy.json",
                          {"symbol": "159915", "track": "tactical", "units": "700",
                           "fill_price_cny": "5", "fee_cny": "5",
                           "gap_exit_price_cny": "4.9", "gap_exit_fee_cny": "5"}, now=NOW)
    assert review["cash"]["status"] == "PASS"
    assert review["tactical"]["gap_loss_cny"] == Decimal(80)
    assert "CASH_RESERVE" in review["tactical"]["funding"]["reasons"]
    assert review["status"] == "BLOCKED"


def test_decisions_append_revisions_and_retain_review_state(files):
    review = build_review(files / "point.json", files / "policy.json",
                          {"symbol": "159915", "track": "strategic", "units": "5000",
                           "fill_price_cny": "5", "fee_cny": "5"}, now=NOW)
    fingerprint = dump(files, "review.json", review)
    note = {"action": "WAIT", "reason": "Synthetic test record", "thesis": "Sample thesis",
            "valuation_condition": "Reassess available cash", "assumptions": ["No fee changes"],
            "counterevidence": ["Cash balance falls"], "kill_criteria": ["Mandate changes"],
            "expected_return_basis": "Unverified", "opportunity_cost_vs_voo_qqqm": "Not yet quantified", "next_review_date": "2026-12-02",
            "source_refs": ["synthetic"]}
    root = files / "archive"
    first = record_decision(files / "review.json", note, root, now=NOW)
    changed = dict(note, reason="Changed assumption")
    second = record_decision(files / "review.json", changed, root, previous=first, now=NOW)
    assert first.stat().st_mode & 0o777 == 0o600
    assert json.loads(first.read_text())["decision"]["reason"] == note["reason"]
    version = json.loads(second.read_text())
    assert version["revision"] == 2
    assert version["previous_sha256"] == sha256(first.read_bytes()).hexdigest()
    assert version["review_sha256"] == fingerprint
    assert version["review"]["status"] == "BLOCKED"
    assert verify_revisions(second)["revisions"] == 2
    with pytest.raises(FileExistsError):
        record_decision(files / "review.json", changed, root, previous=first, now=NOW)
    first.write_bytes(first.read_bytes() + b" ")
    with pytest.raises(ValueError, match="DECISION_REVISION_HASH_MISMATCH"):
        verify_revisions(second)


def test_freshness_and_missing_technical_evidence_prevent_ready_state(files):
    params = {"symbol": "159915", "track": "strategic", "units": "500",
              "fill_price_cny": "5", "fee_cny": "5"}
    old = build_review(files / "point.json", files / "policy.json", params, now=NOW + timedelta(days=2))
    assert old["cash"]["status"] == "UNKNOWN"
    assert old["status"] == "PENDING_VERIFICATION"
    params.update(track="tactical", gap_exit_price_cny="4.9", gap_exit_fee_cny="5")
    tactical = build_review(files / "point.json", files / "policy.json", params, now=NOW)
    assert tactical["tactical"]["funding"]["status"] == "PASS"
    assert tactical["tactical"]["technical_signal"] == "NOT_EVALUATED"
    assert tactical["status"] == "PENDING_VERIFICATION"


def test_new_tactical_lot_is_counted_without_reclassifying_existing_positions(files):
    dump(files, "policy.json", {"version": 1, "limits": {"max_tactical_weight": ".05"}, "tactical_symbols": []})
    review = build_review(files / "point.json", files / "policy.json",
                          {"symbol": "159915", "track": "tactical", "units": "500", "fill_price_cny": "5",
                           "fee_cny": "5", "gap_exit_price_cny": "4.9"}, now=NOW)
    assert review["policy"]["before"]["checks"][0]["observed"] == 0
    assert review["policy"]["after"]["checks"][0]["observed"] == Decimal(2500) / Decimal(39995)
    assert review["policy"]["after"]["status"] == "BREACH"


def test_preview_record_and_verify_cli_with_reconciled_synthetic_source(tmp_path):
    now = datetime.now(CN)
    build_inputs(tmp_path, now.isoformat())
    dump(tmp_path, "proposal.json", {"symbol": "159915", "track": "strategic", "units": "500",
                                    "fill_price_cny": "5", "fee_cny": "5"})
    cli = [sys.executable, "-m", "v1_2.decision"]
    preview = subprocess.run(cli + [
        "preview", str(tmp_path / "proposal.json"), "--checkpoint", str(tmp_path / "point.json"),
        "--risk-policy", str(tmp_path / "policy.json"),
    ], check=True, capture_output=True, text=True, timeout=10)
    review = json.loads(preview.stdout)
    assert review["status"] == "REVIEW_READY"
    assert Decimal(review["exposure"]["after"]["security_weights"]["159915"]) > 0
    (tmp_path / "review.json").write_text(preview.stdout)
    dump(tmp_path, "manual.json", {
        "action": "WAIT", "reason": "Synthetic archive", "thesis": "Synthetic",
        "valuation_condition": "Price to be confirmed", "expected_return_basis": "Not assessed",
        "opportunity_cost_vs_voo_qqqm": "Not assessed", "assumptions": ["Synthetic"],
        "counterevidence": ["Synthetic"], "kill_criteria": ["Synthetic"], "source_refs": ["synthetic"],
        "next_review_date": (now.date() + timedelta(days=2)).isoformat(),
    })
    archived = subprocess.run(cli + [
        "record", str(tmp_path / "manual.json"), "--review", str(tmp_path / "review.json"),
        "--archive", str(tmp_path / "archive"),
    ], check=True, capture_output=True, text=True, timeout=10)
    path = json.loads(archived.stdout)["revision_file"]
    verified = subprocess.run(cli + ["verify", path], check=True, capture_output=True, text=True, timeout=10)
    assert json.loads(verified.stdout)["status"] == "VERIFIED"


def add_sale_position(files, sellable):
    view = json.loads((files / "view.json").read_text())
    view["holdings"] = [{"symbol": "159915", "shares": 900}]
    view["trades"] = [
        {"id": ident, "symbol": "159915", "account": account, "type": "opening",
         "date": "2026-11-30", "created_at": AT, "shares": units}
        for ident, account, units in (("base", "broker", 300), ("other", "broker2", 600))
    ]
    view_hash = dump(files, "view.json", view)
    snapshot = json.loads((files / "snapshot.json").read_text())
    broker = snapshot["accounts"]["broker"]
    broker["positions"]["159915"] = 300
    if sellable is not None:
        broker["sellable_positions"] = {"159915": sellable}
    snapshot["accounts"]["broker2"] = {
        **broker, "positions": {"159915": 600}, "cash": {}, "sellable_positions": {"159915": 600},
    }
    snapshot_hash = dump(files, "snapshot.json", snapshot)
    ledger = json.loads((files / "ledger.json").read_text())
    ledger["positions"] = {"159915": 900}
    ledger["account_scope"]["broker2"] = "broker"
    ledger["upstream_holdings_sha256"] = view_hash
    ledger["account_snapshot_sha256"] = snapshot_hash
    dump(files, "ledger.json", ledger)


@pytest.mark.parametrize(("sellable", "units", "status"), [
    (200, 200, "REVIEW_READY"),
    (None, 200, "PENDING_VERIFICATION"),
    (100, 200, "BLOCKED"),
    (200, 400, "BLOCKED"),
])
def test_sale_preview_reconciles_sellable_units_in_the_selected_account(files, sellable, units, status):
    add_sale_position(files, sellable)
    review = build_review(files / "point.json", files / "policy.json",
                          {"side": "SELL", "symbol": "159915", "track": "strategic",
                           "units": units, "fill_price_cny": "5.10", "fee_cny": "5"}, now=NOW)
    assert review["status"] == status
    assert review["sale"]["held_units"] == 300
    assert review["sale"]["sellable_units"] == sellable
    assert review["cash"]["after_pending_and_trade_cny"] == 23000
    assert review["cash"]["proceeds_in_available_cash"] is False
    if units == 200:
        assert review["sale"]["net_proceeds_cny"] == 1015
        assert review["projection"]["starting_nav_cny"] == 44500
        assert review["projection"]["projected_nav_cny"] == 44515
        assert review["projection"]["position_after_cny"] == 3500
    else:
        assert review["projection"]["projected_nav_cny"] is None


def test_sale_snapshot_rejects_sellable_units_exceeding_confirmed_position(files):
    from v1_2.accounts import AccountEvidenceError

    add_sale_position(files, 301)
    with pytest.raises(AccountEvidenceError, match="SELLABLE_QUANTITY_UNRECONCILED"):
        build_review(files / "point.json", files / "policy.json",
                     {"side": "SELL", "symbol": "159915", "track": "strategic",
                      "units": 200, "fill_price_cny": "5.10", "fee_cny": "5"}, now=NOW)
