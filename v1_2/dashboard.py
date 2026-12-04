"""Serve the dashboard and read-only monitor summaries on loopback."""
from contextlib import closing
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
from decimal import DecimalException
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from .accounts import AccountEvidenceError, read_checkpoint, unique_object
from .calendar import CN
from .etf_comparison import compare_core_etfs
from .exposure import CASH, disclosure_report, normalize_weights
from .market_overview import market_overview
from .monitor import health_snapshot, str_id
from .opportunities import read_pool
from .performance import PerformanceEvidenceError, load_report
from .risk_policy import evaluate_policy
from .state import encode
from .strategy import load_config

ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = re.compile(r"/outputs/v1_1/runs/[A-Za-z0-9_-]+/(?:summary\.json|"
                        r"backtests/matrix\.json|shadow/shadow-report\.json|risk/reference-risk\.json)")
FILES = {"/v1_1/dashboard.html", "/outputs/v1_1/latest.json", "/outputs/v1_2/latest.json"}
API_PATHS = {"/api/monitor/status", "/api/monitor/signals", "/api/monitor/alerts",
             "/api/monitor/reviews", "/api/reference-risk", "/api/market/overview", "/api/etf/comparison"}


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def monitor_report(root):
    value = read_json(root / "outputs" / "v1_2" / "latest.json")
    return value if isinstance(value, dict) else {}


def portfolio_performance(manifest, at, nav, evidence, now):
    if manifest is None:
        return {"status": "NOT_CONFIGURED"}
    try:
        max_age = timedelta(seconds=load_config()["engineering_assumptions"]["ledger_max_age_seconds"])
        report = load_report(manifest, max_age, now, include_xirr=False)
    except (AccountEvidenceError, PerformanceEvidenceError) as exc:
        return {"status": "UNRECONCILED", "reason": str(exc)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, DecimalException, csv.Error):
        return {"status": "UNAVAILABLE"}
    endpoint = {"at": at.isoformat(), "nav_cny": nav, **evidence}
    if report["checkpoints"][-1] != endpoint:
        return {"status": "CHECKPOINT_MISMATCH"}

    midnight = now.astimezone(CN).replace(hour=0, minute=0, second=0, microsecond=0)
    daily = None
    if midnight < at <= now:
        midnight_utc = midnight.astimezone(timezone.utc).isoformat()
        for index, period in enumerate(report["periods"]):
            if period["from"] == midnight_utc:
                net_external = sum(period["net_external_cny"] for period in report["periods"][index:])
                daily = nav - period["start_nav_cny"] - net_external
                break
    return {"status": "RECONCILED", "from": report["checkpoints"][0]["at"],
            "gain_cny": report["gain_cny"], "twr": report["twr"],
            "linked_modified_dietz": report["linked_modified_dietz"], "today_gain_cny": daily,
            "exact_drawdown": report["historical_risk"]["max_drawdown"],
            "historical_risk": report["historical_risk"]}


def portfolio_policy(path, report, values, drawdown):
    if path is None:
        return {"status": "NOT_CONFIGURED", "checks": [], "scenarios": []}
    try:
        policy = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
        return evaluate_policy(report, policy, valuation_currency=normalize_weights(values["by_currency"]),
                               account_leverage_evidence=True, drawdown=drawdown)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, DecimalException, OverflowError):
        return {"status": "UNAVAILABLE"}


def portfolio_risk(values, at, disclosures, *, policy_path=None, drawdown=None):
    try:
        if disclosures is not None and not disclosures.is_dir():
            return {"status": "UNAVAILABLE"}
        positions = dict(values["positions_cny"])
        if values["cash_cny"]:
            positions[CASH] = values["cash_cny"]
        report = disclosure_report(normalize_weights(positions), at.astimezone(CN).date(), disclosures)
    except (OSError, ValueError, TypeError, KeyError, DecimalException):
        return {"status": "UNAVAILABLE"}
    summary = {key: report[key] for key in (
        "status", "as_of", "cash_weight", "identified_equity_weight", "unallocated_weight",
        "security_weights", "sector_weights", "sector_unclassified_weight",
        "issuer_country_weights", "issuer_country_unclassified_weight", "funds", "overlap",
    )}
    summary["issuers"] = report["issuers"][:5]
    for symbol in report["source_errors"].keys() & summary["funds"].keys():
        summary["funds"][symbol]["status"] = "DISCLOSURE_INVALID"
    summary["policy"] = portfolio_policy(policy_path, report, values, drawdown)
    return summary


