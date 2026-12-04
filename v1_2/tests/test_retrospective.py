from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from v1_2.accounts import AccountEvidenceError
from v1_2.decision import build_review, record_decision
from v1_2.retrospective import review_execution
from v1_2.tests.test_decision import build_inputs, dump


OPEN = "2026-11-29T10:00:00+08:00"
FILL = "2026-11-30T10:00:00+08:00"
CLOSE = "2026-12-01T10:00:00+08:00"
NOW = datetime.fromisoformat(CLOSE)


def ledger_view(root, cash, positions, trades, mark, *, action_day=CLOSE, sellable=None):
    ref = {"as_of": action_day, "source_ref": "synthetic-statement"}
    day = action_day[:10]
    view_hash = dump(root, "view.json", {"today": day, "method": "average", "issues": [],
                                         "legacy": [], "trades": trades,
                                         "holdings": [{"symbol": k, "shares": v} for k, v in positions.items()]})
    sale_scope = {"sellable_positions": {"159915": sellable}} if sellable is not None else {}
    account_hash = dump(root, "snapshot.json", {
        "version": 1, "accounts": {"broker": {**ref, "cash": {"CNY": {"total": cash, "available": cash}},
                                             "positions": positions, "long_only": True, **sale_scope},
                                   "bank": {**ref, "cash": {"CNY": {"total": 15100, "available": 15100}},
                                            "positions": {}, "long_only": True}},
        "marks": {"159915": {**ref, "currency": "CNY", "price": mark}}, "fx_cny_per_unit": {},
    })
    dump(root, "ledger.json", {"confirmed": True, "confirmed_at": action_day, "currency": "CNY",
                               "global_book_complete": True, "leverage": False,
                               "account_scope": {"broker": "broker", "bank": "bank"}, "positions": positions,
                               "funding_account": "broker", "pending_cny": 0,
                               "account_snapshot_sha256": account_hash, "upstream_holdings_sha256": view_hash})
    dump(root, "point.json", {"at": action_day, "ledger": "ledger.json", "holdings_view": "view.json",
                              "accounts_snapshot": "snapshot.json"})


@pytest.fixture
def case(tmp_path):
    opening, closing = tmp_path / "opening", tmp_path / "closing"
    opening.mkdir()
    closing.mkdir()
    build_inputs(opening, OPEN)
    review = build_review(opening / "point.json", opening / "policy.json",
                          {"symbol": "159915", "track": "strategic", "units": "1000",
                           "fill_price_cny": "5", "fee_cny": "10"}, now=datetime.fromisoformat(OPEN))
    dump(opening, "review.json", review)
    note = {"action": "BUY", "reason": "Synthetic", "thesis": "Synthetic",
            "valuation_condition": "Synthetic", "expected_return_basis": "Not assessed",
            "opportunity_cost_vs_voo_qqqm": "Not assessed", "assumptions": ["synthetic"],
            "counterevidence": ["synthetic"], "kill_criteria": ["synthetic"], "source_refs": ["synthetic"],
            "next_review_date": "2026-12-01"}
    decision = record_decision(opening / "review.json", note, tmp_path / "archive", now=datetime.fromisoformat(OPEN))
    actual = {"id": "one", "symbol": "159915", "account": "broker", "type": "buy", "date": FILL[:10],
              "shares": 600, "price": "5.1", "fee": "8", "created_at": CLOSE}
    ledger_view(closing, "21832", {"159915": 600}, [actual], "5.5")
    spec = {"version": 1, "status": "CONFIRMED", "source_refs": ["synthetic-statement"], "fills": [
        {"trade_id": "one", "executed_at": FILL, "source_ref": "synthetic-fill"}
    ]}
    return decision, opening, closing, actual, spec


def run(case, **kwargs):
    decision, opening, closing, _, spec = case
    return review_execution(decision, opening / "point.json", closing / "point.json", spec, now=NOW, **kwargs)


def test_partial_fills_and_pricing_attribution(case):
    result = run(case)
    assert result["execution"]["status"] == "PARTIAL"
    assert result["execution"]["actual_debit_cny"] == 3068
    assert result["execution"]["slippage_to_assumed_price_cny"] == 60
    assert result["attribution"]["pnl_cny"] == 232
    assert result["attribution"]["move_from_decision_mark_cny"] == 300
    assert result["attribution"]["fill_vs_decision_mark_cny"] == 60
    assert result["attribution"]["fees_cny"] == 8
    assert result["attribution"]["mark_evidence"]["source_ref"] == "synthetic-statement"
    assert result["benchmark"]["status"] == "UNKNOWN"
    assert result["decision_sha256"] == sha256(case[0].read_bytes()).hexdigest()


