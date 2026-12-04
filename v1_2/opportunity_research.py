"""Submit a reviewed watch entry to the local upstream research queue."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path

from .opportunities import RESEARCH_FIELDS, read_pool
from .portfolio import position_code
from .research_snapshot import capture_snapshot, write_snapshot
from .state import encode


def plan_research(pool, symbol, now, *, revision=1, with_agent=False):
    symbol = position_code(symbol)
    if revision < 1:
        raise ValueError("INVALID_RESEARCH_REVISION")
    shortlist = read_pool(pool, now)
    item = next((row for row in shortlist["items"] if row["symbol"] == symbol), None)
    if item is None or item["classification"] != "RESEARCH":
        raise ValueError("REVIEWED_RESEARCH_OPPORTUNITY_REQUIRED")
    evidence = {key: item[key] for key in ("symbol", "discovered_at", "source_refs", *RESEARCH_FIELDS)}
    evidence_hash = sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    market = "HK" if symbol.endswith(".HK") else "CN" if symbol.isdecimal() else "US"
    request = {"symbol": symbol.removesuffix(".HK"), "market": market, "endpoints": "core",
               "knowledge": "off", "no_agent": not with_agent}
    intent = {"request": request, "opportunity_sha256": evidence_hash, "revision": revision}
    run_id = "opportunity-" + sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()[:40]
    return {"run_id": run_id, "opportunity_sha256": evidence_hash, "revision": revision,
            "request": request | {"run_id": run_id}}


def upstream_request(client, token, method, path, payload=None):
    headers = {"Authorization": f"Bearer {token}"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = encode(payload).encode()
    client.request(method, path, body=body, headers=headers)
    response = client.getresponse()
    limit = 2 * 1024 * 1024
    raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("RESEARCH_RESPONSE_TOO_LARGE")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("RESEARCH_RESPONSE_INVALID")
    return response.status, result


def run_status(client, token, run_id):
    code, result = upstream_request(client, token, "GET", f"/runs/{run_id}/status")
    if code != 200 or result.get("run_id") != run_id or type(result.get("exists")) is not bool:
        raise ValueError(f"RESEARCH_STATUS_HTTP_{code}")
    return ({field: result.get(field) for field in ("run_id", "exists", "status", "finished_at", "evidence_count")}
            | {"report_file_present": result.get("report") is True})


def execute_plan(plan, token_file, port, *, submit=False):
    if not 1 <= port <= 65535:
        raise ValueError("INVALID_LOCAL_RESEARCH_PORT")
    token = token_file.read_text(encoding="utf-8").strip()
    mode = "evidence_only" if plan["request"]["no_agent"] else "agent"
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        status = run_status(client, token, plan["run_id"])
        if not submit or status["exists"]:
            return {"action": "EXISTING" if status["exists"] else "NOT_SUBMITTED", "mode": mode, **status}
        code, result = upstream_request(client, token, "POST", "/research", plan["request"])
        if code == 202 and result.get("run_id") == plan["run_id"]:
            return {"action": "SUBMITTED", "mode": mode, "run_id": plan["run_id"], "status": "accepted"}
        if result.get("error") == "run_exists":
            status = run_status(client, token, plan["run_id"])
            if status["exists"]:
                return {"action": "EXISTING", "mode": mode, **status}
        reason = result.get("error")
        if reason in {"unsupported_market", "bad_market", "run_exists", "agent_required", "no_provider",
                      "missing_key", "unknown_provider", "ai_source_not_configured"}:
            raise ValueError(f"RESEARCH_REJECTED_{reason.upper()}")
        raise ValueError(f"RESEARCH_SUBMIT_HTTP_{code}")


def archive_plan(plan, token_file, port, archive):
    run_id = plan["run_id"]
    snapshot = capture_snapshot(run_id, token_file, port)
    request = plan["request"]
    symbol = request["symbol"] + ".HK" if request["market"] == "HK" else request["symbol"]
    metadata = snapshot["metadata"]
    if metadata["run_id"] != run_id or metadata["symbol"] != symbol:
        raise ValueError("OPPORTUNITY_RESEARCH_SNAPSHOT_MISMATCH")
    stored = write_snapshot(snapshot, archive)
    return {"action": "ARCHIVED", "research_sha256": stored.stem,
            "opportunity_sha256": plan["opportunity_sha256"], **metadata}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "submit", "status", "archive"))
    parser.add_argument("pool", type=Path)
    parser.add_argument("symbol")
    parser.add_argument("--revision", type=int, default=1)
    parser.add_argument("--with-agent", action="store_true")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    if args.action != "preview" and args.token_file is None:
        parser.error("submit, status and archive require --token-file")
    if args.action == "archive" and args.archive is None:
        parser.error("archive requires --archive")
    try:
        plan = plan_research(args.pool, args.symbol, datetime.now(timezone.utc),
                             revision=args.revision, with_agent=args.with_agent)
        if args.action == "preview":
            result = plan
        elif args.action == "archive":
            result = archive_plan(plan, args.token_file, args.port, args.archive)
        else:
            result = execute_plan(plan, args.token_file, args.port, submit=args.action == "submit")
        print(encode(result))
    except (OSError, HTTPException, TypeError, KeyError, ValueError) as exc:
        detail = str(exc)
        reason = detail if detail.isascii() and detail.replace("_", "").isalnum() and detail.isupper() else type(exc).__name__
        parser.exit(1, f"opportunity research failed: {reason}\n")


if __name__ == "__main__":
    main()