def portfolio_summary(path, now, *, performance_manifest=None, disclosures=None, risk_policy_path=None):
    if path is None:
        return {"status": "NOT_CONFIGURED"}
    try:
        point = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
        at, scope, values, evidence = read_checkpoint(point, path.parent, timedelta(0), now)
    except AccountEvidenceError as exc:
        return {"status": "UNRECONCILED", "reason": str(exc)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {"status": "UNAVAILABLE"}
    nav = values["nav_cny"]
    accounts = []
    for alias, components in sorted(values["by_account"].items()):
        accounts.append({"alias": alias, "kind": scope[alias],
                         "nav_cny": components["cash_cny"] + components["securities_cny"], **components})
    performance = portfolio_performance(performance_manifest, at, nav, evidence, now)
    return {"status": "RECONCILED", "as_of": at.isoformat(), "currency": "CNY",
            "nav_cny": nav, "cash_cny": values["cash_cny"], "securities_cny": values["securities_cny"],
            "cash_weight": values["cash_cny"] / nav,
            "accounts": accounts, "currency_values_cny": values["by_currency"],
            "performance": performance,
            "risk": portfolio_risk(values, at, disclosures, policy_path=risk_policy_path,
                                   drawdown=performance.get("exact_drawdown"))}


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


def signal_history(db_path, *, symbol=None, limit=50):
    if not db_path.is_file():
        return {"status": "NOT_CONFIGURED", "events": []}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            entries = db.execute(
                """SELECT e.id,e.symbol,e.path,e.at,e.closed_at,e.close_reason,e.trigger,o.state
                   FROM events e LEFT JOIN outbox o ON o.id=e.id AND o.kind='SIGNAL'
                   WHERE (? IS NULL OR e.symbol=?) ORDER BY e.rowid DESC LIMIT ?""",
                (symbol, symbol, limit),
            ).fetchall()
            events = []
            for event_id, code, path, at, closed, reason, raw, delivery in entries:
                invalidation = db.execute("SELECT state FROM outbox WHERE id=? AND kind='INVALIDATION'",
                                          (str_id(event_id, "invalid"),)).fetchone()
                try:
                    trigger = json.loads(raw)
                    evidence = trigger["evidence"]
                    provenance = {key: evidence[key] for key in ("round_id", "bar_end", "rule_version")
                                  if isinstance(evidence.get(key), str)}
                except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
                    provenance = {}
                events.append({
                    "event_id": event_id, "symbol": code, "path": path, "triggered_at": at,
                    "closed_at": closed, "close_reason": reason, "evidence": provenance,
                    "signal_delivery": delivery or "NOT_QUEUED",
                    "invalidation_delivery": invalidation[0] if invalidation else "NOT_QUEUED",
                })
    except (OSError, sqlite3.Error):
        return {"status": "UNKNOWN", "events": []}
    return {"status": "PASS", "events": events}


def review_summary(report):
    reviews = report.get("decision_reviews")
    if not isinstance(reviews, dict):
        return {"status": "NOT_CONFIGURED", "available": False}
    return {
        "status": reviews.get("status", "UNKNOWN"),
        "available": True,
        "as_of_date": reviews.get("as_of_date"),
        "due": reviews.get("due", 0),
        "overdue": reviews.get("overdue", 0),
        "upcoming": reviews.get("upcoming", 0),
        "invalid": reviews.get("invalid", 0),
    }


def public_risk_summary(root):
    pointer = read_json(root / "outputs" / "v1_1" / "latest.json")
    if not isinstance(pointer, dict):
        return {"status": "NOT_CONFIGURED", "available": False}
    run_id = pointer.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        return {"status": "UNKNOWN", "available": False}
    prefix = f"runs/{run_id}/"
    if pointer.get("summary_path") != prefix + "summary.json":
        return {"status": "UNKNOWN", "available": False}
    summary = read_json(root / "outputs" / "v1_1" / pointer["summary_path"])
    risk_spec = summary.get("risk") if isinstance(summary, dict) else None
    if not isinstance(risk_spec, dict) or risk_spec.get("path") != prefix + "risk/reference-risk.json":
        return {"status": "UNKNOWN", "available": False}
    risk = read_json(root / "outputs" / "v1_1" / risk_spec["path"])
    if not isinstance(risk, dict):
        return {"status": "UNKNOWN", "available": False}
    xray = risk.get("risk_xray") if isinstance(risk.get("risk_xray"), dict) else {}
    inputs = xray.get("inputs") if isinstance(xray.get("inputs"), dict) else {}
    concentration = xray.get("concentration") if isinstance(xray.get("concentration"), dict) else {}
    volatility = xray.get("volatility") if isinstance(xray.get("volatility"), dict) else {}
    drawdown = xray.get("drawdown") if isinstance(xray.get("drawdown"), dict) else {}
    lookthrough = risk.get("lookthrough") if isinstance(risk.get("lookthrough"), dict) else {}
    disclosures = lookthrough.get("disclosures") if isinstance(lookthrough.get("disclosures"), dict) else {}
    overlap = disclosures.get("overlap") if isinstance(disclosures.get("overlap"), list) else []
    return {
        "status": risk.get("status", "UNKNOWN"),
        "available": True,
        "generated_at": risk.get("generated_at"),
        "direct_risk_status": risk.get("direct_risk_status", "UNKNOWN"),
        "gaps": risk.get("gaps") if isinstance(risk.get("gaps"), list) else [],
        "risk_xray": {
            "aligned_days": inputs.get("aligned_days"),
            "hhi": concentration.get("hhi"),
            "effective_n": concentration.get("effective_n"),
            "annualized_vol": volatility.get("annualized_vol"),
            "max_drawdown": drawdown.get("max_drawdown"),
        },
        "lookthrough": {
            "identified_equity_weight": disclosures.get("identified_equity_weight"),
            "overlap": [{"funds": item.get("funds"), "known_overlap": item.get("known_overlap"),
                         "as_of": item.get("as_of")}
                        for item in overlap if isinstance(item, dict)],
        },
    }


def api_response(path, root, db_path):
    if path == "/api/market/overview":
        return market_overview()
    if path == "/api/etf/comparison":
        try:
            return compare_core_etfs(datetime.now(CN).date())
        except (OSError, ValueError, TypeError, KeyError, DecimalException):
            return {"status": "UNAVAILABLE", "funds": []}
    report = monitor_report(root)
    if path == "/api/monitor/status":
        return monitor_status(report)
    if path == "/api/monitor/signals":
        return signal_summary(report)
    if path == "/api/monitor/reviews":
        return review_summary(report)
    if path == "/api/reference-risk":
        return public_risk_summary(root)
    return alert_summary(db_path)


class Dashboard(BaseHTTPRequestHandler):
    def json_response(self, payload, status=200):
        body = encode(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/v1_1/dashboard.html")
            self.end_headers()
            return
        local_views = {"/api/portfolio/summary": "portfolio", "/api/opportunities": "opportunities",
                       "/api/monitor/events": "monitor-events"}
        if path in local_views:
            view = local_views[path]
            port = self.server.server_port
            hosts = self.headers.get_all("Host", [])
            allowed = (len(hosts) == 1 and hosts[0] in {f"127.0.0.1:{port}", f"localhost:{port}"}
                       and self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
                       and self.headers.get("X-Vibe-Local-View") == view)
            if not allowed:
                self.json_response({"status": "FORBIDDEN"}, 403)
                return
            if view == "monitor-events":
                self.json_response(signal_history(self.server.monitor_db))
                return
            if view == "opportunities":
                self.json_response(read_pool(self.server.opportunity_pool, datetime.now(timezone.utc),
                                             research_archive=self.server.opportunity_research_archive))
                return
            self.json_response(portfolio_summary(
                self.server.portfolio_checkpoint, datetime.now(timezone.utc),
                performance_manifest=self.server.performance_manifest,
                disclosures=self.server.portfolio_disclosures,
                risk_policy_path=self.server.portfolio_risk_policy,
            ))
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


def server(port, root=ROOT, monitor_db=None, *, portfolio_checkpoint=None, performance_manifest=None,
           portfolio_disclosures=None, portfolio_risk_policy=None, opportunity_pool=None,
           opportunity_research_archive=None):
    http = ThreadingHTTPServer(("127.0.0.1", port), Dashboard)
    http.report_root = root.resolve()
    http.monitor_db = Path(monitor_db or os.getenv("VIBE_MONITOR_DB", ROOT / "work" / "v1_2" / "monitor.sqlite3")).resolve()
    http.portfolio_checkpoint = portfolio_checkpoint
    http.performance_manifest = performance_manifest
    http.portfolio_disclosures = portfolio_disclosures
    http.portfolio_risk_policy = portfolio_risk_policy
    http.opportunity_pool = opportunity_pool
    http.opportunity_research_archive = opportunity_research_archive
    return http


if __name__ == "__main__":
    checkpoint = os.getenv("VIBE_DASHBOARD_ACCOUNT_CHECKPOINT")
    history = os.getenv("VIBE_DASHBOARD_PERFORMANCE_MANIFEST")
    disclosures = os.getenv("VIBE_DASHBOARD_FUND_DISCLOSURES")
    risk_policy = os.getenv("VIBE_DASHBOARD_RISK_POLICY")
    opportunities = os.getenv("VIBE_DASHBOARD_OPPORTUNITIES")
    opportunity_research = os.getenv("VIBE_DASHBOARD_RESEARCH_ARCHIVE")
    with server(5932, portfolio_checkpoint=Path(checkpoint).expanduser() if checkpoint else None,
                performance_manifest=Path(history).expanduser() if history else None,
                portfolio_disclosures=Path(disclosures).expanduser() if disclosures else None,
                portfolio_risk_policy=Path(risk_policy).expanduser() if risk_policy else None,
                opportunity_pool=Path(opportunities).expanduser() if opportunities else None,
                opportunity_research_archive=Path(opportunity_research).expanduser() if opportunity_research else None) as http:
        http.serve_forever()
