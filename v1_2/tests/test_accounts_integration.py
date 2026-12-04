"""Exercise the installed upstream API with an isolated synthetic data root."""
from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
import json
import subprocess
from sys import executable

from v1_2.calendar import CN
from v1_2.dashboard import portfolio_summary
from v1_2.portfolio import export_holdings
from v1_2.strategy import funding, load_config


def test_accounts_cli_to_funding_on_upstream_api(tmp_path, upstream_api):
    port, token_file = upstream_api
    trade_day = datetime.now(CN).date() - timedelta(days=1)
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        client.request("POST", "/ledger/trade",
                       json.dumps({"symbol": "VOO", "type": "buy", "date": trade_day.isoformat(),
                                   "account": "order", "shares": 2.5, "price": 400, "fee": 1}),
                       {"Authorization": f"Bearer {token_file.read_text().strip()}",
                        "Content-Type": "application/json"})
        response = client.getresponse()
        assert 200 <= response.status < 300
        response.read()

    view = tmp_path / "holdings.json"
    exported = export_holdings(token_file, view, port, "average")
    assert exported["positions_count"] == 1
    now = datetime.now(CN)
    assert exported["as_of_date"] == now.date().isoformat()
    record = {"as_of": now.isoformat(), "source_ref": "synthetic"}
    snapshot = tmp_path / "accounts.json"
    snapshot.write_text(json.dumps({
        "version": 1,
        "accounts": {
            "order": {**record, "long_only": True, "positions": {"VOO": 2.5},
                      "cash": {"CNY": {"total": 25000, "available": 24000}}},
            "savings": {**record, "long_only": True, "positions": {},
                        "cash": {"USD": {"total": 1000, "available": 1000}}},
        },
        "marks": {"VOO": {**record, "price": 400, "currency": "USD"}},
        "fx_cny_per_unit": {"USD": {**record, "rate": 7}},
    }))
    ledger = tmp_path / "confirmed.json"
    confirmed = {
        "confirmed": True, "confirmed_at": now.isoformat(), "currency": "CNY", "pending_cny": 0,
        "remaining_loss_budget_cny": 500, "open_risk_cny": 0, "remaining_theme_budget_cny": 10000,
        "global_book_complete": True, "leverage": False, "fills": [], "positions": {"VOO": 2.5},
        "upstream_holdings_sha256": exported["holdings_sha256"],
        "account_scope": {"order": "broker", "savings": "bank"}, "funding_account": "order",
    }
    ledger.write_text(json.dumps(confirmed))
    # Launch the same command the user runs to review and bind the snapshot.
    cli = subprocess.run([executable, "-m", "v1_2.accounts", str(snapshot), str(view), str(ledger)],
                         check=True, capture_output=True, text=True, timeout=10)
    review = json.loads(cli.stdout)
    assert float(review["totals"]["nav_cny"]) == 39000
    confirmed["account_snapshot_sha256"] = review["evidence"]["snapshot_sha256"]
    ledger.write_text(json.dumps(confirmed))
    cfg = load_config()
    cfg["mode"] = "enabled"
    assert funding(ledger, "159915", cfg, now, 4000, 150, view, snapshot)["status"] == "PASS"
    point = tmp_path / "point.json"
    point.write_text(json.dumps({"at": now.isoformat(), "ledger": ledger.name,
                                 "holdings_view": view.name, "accounts_snapshot": snapshot.name}))
    summary = portfolio_summary(point, now)
    assert summary["status"] == "RECONCILED"
    assert summary["nav_cny"] == 39000
    assert [(row["alias"], row["nav_cny"]) for row in summary["accounts"]] == [
        ("order", 32000), ("savings", 7000)]
    assert summary["currency_values_cny"] == {"CNY": 25000, "USD": 14000}
