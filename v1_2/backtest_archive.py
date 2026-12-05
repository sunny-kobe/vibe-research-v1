"""Read bounded summaries from published ETF audit matrices."""
from hashlib import sha256
import json
from math import isfinite
import re


METRICS = ("total_return", "time_weighted_return", "xirr", "max_drawdown", "fees", "final_value",
           "max_capital_exposure", "average_capital_exposure", "annualized_volatility",
           "cagr", "sharpe", "sortino", "trade_count", "holding_sessions")
RUN_FIELDS = ("engine_version", "code_commit", "data_hash", "evaluation_data_hash", "execution_window_hash", "start", "end",
              "first_simulated_bar", "last_simulated_bar", "amount", "model", "signal_price_basis",
              "ma_days", "initial_etf_weight", "risk_sessions_per_year", "risk_target_return")


def archive_bytes(path):
    # Audit publication writes regular files below the resolved project root.
    if path.resolve() != path:
        raise ValueError("audit archive must not use symlinks")
    return path.read_bytes()


def report_summary(root, symbol, strategy=None, run_id=None):
    base = root.resolve() / "outputs" / "v1_1"
    pointer = None
    if run_id is None:
        try:
            pointer = json.loads(archive_bytes(base / "latest.json"))
            run_id = pointer["run_id"]
        except FileNotFoundError:
            return {"status": "NOT_CONFIGURED", "results": []}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return {"status": "UNKNOWN", "results": []}
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id):
        return {"status": "UNKNOWN", "results": []}

    prefix = f"runs/{run_id}/"
    summary_path = prefix + "summary.json"
    matrix_path = prefix + "backtests/matrix.json"
    try:
        summary = json.loads(archive_bytes(base / summary_path))
        spec = summary["backtests"]
        if summary["run_id"] != run_id or spec["path"] != matrix_path:
            raise ValueError("audit identity mismatch")
        if pointer is not None and (pointer["summary_path"] != summary_path or any(
            pointer.get(key) != summary.get(key) for key in ("report_version", "generated_at")
        )):
            raise ValueError("audit pointer mismatch")
        raw = archive_bytes(base / matrix_path)
        rows = json.loads(raw)["results"]
        if not isinstance(rows, list) or spec["count"] != len(rows):
            raise ValueError("audit matrix count mismatch")
        keys = {(row["symbol"], row["strategy"]) for row in rows}
        if len(keys) != len(rows):
            raise ValueError("duplicate strategy results")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return {"status": "UNKNOWN", "results": []}

    results = [summarize_result(row) for row in rows
               if row["symbol"] == symbol and (strategy is None or row["strategy"] == strategy)]
    return {"status": "AVAILABLE" if results else "NO_MATCH", "run_id": run_id,
            "report_version": summary.get("report_version"), "generated_at": summary.get("generated_at"),
            "matrix_sha256": sha256(raw).hexdigest(), "results": results}


def fields(value, names):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in names if key in value
            and (value[key] is None or isinstance(value[key], (str, int))
                 or isinstance(value[key], float) and isfinite(value[key]))}


def summarize_result(row):
    metrics = fields(row.get("metrics"), METRICS)
    provenance = fields(row.get("provenance"), ("endpoint", "rows", "first_bar", "last_bar", "price_basis"))
    metadata = fields(row.get("metadata"), ("execution_price_status", "corporate_actions_status"))
    run_card = fields(row.get("run_card"), RUN_FIELDS)
    archived_card = row.get("run_card")
    if isinstance(archived_card, dict):
        for key, names in (
            ("costs", ("lot", "tick", "commission", "minimum", "sell_tax", "limit")),
            ("cash_distributions", ("sha256", "declared_events", "currency", "scope")),
        ):
            values = fields(archived_card.get(key), names)
            if values:
                run_card[key] = values
    status = row.get("status", "UNKNOWN")
    # Download failures may contain runtime paths and upstream stderr.
    reason = "BACKTEST_DATA_UNAVAILABLE" if status == "FAIL" else fields(row, ("reason",)).get("reason")
    limitations = row.get("limitations")
    return fields(row, ("symbol", "strategy", "market")) | {
        "status": status, "reason": reason, "metrics": metrics or None, "run_card": run_card,
        "provenance": provenance, "data_quality": metadata,
        "limitations": [item for item in limitations if isinstance(item, str)] if isinstance(limitations, list) else [],
    }