def test_cross_decision_trade_id_is_held_for_manual_reconciliation(case, tmp_path):
    decision, _, _, _, _ = case
    archive = tmp_path / "decision-archive"
    archive.mkdir()
    (archive / "other.json").write_text(json.dumps({
        "version": 1, "decision_id": "other-decision", "revision": 1,
        "retrospective": {"report": {"execution": {"fills": [{"trade_id": "one"}]}}},
    }))
    result = run(case, decision_archive=archive)
    assert result["execution"]["status"] == "PENDING_VERIFICATION"
    assert result["execution"]["duplicate_trade_ids"] == ["one"]
    assert result["attribution"]["reason"] == "TRADE_ID_ALREADY_LINKED_TO_OTHER_DECISION"


def test_missing_id_duplicate_and_before_decision_are_rejected(case):
    _, _, closing, fill, spec = case
    with pytest.raises(ValueError, match="EXECUTION_TIME_MISMATCH"):
        spec["fills"][0]["executed_at"] = "2026-11-28T10:00:00+08:00"
        run(case)
    spec["fills"][0]["executed_at"] = FILL
    spec["fills"].append(dict(spec["fills"][0]))
    with pytest.raises(ValueError, match="DUPLICATE_EXECUTION_ID"):
        run(case)
    spec["fills"].pop()
    ledger_view(closing, "24900", {}, [], "5.5")
    with pytest.raises(ValueError, match="EXECUTION_ID_NOT_IN_CONFIRMED_LEDGER"):
        run(case)


def test_close_lot_sale_keeps_fill_while_withholding_attribution(case):
    _, _, closing, fill, _ = case
    sell = dict(fill, id="sale", shares=100, date=CLOSE[:10], type="sell", price="5.5")
    ledger_view(closing, "22374", {"159915": 500}, [fill, sell], "5.5")
    result = run(case)
    assert result["execution"]["status"] == "PARTIAL"
    assert result["attribution"]["status"] == "UNKNOWN"
    assert result["attribution"]["reason"] == "SALE_OR_CORPORATE_ACTION_REQUIRES_LOT_RECONCILIATION"


def test_no_fill_claim_distinguishes_empty_and_ambiguous_ledger(case):
    _, _, closing, _, spec = case
    spec.update(status="CONFIRMED_NO_FILL", fills=[])
    assert run(case)["execution"]["status"] == "PENDING_VERIFICATION"
    ledger_view(closing, "24900", {}, [], "5.5")
    assert run(case)["execution"]["status"] == "CONFIRMED_NO_FILL"
    spec["status"] = "PENDING"
    assert run(case)["execution"]["status"] == "PENDING_VERIFICATION"


def test_benchmark_same_capital_and_currency(case):
    baseline = {"version": 1, "confirmed": True, "basis": "TOTAL_RETURN_CNY",
                "weights": {"VOO": ".7", "QQQM": ".3"},
                "observations": [
                    {"at": FILL, "source_ref": "synthetic-TR", "VOO": "100", "QQQM": "100"},
                    {"at": CLOSE, "source_ref": "synthetic-TR", "VOO": "105", "QQQM": "110"},
                ]}
    result = run(case, benchmark=baseline)
    assert result["benchmark"]["pnl_cny"] == Decimal("199.42")
    assert result["benchmark"]["actual_minus_benchmark_cny"] == Decimal("32.58")
    baseline["observations"].pop()
    assert run(case, benchmark=baseline)["benchmark"]["status"] == "UNKNOWN"


def test_unknown_fee_never_zero_filled(case):
    _, _, closing, original, _ = case
    fill = dict(original, fee=None)
    ledger_view(closing, "21840", {"159915": 600}, [fill], "5.5")
    result = run(case)
    assert result["execution"]["status"] == "PARTIAL"
    assert result["execution"]["actual_debit_cny"] is None
    assert result["execution"]["average_fill_cny"] == Decimal("5.1")
    assert result["attribution"]["reason"] == "EXECUTION_FEE_EVIDENCE_REQUIRED"


