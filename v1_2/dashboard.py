"""Serve the dashboard and read-only monitor summaries on loopback."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from .monitor import health_snapshot

ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = re.compile(r"/outputs/v1_1/runs/[A-Za-z0-9_-]+/(?:summary\.json|"
                        r"backtests/matrix\.json|shadow/shadow-report\.json|risk/reference-risk\.json)")
FILES = {"/v1_1/dashboard.html", "/outputs/v1_1/latest.json", "/outputs/v1_2/latest.json"}
API_PATHS = {"/api/monitor/status", "/api/monitor/signals", "/api/monitor/alerts"}


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def monitor_report(root):
    value = read_json(root / "outputs" / "v1_2" / "latest.json")
    return value if isinstance(value, dict) else {}


def monitor_status(report):
    try:
        max_age = float(report.get("heartbeat_max_age_seconds", 180))
    except (TypeError, ValueError):
        max_age = 180
    health = health_snapshot(report, datetime.now(timezone.utc), max_age)
    return {
        "status": report.get("status", "UNKNOWN"),
        "health_status": health["health_status"],
        "heartbeat_age_seconds": health["heartbeat_age_seconds"],
        "heartbeat_max_age_seconds": health["heartbeat_max_age_seconds"],
        "run_id": report.get("run_id"),
        "report_version": report.get("report_version"),
        "rule_version": report.get("rule_version"),
        "mode": report.get("mode"),
        "latest_valid_quote_at": report.get("latest_valid_quote_at"),
        "quote_health": report.get("quote_health", "UNKNOWN"),
        "minute_health": report.get("minute_health", "UNKNOWN"),
        "strategy_readiness": report.get("strategy_readiness", "UNKNOWN"),
    }


def stage_status(stages, key):
    value = stages.get(key)
    return value.get("status", "UNKNOWN") if isinstance(value, dict) else "UNKNOWN"


def signal_summary(report):
    results = report.get("results") if isinstance(report.get("results"), dict) else {}
    daily = report.get("daily_trend") if isinstance(report.get("daily_trend"), dict) else {}
    signals = []
    for symbol, row in results.items():
        row = row if isinstance(row, dict) else {}
        stages = row.get("stages") if isinstance(row.get("stages"), dict) else {}
        daily_row = daily.get(symbol) if isinstance(daily.get(symbol), dict) else {}
        daily_stages = daily_row.get("stages") if isinstance(daily_row.get("stages"), dict) else {}
        signals.append({
            "symbol": symbol,
            "status": row.get("status", "UNKNOWN"),
            "s1_a": stage_status(stages, "S1-A"),
            "s1_b": stage_status(stages, "S1-B"),
            "s2": stage_status(daily_stages, "S2"),
            "s3": stage_status(daily_stages, "S3"),
            "s4": stage_status(daily_stages, "S4"),
        })
    return {
        "run_id": report.get("run_id"),
        "rule_version": report.get("rule_version"),
        "latest_valid_quote_at": report.get("latest_valid_quote_at"),
        "signals": signals,
    }


def alert_summary(db_path):
    if not db_path.is_file():
        return {"status": "NOT_CONFIGURED", "alerts": []}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("""SELECT notification_id, at, state, detail
                                FROM delivery_attempts ORDER BY id DESC LIMIT 50""").fetchall()
    except (OSError, sqlite3.Error):
        return {"status": "UNKNOWN", "alerts": []}
    return {
        "status": "PASS",
        "alerts": [{"notification_id": row[0], "at": row[1], "state": row[2], "detail": row[3]}
                   for row in rows],
    }


def api_response(path, root, db_path):
    report = monitor_report(root)
    if path == "/api/monitor/status":
        return monitor_status(report)
    if path == "/api/monitor/signals":
        return signal_summary(report)
    return alert_summary(db_path)


class Dashboard(BaseHTTPRequestHandler):
    def json_response(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/v1_1/dashboard.html")
            self.end_headers()
            return
        if path in API_PATHS:
            self.json_response(api_response(path, self.server.report_root, self.server.monitor_db))
            return
        if path not in FILES and not AUDIT_PATH.fullmatch(path):
            self.send_error(404)
            return
        try:
            file = (self.server.report_root / path.lstrip("/")).resolve()
            if not file.is_relative_to(self.server.report_root):
                self.send_error(404)
                return
            body = file.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8" if path.endswith(".html") else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def server(port, root=ROOT, monitor_db=None):
    http = ThreadingHTTPServer(("127.0.0.1", port), Dashboard)
    http.report_root = root.resolve()
    http.monitor_db = Path(monitor_db or os.getenv("VIBE_MONITOR_DB", ROOT / "work" / "v1_2" / "monitor.sqlite3")).resolve()
    return http


if __name__ == "__main__":
    with server(5932) as http:
        http.serve_forever()
