from contextlib import closing
import json
import subprocess
import sys
from pathlib import Path

from v1_2.mcp_server import TOOLS, handle
from v1_2.monitor import str_id
from v1_2.state import connect, queue


ROOT = Path(__file__).resolve().parents[2]


def request(process, payload):
    process.stdin.write(json.dumps(payload) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def notify(process, payload):
    process.stdin.write(json.dumps(payload) + "\n")
    process.stdin.flush()


def test_mcp_tools_are_read_only_and_do_not_expose_writes():
    names = {tool["name"] for tool in TOOLS}
    assert names == {"get_monitor_status", "get_signal", "get_alert_history",
                     "get_decision_reviews", "get_reference_risk", "get_signal_history",
                     "get_market_overview", "get_etf_comparison", "get_backtest_result"}
    assert all(tool["annotations"]["readOnlyHint"] for tool in TOOLS)


def test_mcp_stdio_protocol_and_real_report_queries(tmp_path):
    report_dir = tmp_path / "outputs/v1_2"
    report_dir.mkdir(parents=True)
    (report_dir / "latest.json").write_text(json.dumps({
        "at": "2026-12-05T00:00:00+00:00", "run_id": "fixture", "report_version": "1.2",
        "rule_version": "V3.5", "mode": "shadow", "status": "PASS",
        "latest_valid_quote_at": "2026-12-05T08:00:00+08:00",
        "results": {"159915": {"status": "UNKNOWN", "stages": {"S1-A": {"status": "UNKNOWN"}}}},
        "decision_reviews": {"status": "PARTIAL", "overdue": 1},
    }))
    db_path = tmp_path / "monitor.sqlite3"
    at = "2026-12-05T01:30:00+00:00"
    with closing(connect(db_path)) as db, db:
        db.execute("""INSERT INTO events (id,symbol,path,config_id,at,trigger,closed_at,close_reason)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   ("old", "159915", "S1-A", "fixture", at,
                    json.dumps({"evidence": {"round_id": "source-run", "bar_end": at, "rule_version": "V3.5"},
                                "funding": {"private_total": "PRIVATE_FIXTURE"}}), at, "STRUCTURE_INVALIDATED"))
        db.execute("INSERT INTO events (id,symbol,path,config_id,at,trigger) VALUES (?,?,?,?,?,?)",
                   ("other", "563360", "S1-B", "fixture", at, "{}"))
        invalidation = str_id("old", "invalid")
        queue(db, invalidation, "PRIVATE_FIXTURE", "INVALIDATION", at)
        db.execute("UPDATE outbox SET state='ACCEPTED' WHERE id=?", (invalidation,))
    process = subprocess.Popen(
        [sys.executable, "-m", "v1_2.mcp_server", "--repo-root", str(tmp_path),
         "--db", str(db_path)],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        initialized = request(process, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": "2025-06-18"}})
        assert initialized["result"]["serverInfo"]["name"] == "vibe-research-monitor"
        notify(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = request(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(listed["result"]["tools"]) == len(TOOLS)
        status = request(process, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                   "params": {"name": "get_monitor_status", "arguments": {}}})
        status_payload = json.loads(status["result"]["content"][0]["text"])
        assert status_payload["run_id"] == "fixture"
        signal = request(process, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                   "params": {"name": "get_signal", "arguments": {"symbol": "159915"}}})
        signal_payload = json.loads(signal["result"]["content"][0]["text"])
        assert signal_payload["signals"][0]["symbol"] == "159915"
        reviews = request(process, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                    "params": {"name": "get_decision_reviews", "arguments": {}}})
        assert json.loads(reviews["result"]["content"][0]["text"])["overdue"] == 1
        unknown = request(process, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                   "params": {"name": "send_notification", "arguments": {}}})
        assert unknown["error"]["code"] == -32602
        history = request(process, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                    "params": {"name": "get_signal_history",
                                               "arguments": {"symbol": "159915", "limit": 1}}})
        raw = history["result"]["content"][0]["text"]
        event, = json.loads(raw)["events"]
        assert event["close_reason"] == "STRUCTURE_INVALIDATED"
        assert event["signal_delivery"] == "NOT_QUEUED"
        assert event["invalidation_delivery"] == "ACCEPTED"
        assert event["evidence"]["round_id"] == "source-run"
        assert "PRIVATE_FIXTURE" not in raw

    finally:
        process.stdin.close()
        process.terminate()
        process.wait(timeout=5)


def test_public_mcp_queries_reuse_validated_dashboard_payloads(tmp_path, monkeypatch):
    from decimal import Decimal
    from v1_2.dashboard import api_response
    from v1_2.state import encode

    monkeypatch.setattr("v1_2.dashboard.market_overview", lambda: {
        "indices": [{"symbol": "hkHSI", "status": "UNKNOWN", "price": None}],
    })
    monkeypatch.setattr("v1_2.dashboard.compare_core_etfs", lambda as_of: {
        "funds": [{"symbol": "563360", "annual_management_fee_pct": Decimal("0.15")}],
    })
    database = tmp_path / "unused.sqlite3"
    for name, path in (("get_market_overview", "/api/market/overview"),
                       ("get_etf_comparison", "/api/etf/comparison")):
        response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name}}, tmp_path, database)
        payload = json.loads(response["result"]["content"][0]["text"])
        assert payload == json.loads(encode(api_response(path, tmp_path, database)))
    assert not database.exists()


def test_backtest_query_preserves_report_identity_and_refuses_mismatched_archives(tmp_path):
    base = tmp_path / "outputs/v1_1"
    run = base / "runs/audit-1"
    (run / "backtests").mkdir(parents=True)
    summary = {"run_id": "audit-1", "report_version": "1.2", "generated_at": "2026-12-01T12:00:00+00:00",
               "backtests": {"path": "runs/audit-1/backtests/matrix.json", "count": 2}}
    pointer = {key: summary[key] for key in ("run_id", "report_version", "generated_at")}
    pointer["summary_path"] = "runs/audit-1/summary.json"
    (base / "latest.json").write_text(json.dumps(pointer))
    (run / "summary.json").write_text(json.dumps(summary))
    raw = {"results": [
        {"symbol": "VOO", "strategy": "buy_hold", "market": "US", "status": "PARTIAL",
         "metrics": {"total_return": .2, "private": "PRIVATE_FIXTURE"},
         "run_card": {"engine_version": "V1.2-ledger-1", "cash_distributions": {"path": "PRIVATE_FIXTURE"}},
         "provenance": {"endpoint": "yahoo_kline", "raw_refs": ["PRIVATE_FIXTURE"]},
         "ledger": {"private": "PRIVATE_FIXTURE"}},
        {"symbol": "VOO", "strategy": "valuation_trend", "status": "NOT_VERIFIED", "reason": "缺少 ETF 历史估值序列"},
    ]}
    matrix = run / "backtests/matrix.json"
    matrix.write_text(json.dumps(raw))

    def call(**arguments):
        response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "get_backtest_result", "arguments": arguments}},
                          tmp_path, tmp_path / "unused.sqlite3")
        text = response["result"]["content"][0]["text"]
        assert "PRIVATE_FIXTURE" not in text
        return json.loads(text)

    payload = call(symbol="voo")
    assert payload["run_id"] == "audit-1" and payload["report_version"] == "1.2"
    buy, unavailable = payload["results"]
    assert buy["metrics"] == {"total_return": .2}
    assert buy["run_card"] == {"engine_version": "V1.2-ledger-1"}
    assert unavailable["status"] == "NOT_VERIFIED" and unavailable["metrics"] is None
    assert call(symbol="VOO", strategy="valuation_trend", run_id="audit-1")["results"] == [unavailable]
    assert call(symbol="QQQM")["status"] == "NO_MATCH"

    (base / "latest.json").write_text(json.dumps(pointer | {"report_version": "wrong"}))
    assert call(symbol="VOO")["status"] == "UNKNOWN"
    assert call(symbol="VOO", run_id="audit-1")["results"] == [buy, unavailable]
    outside = tmp_path / "private.json"
    matrix.rename(outside)
    matrix.symlink_to(outside)
    assert call(symbol="VOO", run_id="audit-1")["status"] == "UNKNOWN"