def test_revision_keeps_the_actual_outcome_separate_from_original_plan(case):
    from v1_2.decision import verify_revisions

    archived_path, opening, closing, _, _ = case
    original = json.loads(archived_path.read_text())
    original_fingerprint = sha256(archived_path.read_bytes()).hexdigest()
    report = run(case)
    dump(closing, "outcome.json", report)
    note = dict(original["decision"], action="HOLD", reason="Partial execution reviewed")
    latest = record_decision(opening / "review.json", note, archived_path.parent,
                             previous=archived_path, retrospective=closing / "outcome.json", now=NOW)
    record = json.loads(latest.read_text())
    assert record["retrospective"]["report"]["decision_sha256"] == original_fingerprint
    assert record["retrospective"]["report"]["execution"]["status"] == "PARTIAL"
    assert sha256(archived_path.read_bytes()).hexdigest() == original_fingerprint
    assert verify_revisions(latest)["revisions"] == 2

    report["decision_sha256"] = "other"
    dump(closing, "outcome.json", report)
    with pytest.raises(ValueError, match="RETROSPECTIVE_DECISION_FINGERPRINT_MISMATCH"):
        record_decision(opening / "review.json", note, archived_path.parent, previous=latest,
                        retrospective=closing / "outcome.json", now=NOW)


@pytest.mark.parametrize("exit_position", [False, True])
def test_retrospective_cli_reads_actual_upstream_export_on_synthetic_trade(tmp_path, upstream_api, exit_position):
    from contextlib import closing
    from datetime import timedelta
    from http.client import HTTPConnection
    import subprocess
    from sys import executable

    from v1_2.calendar import CN
    from v1_2.portfolio import export_holdings

    port, token_file = upstream_api
    execution_time = datetime.now(CN) - timedelta(minutes=30)
    opening_time = execution_time - timedelta(minutes=30)
    opened, ended = tmp_path / "start", tmp_path / "end"
    opened.mkdir()
    ended.mkdir()
    build_inputs(opened, opening_time.isoformat())
    proposed = build_review(opened / "point.json", opened / "policy.json",
                            {"symbol": "159915", "track": "strategic", "units": "1000",
                             "fill_price_cny": "5", "fee_cny": "10"}, now=opening_time)
    dump(opened, "review.json", proposed)
    note = {"action": "BUY", "reason": "Synthetic", "thesis": "Synthetic", "valuation_condition": "Synthetic",
            "expected_return_basis": "Not assessed", "opportunity_cost_vs_voo_qqqm": "Not assessed",
            "assumptions": ["synthetic"], "counterevidence": ["synthetic"], "kill_criteria": ["synthetic"],
            "source_refs": ["synthetic"], "next_review_date": (opening_time.date() + timedelta(days=3)).isoformat()}
    decision = record_decision(opened / "review.json", note, tmp_path / "archive", now=opening_time)

    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        client.request("POST", "/ledger/trade",
                       json.dumps({"symbol": "159915", "type": "buy", "date": execution_time.date().isoformat(),
                                   "account": "broker", "shares": 600, "price": 5.1, "fee": 8}),
                       {"Authorization": f"Bearer {token_file.read_text().strip()}",
                        "Content-Type": "application/json"})
        response = client.getresponse()
        assert 200 <= response.status < 300
        response.read()
        sale_time = execution_time + timedelta(minutes=10)
        if exit_position:
            client.request("POST", "/ledger/trade",
                           json.dumps({"symbol": "159915", "type": "sell", "date": sale_time.date().isoformat(),
                                       "account": "broker", "shares": 600, "price": 5.6, "fee": 12}),
                           {"Authorization": f"Bearer {token_file.read_text().strip()}",
                            "Content-Type": "application/json"})
            response = client.getresponse()
            assert 200 <= response.status < 300
            response.read()

    official_view = ended / "upstream.json"
    evidence = export_holdings(token_file, official_view, port, "average")
    now = datetime.now(CN)
    assert evidence["as_of_date"] == now.date().isoformat()
    trades = json.loads(official_view.read_bytes())["trades"]
    ledger_view(ended, "25180" if exit_position else "21832", {} if exit_position else {"159915": 600},
                trades, "5.5", action_day=now.isoformat())
    ledger = json.loads((ended / "ledger.json").read_text())
    ledger["upstream_holdings_sha256"] = evidence["holdings_sha256"]
    dump(ended, "ledger.json", ledger)
    point = json.loads((ended / "point.json").read_text())
    point["holdings_view"] = "upstream.json"
    dump(ended, "point.json", point)
    by_type = {row["type"]: row["id"] for row in trades}
    execution = {"version": 1, "status": "CONFIRMED", "source_refs": ["synthetic-statement"],
                 "fills": [{"trade_id": by_type["buy"], "executed_at": execution_time.isoformat(),
                            "source_ref": "synthetic-fill"}]}
    if exit_position:
        execution["exits"] = [{"trade_id": by_type["sell"], "executed_at": sale_time.isoformat(),
                               "source_ref": "synthetic-sale"}]
    dump(ended, "execution.json", execution)
    result = subprocess.run([executable, "-m", "v1_2.retrospective", str(decision), str(ended / "execution.json"),
                             "--opening", str(opened / "point.json"), "--closing", str(ended / "point.json")],
                            check=True, capture_output=True, text=True, timeout=10)
    report = json.loads(result.stdout)
    assert report["execution"]["status"] == "PARTIAL"
    assert report["attribution"]["status"] == ("REALIZED" if exit_position else "MARK_TO_MARKET")
    assert Decimal(report["attribution"]["pnl_cny"]) == (280 if exit_position else 232)
    assert report["evidence"]["closing"]["holdings_sha256"] == evidence["holdings_sha256"]


