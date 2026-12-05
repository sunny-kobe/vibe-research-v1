"""Local read-only MCP server for the V1.2 monitor.

The server uses newline-delimited JSON-RPC over stdin/stdout and never exposes
account writes, notification sends, or trading operations.
"""
import argparse
import json
import sys
from pathlib import Path
import re

from .backtest_archive import report_summary
from .dashboard import (alert_summary, api_response, monitor_report, monitor_status,
                        public_risk_summary, review_summary, signal_history, signal_summary)
from .state import encode


SERVER_NAME = "vibe-research-monitor"
SERVER_VERSION = "1.2"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
ROOT = Path(__file__).resolve().parents[1]
PUBLIC_QUERIES = {
    "get_market_overview": "/api/market/overview",
    "get_etf_comparison": "/api/etf/comparison",
}


def tool_definition(name, description, properties=None, *, open_world=False, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": open_world},
    }


TOOLS = [
    tool_definition(
        "get_monitor_status",
        "Read monitor health, heartbeat, quote freshness, strategy readiness, and versions.",
    ),
    tool_definition(
        "get_signal",
        "Read deterministic signal status for all monitored symbols or one symbol.",
        {"symbol": {"type": "string", "description": "Optional configured symbol."}},
    ),
    tool_definition(
        "get_signal_history",
        "Read local trigger and invalidation events with notification states and evidence references.",
        {"symbol": {"type": "string", "minLength": 1},
         "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
    ),
    tool_definition(
        "get_alert_history",
        "Read local notification delivery attempts without sending a notification.",
        {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
    ),
    tool_definition(
        "get_decision_reviews",
        "Read the current decision review summary from the monitor report.",
    ),
    tool_definition(
        "get_reference_risk",
        "Read the validated public reference-portfolio risk summary.",
    ),
    tool_definition(
        "get_market_overview",
        "Fetch six public mainland China, Hong Kong, and US index snapshots with source timestamps and data quality.",
        open_world=True,
    ),
    tool_definition(
        "get_etf_comparison",
        "Read published core ETF returns, fees, tracking metrics, and their evidence references.",
    ),
    tool_definition(
        "get_backtest_result",
        "Read archived ETF backtest metrics and evidence for one symbol. Defaults to the latest published audit.",
        {"symbol": {"type": "string", "minLength": 1},
         "strategy": {"type": "string", "minLength": 1},
         "run_id": {"type": "string", "minLength": 1}},
        required=("symbol",),
    ),
]


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def result(value, is_error=False):
    response = {"content": [{"type": "text", "text": encode(value)}]}
    if is_error:
        response["isError"] = True
    return response


def error_response(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def read_limit(arguments):
    value = arguments.get("limit", 50)
    if type(value) is not int or not 1 <= value <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    return value


def call_tool(name, arguments, root, db_path):
    if name in PUBLIC_QUERIES:
        if arguments:
            raise ValueError(f"{name} does not accept arguments")
        return api_response(PUBLIC_QUERIES[name], root, db_path)
    if name == "get_backtest_result":
        if arguments.keys() - {"symbol", "strategy", "run_id"}:
            raise ValueError("unexpected backtest arguments")
        for key, pattern in (("symbol", r"[A-Za-z0-9]{1,16}"),
                             ("strategy", r"[a-z0-9_]{1,48}"), ("run_id", r"[A-Za-z0-9_-]{1,80}")):
            if key != "symbol" and key not in arguments:
                continue
            value = arguments.get(key)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"invalid {key}")
        return report_summary(root, arguments["symbol"].upper(), arguments.get("strategy"), arguments.get("run_id"))
    report = monitor_report(root)
    if name == "get_monitor_status":
        return monitor_status(report)
    if name == "get_signal":
        payload = signal_summary(report)
        symbol = arguments.get("symbol")
        if symbol is not None:
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("symbol must be a non-empty string")
            payload["signals"] = [row for row in payload["signals"] if row["symbol"] == symbol]
        return payload
    if name == "get_signal_history":
        symbol = arguments.get("symbol")
        if symbol is not None and (not isinstance(symbol, str) or not symbol.strip()):
            raise ValueError("symbol must be a non-empty string")
        return signal_history(db_path, symbol=symbol, limit=read_limit(arguments))
    if name == "get_alert_history":
        payload = alert_summary(db_path)
        payload["alerts"] = payload["alerts"][:read_limit(arguments)]
        return payload
    if name == "get_decision_reviews":
        return review_summary(report)
    if name == "get_reference_risk":
        return public_risk_summary(root)
    raise KeyError(name)


def handle(request, root, db_path):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return error_response(request.get("id") if isinstance(request, dict) else None,
                              -32600, "Invalid Request")
    method = request.get("method")
    request_id = request.get("id")
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "initialize":
        requested = (request.get("params") or {}).get("protocolVersion")
        selected = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": selected,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "Read-only market, ETF research, and monitor queries.",
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return error_response(request_id, -32602, "tools/call requires a name and object arguments")
        try:
            value = call_tool(name, arguments, root, db_path)
        except KeyError:
            return error_response(request_id, -32602, "unknown tool")
        except (OSError, TypeError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": request_id, "result": result({"error": str(exc)}, True)}
        return {"jsonrpc": "2.0", "id": request_id, "result": result(value)}
    if request_id is None:
        return None
    return error_response(request_id, -32601, "Method not found")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    db_path = (args.db or root / "work" / "v1_2" / "monitor.sqlite3").resolve()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = handle(request, root, db_path)
            if response is not None:
                sys.stdout.write(json_text(response) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            sys.stdout.write(json_text(error_response(None, -32700, "Parse error")) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            print(f"[mcp] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            sys.stdout.write(json_text(error_response(None, -32603, "Internal error")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