def test_mark_available_at_checkpoint_but_before_fill_cannot_value_new_lot(case):
    _, _, closing, fill, _ = case
    ledger_view(closing, "21832", {"159915": 600}, [fill], "5.5",
                action_day="2026-12-01T09:00:00+08:00")
    snap = json.loads((closing / "snapshot.json").read_text())
    snap["marks"]["159915"]["as_of"] = "2026-11-30T09:59:59+08:00"
    ledger = json.loads((closing / "ledger.json").read_text())
    ledger["account_snapshot_sha256"] = dump(closing, "snapshot.json", snap)
    dump(closing, "ledger.json", ledger)
    with pytest.raises(AccountEvidenceError, match="ACCOUNT_SNAPSHOT_TIME_MISMATCH"):
        run(case)


@pytest.mark.parametrize("sold,expected_status,expected_remaining", [
    (100, "PARTIALLY_EXITED", 500),
    (600, "REALIZED", 0),
])
def test_explicitly_linked_exits_use_net_proceeds_and_reconciled_inventory(
        case, sold, expected_status, expected_remaining):
    _, _, closing, fill, spec = case
    sale = dict(fill, id="sale", shares=sold, date=CLOSE[:10], type="sell", price="5.5")
    balance = Decimal("21832") + Decimal("5.5") * sold - 8
    position = {"159915": expected_remaining} if expected_remaining else {}
    ledger_view(closing, balance, position, [fill, sale], "5.5")
    spec["exits"] = [{"trade_id": "sale", "executed_at": CLOSE, "source_ref": "synthetic-sale"}]
    result = run(case)
    assert result["execution"]["exits"][0]["net_proceeds_cny"] == Decimal("5.5") * sold - 8
    assert result["attribution"]["status"] == expected_status
    assert result["attribution"]["remaining_units"] == expected_remaining
    assert result["attribution"]["pnl_cny"] == Decimal("224")
    assert result["attribution"]["fees_cny"] == Decimal("16")
    if not expected_remaining:
        assert "closing_mark_cny" not in result["attribution"]


def test_linked_exit_requires_complete_history_and_sale_fees(case):
    _, _, closing, fill, spec = case
    sale = dict(fill, id="sale", shares=100, date=CLOSE[:10], type="sell", price="5.5", fee=None)
    ledger_view(closing, "22382", {"159915": 500}, [fill, sale], "5.5")
    spec["exits"] = [{"trade_id": "sale", "executed_at": CLOSE, "source_ref": "synthetic-sale"}]
    assert run(case)["attribution"]["reason"] == "EXIT_FEE_EVIDENCE_REQUIRED"

    sale["fee"] = "8"
    dividend = dict(fill, id="distribution", date=CLOSE[:10], type="dividend", amount="50")
    ledger_view(closing, "22424", {"159915": 500}, [fill, sale, dividend], "5.5")
    assert run(case)["attribution"]["reason"] == "UNLINKED_TRADE_OR_CORPORATE_ACTION"


def test_linked_sale_reconciles_execution_against_reduce_decision(case):
    from subprocess import run as run_cli
    from sys import executable

    from v1_2.tests.test_valuation_archive import note

    _, opening, closing, fill, spec = case
    held = dict(fill, date=OPEN[:10], type="opening", shares=300, fee=None)
    sale = dict(fill, id="sale", type="sell", shares=100, price="5.05", fee="7", date=FILL[:10])
    ledger_view(opening, "24900", {"159915": 300}, [held], "5", action_day=OPEN, sellable=200)
    proposal = {"side": "SELL", "symbol": "159915", "track": "strategic",
                "units": 200, "fill_price_cny": "5.10", "fee_cny": "5"}
    review = build_review(opening / "point.json", opening / "policy.json", proposal,
                          now=datetime.fromisoformat(OPEN))
    dump(opening, "review.json", review)
    archive = opening.parent / "sales"
    decision = record_decision(opening / "review.json", note() | {"action": "REDUCE"}, archive,
                               now=datetime.fromisoformat(OPEN))
    ledger_view(closing, "25398", {"159915": 200}, [held, sale], "5.5")
    spec["fills"][0].update(trade_id="sale", source_ref="synthetic-sale")
    sold_case = decision, opening, closing, sale, spec
    result = run(sold_case)
    assert result["side"] == "SELL"
    assert result["execution"]["status"] == "PARTIAL"
    assert result["execution"]["review_flags"] == ["FILL_BELOW_MODELED_PRICE"]
    assert result["execution"]["slippage_to_assumed_price_cny"] == Decimal(5)
    assert result["execution"]["actual_net_proceeds_cny"] == Decimal(498)
    assert result["attribution"] == {
        "status": "SALE_EXECUTION_RECONCILED", "scope": "LINKED_SALE_EXECUTION_CNY",
        "starting_units": 300, "sold_units": 100, "remaining_units": 200,
        "gross_proceeds_cny": Decimal(505), "fees_cny": Decimal(7), "net_proceeds_cny": Decimal(498),
        "net_proceeds_vs_decision_mark_cny": Decimal(-2), "cost_basis_status": "UNKNOWN",
    }

    dump(closing, "execution.json", spec)
    cli = run_cli([executable, "-m", "v1_2.retrospective", str(decision), str(closing / "execution.json"),
                   "--opening", str(opening / "point.json"), "--closing", str(closing / "point.json")],
                  check=True, capture_output=True, text=True, timeout=10)
    assert json.loads(cli.stdout) == json.loads(json.dumps(result, default=str))
    header = "id,at,account,currency,kind,amount,pair,source_ref,fx_cny_per_unit,fx_as_of,fx_source_ref,trade_id"
    cash = closing / "cash.csv"
    cash.write_text(header + f"\npayment,{CLOSE},broker,CNY,trade,498,,statement-123,,,,sale\n")
    points = []
    for root in (opening, closing):
        point = json.loads((root / "point.json").read_bytes())
        for key in ("ledger", "holdings_view", "accounts_snapshot"):
            point[key] = str(root / point[key])
        points.append(point)
    manifest = {"version": 1, "journal_confirmed": True, "cash_journal": cash.name,
                "cash_journal_sha256": sha256(cash.read_bytes()).hexdigest(), "checkpoints": points}
    dump(closing, "settlement.json", manifest)
    settled_cli = run_cli([executable, "-m", "v1_2.retrospective", str(decision), str(closing / "execution.json"),
                           "--opening", str(opening / "point.json"), "--closing", str(closing / "point.json"),
                           "--settlement-history", str(closing / "settlement.json")],
                          check=True, capture_output=True, text=True, timeout=10)
    result = json.loads(settled_cli.stdout)
    assert result["settlement"]["status"] == "RECONCILED"
    assert Decimal(result["settlement"]["posted_cny"]) == 498
    assert result["settlement"]["postings"][0]["source_ref"] == "statement-123"
    outcome = dump(closing, "outcome.json", result)
    revised = record_decision(opening / "review.json", note() | {"action": "HOLD"}, archive,
                              previous=decision, retrospective=closing / "outcome.json", now=NOW)
    assert json.loads(revised.read_bytes())["retrospective"]["sha256"] == outcome
    cash.write_text(header + f"\npayment,{CLOSE},broker,CNY,trade,498,,statement-123,,,,different-trade\n")
    assert run(sold_case, settlement_history=closing / "settlement.json")["settlement"]["reason"] == (
        "CASH_JOURNAL_FINGERPRINT_MISMATCH"
    )
    manifest["cash_journal_sha256"] = sha256(cash.read_bytes()).hexdigest()
    dump(closing, "settlement.json", manifest)
    unresolved = run(sold_case, settlement_history=closing / "settlement.json")["settlement"]
    assert unresolved["status"] == "UNKNOWN"
    assert unresolved["unresolved"] == {"sale": "CASH_POSTING_UNAVAILABLE_AT_CLOSE"}
    cash.write_text(header + f"\npayment,{CLOSE},broker,CNY,trade,497,,statement-123,,,,sale\n"
                    f"offset,{CLOSE},broker,CNY,income,1,,statement-124,,,,\n")
    manifest["cash_journal_sha256"] = sha256(cash.read_bytes()).hexdigest()
    dump(closing, "settlement.json", manifest)
    mismatch = run(sold_case, settlement_history=closing / "settlement.json")["settlement"]
    assert mismatch["unresolved"] == {"sale": "CASH_POSTING_DOES_NOT_MATCH_SALE"}
    other = record_decision(opening / "review.json", note() | {"action": "SELL"}, archive,
                            now=datetime.fromisoformat(OPEN))
    duplicate = run((other, opening, closing, sale, spec), decision_archive=archive)
    assert duplicate["execution"]["duplicate_trade_ids"] == ["sale"]

    ledger_view(closing, "25492", {"159915": 180},
                [held, sale, sale | {"id": "unlinked", "shares": 20, "price": 5, "fee": 6}], "5.5")
    assert run(sold_case)["attribution"]["reason"] == "SALE_POSITION_RECONCILIATION_REQUIRED"

    ledger_view(closing, "25398", {"159915": 200}, [held, sale], "5.5")
    spec["cost_basis_method"] = "fifo"
    dump(closing, "execution.json", spec)
    cli = run_cli([executable, "-m", "v1_2.retrospective", str(decision), str(closing / "execution.json"),
                   "--opening", str(opening / "point.json"), "--closing", str(closing / "point.json")],
                  check=True, capture_output=True, text=True, timeout=10)
    attribution = json.loads(cli.stdout)["attribution"]
    assert attribution["cost_basis_status"] == "MODELED_UPSTREAM_LEDGER"
    assert Decimal(attribution["allocated_cost_cny"]) == 510
    assert Decimal(attribution["realized_pnl_cny"]) == -12



def test_sale_cost_reuses_upstream_account_book_and_respects_cost_methods():
    from v1_2.retrospective import account_sale_costs

    def row(ident, account, kind, date, shares, price, fee):
        return {"id": ident, "account": account, "symbol": "159915", "type": kind, "date": date,
                "created_at": date, "shares": shares, "price": price, "fee": fee}

    rows = [
        row("other", "broker2", "opening", "2026-11-27", 1000, "1", None),
        row("first", "broker", "opening", "2026-11-28", 100, "4", None),
        row("second", "broker", "buy", "2026-11-29", 200, "5", "10"),
        row("sold", "broker", "sell", "2026-11-30", 100, "5.05", "7"),
    ]
    ledger = {row["id"]: row for row in rows}
    fills = [{"trade_id": "sold", "executed_at": FILL, "units": 100, "net_proceeds_cny": Decimal(498)}]
    fifo = account_sale_costs("fifo", fills, ledger, "broker", "159915")
    average = account_sale_costs("average", fills, ledger, "broker", "159915")
    assert fifo["allocated_cost_cny"] == 400 and fifo["realized_pnl_cny"] == 98
    assert average["allocated_cost_cny"] == 470 and average["realized_pnl_cny"] == 28
    assert fifo["cost_engine_sha256"] == average["cost_engine_sha256"]
    ledger["second"]["fee"] = None
    assert account_sale_costs("fifo", fills, ledger, "broker", "159915")["cost_basis_reason"] == (
        "SALE_COST_HISTORY_INCOMPLETE"
    )
